"""Chronological 1-minute CSV replay for the market-entry strategies."""

import argparse
import csv
import json
import logging
import math
import os
import tempfile
from collections import deque


def candles(stream):
    previous = None
    for row in csv.DictReader(stream):
        ts = int(row["timestamp"])
        if ts > 10**12:
            ts //= 1000
        o, h, l, c, v = (float(row[k]) for k in ("open", "high", "low", "close", "volume"))
        if (
            ts % 60
            or previous is not None
            and ts - previous != 60
            or not all(math.isfinite(x) for x in (o, h, l, c, v))
            or not 0 < l <= min(o, c) <= max(o, c) <= h
            or v < 0
        ):
            raise ValueError(f"Invalid or missing minute at {ts}")
        previous = ts
        yield [ts, o, h, l, c, v]


class Bars:
    """Only publish a higher timeframe after its final minute."""

    def __init__(self, minutes):
        self.minutes = minutes
        self.closed = deque(maxlen=102)
        self.current = []

    def add(self, bar):
        if bar[0] % (60 * self.minutes) == 0:
            self.current = []
        self.current.append(bar)
        if len(self.current) == self.minutes:
            self.closed.append(
                [
                    self.current[0][0],
                    self.current[0][1],
                    max(b[2] for b in self.current),
                    min(b[3] for b in self.current),
                    bar[4],
                    sum(b[5] for b in self.current),
                ]
            )


def replay(bot, stream, args):
    symbol = args.symbol
    cfg = bot.CONFIG
    cfg.update(symbols=[symbol], strategy=args.strategy, slippage_bps=args.slippage_bps)
    bot.state = st = bot.BotState()
    st.db_conn, st.db_cursor = bot.init_db()
    bot.restore_account()
    st.ws_connected = True
    groups = {tf: Bars(int(tf)) for tf in ["1", "5", "15", "60"]}
    half = args.spread_bps / 20000
    info = dict(tick=args.tick, qty_step=args.qty_step, min_qty=args.qty_step, min_value=args.min_value)
    peak = st.stats["initial_balance"]
    drawdown = 0.0
    count = 0
    context = {}
    for ts, o, h, l, c, v in candles(stream):
        bot.roll_day(ts)
        bid, ask = o * (1 - half), o * (1 + half)
        st.last_update_time[symbol] = ts
        st.orderbooks[symbol] = dict(bids={bid: 1}, asks={ask: 1})
        # At open only completed candles are available. No high/low/volume of this minute.
        if len(groups["15"].closed) >= max(cfg["ema_period"], cfg["breakout_lookback"] + 1):
            count += 1
            minute = list(groups["1"].closed)
            closes = [r[4] for r in minute]
            atr = bot.calc_atr(minute, cfg["atr_period"])
            rel = atr / closes[-1]
            history = st.atr_hist.setdefault(symbol, [])
            history.append(rel)
            del history[:-288]
            sr = dict(atr=atr, atr_pct=rel, closes=closes)
            st.support_resistance[symbol] = sr
            if not context or ts % 900 == 0:
                context = bot.horizon(list(groups["15"].closed), list(groups["60"].closed))
            st.frames[symbol] = dict(
                **context,
                ts=ts,
                sr=sr,
                trend=bot.ema_trend(closes),
                info=info,
                mtf={tf: bot.ema_trend([b[4] for b in groups[tf].closed]) for tf in ["5", "15"]},
                reg=dict(atr60_pct=context["atr60"] / closes[-1], atr15_pct=context["atr15"] / closes[-1]),
                bo=bot.analyzer.breakout_state(
                    [*groups["15"].closed, None],
                    cfg["breakout_max_range_pct"],
                    cfg["breakout_lookback"],
                    cfg["breakout_volume_mult"],
                ),
            )
            bot.process_tick(symbol, ts)
            pos = st.open_positions.get(symbol)
            if pos:
                # Unknown intrabar path: stop first, no intrabar trailing improvements.
                long = pos["side"] == "Buy"
                factor = 1 - half if long else 1 + half
                stop_hit = l * factor <= pos["sl"] if long else h * factor >= pos["sl"]
                tp_hit = h * factor >= pos["tp"] if long else l * factor <= pos["tp"]
                if stop_hit or tp_hit:
                    px = pos["sl"] if stop_hit else pos["tp"]
                    reason = "STOP_LOSS" if stop_hit else "TAKE_PROFIT"
                    bot.finalize_close(symbol, pos, px, reason, now=ts + 59)
                else:
                    bot.manage_exits(symbol, ts + 59, st.frames[symbol], c * (1 - half), c * (1 + half))
            st.orderbooks[symbol] = dict(bids={c * (1 - half): 1}, asks={c * (1 + half): 1})
            equity = (
                st.stats["initial_balance"]
                + st.stats["total_pnl"]
                + sum(p["current_pnl"] for p in bot.quote_positions(ts))
            )
            peak = max(peak, equity)
            drawdown = max(drawdown, 1 - equity / peak)
        for group in groups.values():
            group.add([ts, o, h, l, c, v])
    if not count or args.strategy == "TREND" and len(groups["60"].closed) < 25:
        raise ValueError("Provide at least 26 hours of continuous UTC 1-minute candles")
    if symbol in st.open_positions:
        pos = st.open_positions[symbol]
        bot.finalize_close(
            symbol, pos, c * (1 - half if pos["side"] == "Buy" else 1 + half), "END", now=ts + 59
        )
    trades = st.db_conn.execute("SELECT pnl,gross_pnl FROM trades ORDER BY id").fetchall()
    st.db_conn.close()
    n = len(trades)
    net = sum(t[0] for t in trades)
    return dict(
        strategy=args.strategy,
        symbol=symbol,
        minutes_after_warmup=count,
        trades=n,
        net=round(net, 4),
        fees=round(sum(g - p for p, g in trades), 4),
        win_rate_pct=round(100 * sum(p > 0 for p, _ in trades) / n, 2) if n else None,
        expectancy=round(net / n, 5) if n else None,
        close_drawdown_pct=round(100 * drawdown, 3),
        final_balance=round(bot.paper_engine.balance, 4),
        spread_bps=args.spread_bps,
        slippage_bps=args.slippage_bps,
    )


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("csv")
    parser.add_argument("--strategy", choices=["TREND", "BREAKOUT"], default="TREND")
    parser.add_argument("--symbol", default="BTCUSDT")
    for flag, default in [
        ("tick", 0.1),
        ("qty-step", 0.001),
        ("min-value", 5),
        ("spread-bps", 2),
        ("slippage-bps", 2),
    ]:
        parser.add_argument("--" + flag, type=float, default=default)
    args = parser.parse_args()
    if not (
        0 < args.tick
        and 0 < args.qty_step
        and args.min_value >= 0
        and 0 <= args.spread_bps <= 100
        and 0 <= args.slippage_bps <= 100
    ):
        parser.error("Check contract and cost parameters")
    with tempfile.TemporaryDirectory() as root, open(args.csv, encoding="utf-8-sig") as stream:
        os.environ["BOT_DATA_DIR"] = root
        import server

        logging.getLogger("BotServer").setLevel(logging.WARNING)
        try:
            print(json.dumps(replay(server, stream, args), indent=2))
        finally:
            # Windows cannot remove the temporary folder with a live SQLite handle.
            server.adapter.adapter.kn_conn.close()


if __name__ == "__main__":
    main()
