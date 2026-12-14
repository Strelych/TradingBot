"""Isolated portfolio simulation from synchronized SYMBOL.csv streams."""

import argparse
import json
import logging
import os
import tempfile
from pathlib import Path
from contextlib import ExitStack
from itertools import zip_longest
from backtest import Bars, candles


def synchronized(series):
    for group in zip_longest(*series.values()):
        if None in group or len({r[0] for r in group}) != 1:
            raise ValueError("CSV timestamps differ")
        yield dict(zip(series, group))


def packed(folder):
    """Stream ordered minute chunks while detecting gaps or conflicting duplicates."""
    import duckdb

    previous = None
    for path in sorted((folder / "1").glob("*.parquet")):
        with duckdb.connect(config={"threads": 1, "memory_limit": "64MB"}) as db:
            if not path.with_suffix(".aggregated").exists():
                continue
            rows = db.execute(
                "SELECT ts,o,h,l,c,v FROM read_parquet(?) ORDER BY ts", [str(path)]
            ).fetchall()
        for row in rows:
            if previous is not None and row[0] - previous != 60:
                raise ValueError(f"Gap or overlapping imports at {row[0]}")
            previous = row[0]
            yield list(row)


def replay(bot, series, strategy, contracts=None, funding=None, *, progress=None):
    from research import STRATEGIES
    from adaptive import estimate
    from collections import defaultdict, deque
    from signals import signals

    contracts = contracts or {}
    funding = funding or {}
    records = defaultdict(lambda: deque(maxlen=2000))
    fences = {}
    last_id = 0
    auto = strategy == "AUTO"

    cfg = bot.CONFIG
    cfg.update(symbols=list(series), strategy=strategy, pair_overrides={})
    # The module-level tracker was constructed before the replay universe was known.
    bot.wall_tracker = bot.WallTracker()
    bot.paper_engine = bot.PaperTradingEngine(cfg["virtual_balance"])
    bot.state = st = bot.BotState()
    st.db_conn, st.db_cursor = bot.init_db()
    last_id = st.db_conn.execute("SELECT coalesce(max(id),0) FROM trades").fetchone()[0]
    first_id = last_id
    if auto:
        from types import SimpleNamespace

        st.market = SimpleNamespace(metrics={}, returns={})
    st.ws_connected = st.is_trading = True
    groups = {
        s: {tf: Bars(int(tf)) for tf in ["1", "5", "15", "60", "240"]} for s in series
    }
    peak = cfg["virtual_balance"]
    dd = 0
    count = 0
    half = 0.0001
    for rows in synchronized(series):
        ts = next(iter(rows.values()))[0]
        if progress and count % 1440 == 0:
            progress(count, ts)
        # A latched drawdown stop cannot resume inside historical AUTO.
        # Still read and validate the entire synchronized input.
        if (
            auto
            and st.guard.get("halted")
            and not st.open_positions
            and not st.pending_orders
        ):
            count += 1
            continue
        bot.roll_day(ts)
        for s, (_, o, *_) in rows.items():
            st.last_update_time[s] = ts
            st.orderbooks[s] = dict(bids={o * (1 - half): 1}, asks={o * (1 + half): 1})
            if len(groups[s]["60"].closed) < 50:
                continue
            info = contracts.get(
                s, dict(tick=1e-8, qty_step=1e-6, min_qty=1e-6, min_value=5)
            )
            for pos in st.open_positions.values():
                if pos["symbol"] == s and ts in funding.get(s, {}):
                    m = pos["meta"]
                    m["funding"] = (
                        m.get("funding", 0)
                        + (1 if pos["side"] == "Buy" else -1)
                        * pos["qty"]
                        * o
                        * funding[s][ts]
                    )
            bot.publish_frame(
                s, info, {tf: [*g.closed, None] for tf, g in groups[s].items()}, ts
            )
            st.frames[s]["available"] = groups[s]["1"].closed[-1][5] * 0.01
            if auto:
                st.orderbooks[s] = dict(
                    bids={o * (1 - half): st.frames[s]["available"]},
                    asks={o * (1 + half): st.frames[s]["available"]},
                )
        bot.guard_account(ts)
        order = sorted(st.frames)
        if auto:
            scored = []
            for s in order:
                ob = st.orderbooks[s]
                bid, ask = max(ob["bids"]), min(ob["asks"])
                frame = st.frames[s]
                choices = []
                for a in STRATEGIES:
                    if a == "WALL" or (a == "BREAKOUT" and not cfg["auto_breakout"]):
                        continue
                    for sig in signals(a, cfg, bid, ask, frame, 0, 0, []):
                        hist = records[a, sig.side]
                        score = estimate(hist, ts, s, "bars")
                        # Exploration is confined to this replay and uses past exits only.
                        if len(hist) < 100 or score["lower"] > 0:
                            choices.append(
                                (
                                    score["lower"]
                                    if len(hist) >= 100
                                    else -0.1 - len(hist) / 1000,
                                    a,
                                )
                            )
                rank, a = max(choices, default=(-10, "OFF"))
                pending = next((p for p in st.pending_orders if p.symbol == s), None)
                bot.adapter.adapter.last_decision[s] = {
                    "strategy": pending.strategy if pending else a
                }
                bot.adapter.adapter.canary[s] = 1
                scored.append((rank, s))
            order = [s for _, s in sorted(scored, reverse=True)]
        for s in order:
            bot.process_tick(s, ts)
        for s, row in rows.items():
            _, o, h, l, c, v = row
            for key, pos in list(st.open_positions.items()):
                if pos["symbol"] != s:
                    continue
                long = pos["side"] == "Buy"
                factor = 1 - half if long else 1 + half
                if l * factor <= pos["sl"] if long else h * factor >= pos["sl"]:
                    bot.finalize_close(key, pos, pos["sl"], "STOP_LOSS", now=ts + 59)
                elif h * factor >= pos["tp"] if long else l * factor <= pos["tp"]:
                    bot.finalize_close(key, pos, pos["tp"], "TAKE_PROFIT", now=ts + 59)
            st.orderbooks[s] = dict(bids={c * (1 - half): 1}, asks={c * (1 + half): 1})
            st.last_update_time[s] = ts + 59
            if s in st.frames:
                bot.manage_exits(
                    s, ts + 59, st.frames[s], c * (1 - half), c * (1 + half)
                )
            for g in groups[s].values():
                g.add(row)
        if auto:
            for last_id, a, d, s, t, e, meta in st.db_conn.execute(
                "SELECT id,strategy,side,symbol,timestamp,exit_timestamp,meta FROM trades WHERE id>? ORDER BY id",
                (last_id,),
            ):
                if t >= fences.get((a, d), 0):
                    records[a, d].append((e, s, "bars", json.loads(meta)["net_r"]))
                    fences[a, d] = e
        equity = (
            cfg["virtual_balance"]
            + st.stats["total_pnl"]
            + sum(p["current_pnl"] for p in bot.quote_positions(ts + 59))
        )
        peak = max(peak, equity)
        dd = max(dd, 1 - equity / peak)
        count += 1
    if not st.frames:
        raise ValueError("Provide more than 50 complete hours")
    for key, p in list(st.open_positions.items()):
        bot.finalize_close(
            key,
            p,
            rows[p["symbol"]][4] * (1 - half if p["side"] == "Buy" else 1 + half),
            "END",
            now=ts + 59,
        )
    by_side = st.db_conn.execute(
        "SELECT side,count(*),round(sum(pnl),5) FROM trades WHERE id>? GROUP BY side",
        (first_id,),
    ).fetchall()
    st.db_conn.close()
    return dict(
        strategy=strategy,
        symbols=sorted(series),
        minutes=count,
        initial=cfg["virtual_balance"],
        net=st.stats["total_pnl"],
        max_dd_close=dd,
        by_side=by_side,
        admissible=False,
        missing=["membership", "historical depth", "contract history"]
        + ([] if funding else ["funding"]),
        evidence="research only; synthetic spread, volume proxy, no WALL",
        samples={f"{a}:{d}": len(r) for (a, d), r in records.items()},
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser(description=__doc__)
    p.add_argument("files", type=Path, nargs="+")
    p.add_argument(
        "--strategy",
        default="TREND",
        choices=[
            "AUTO",
            "TREND",
            "BREAKOUT",
            "SWING",
            "GRID",
            "PULLBACK",
            "MEAN_REVERSION",
        ],
    )
    args = p.parse_args()
    with tempfile.TemporaryDirectory() as root, ExitStack() as stack:
        os.environ.update(BOT_DATA_DIR=root, BOT_FEED="demo")
        import server

        stack.callback(server.adapter.adapter.kn_conn.close)

        logging.disable(logging.INFO)
        streams = {
            path.stem: (
                packed(path)
                if path.is_dir()
                else candles(stack.enter_context(path.open()))
            )
            for path in args.files
        }
        if len(streams) != len(args.files):
            p.error("Duplicate symbol")
        print(json.dumps(replay(server, streams, args.strategy)))
