"""Chronological research checks. Never grant admission from unverified candle replays."""

import asyncio
import hashlib
import json
import logging
import sqlite3
import time
from collections import defaultdict
from contextlib import closing
from research import STRATEGIES
from storage import DAY

log = logging.getLogger(__name__)
N_TESTS = 2 * len(STRATEGIES)


def signature(cfg, manual=False):
    # Keep max_daily_trades signed. Neither override applies to the paired
    # accounts or the shadows that supply training samples.
    values = {k: v for k, v in cfg.items() if k not in (
        "symbols", "autostart", "paper_exploration", "main_daily_trade_limit",
        "research_daily_trade_limit",
    )}
    values["execution"] = "paper15.0-1"
    values["universe"] = sorted(cfg["symbols"]) if manual else "top20"
    return hashlib.sha256(json.dumps(values, sort_keys=True).encode()).hexdigest()[:16]


def independent(rows, start, end):
    # Closed, disjoint intervals only. Neither boundary may cut through a trade.
    fence = start
    for t, e, r, c in rows:
        if t >= fence and e < end:
            yield t, e, r, c
            fence = e


def measure(rows, trials=N_TESTS):
    import numpy as np

    if not rows:
        return dict(n=0, passed=False)
    r = np.array([v[2] for v in rows], dtype=float)
    daily = defaultdict(list)
    for t, e, value, cost in rows:
        daily[int(t // DAY)].append(value)
    equity = np.r_[1.0, np.cumprod(1 + 0.0075 * r)]
    dd = float(np.max(1 - equity / np.maximum.accumulate(equity)))
    net = float(r.sum())
    downside = float(-r[r < 0].sum())
    pf = float(r[r > 0].sum()) / downside if downside else (999.0 if net > 0 else 0.0)
    stressed = sum(v - 0.5 * max(0, c) for _, _, v, c in rows)
    lower = None
    if len(r) >= 100 and len(daily) >= 20:
        # Resample entire UTC days. Correct the one-sided 5% tail for tested directions.
        blocks = np.array([(sum(v), len(v)) for v in daily.values()])
        rng = np.random.default_rng(1407)
        means = []
        for _ in range(40):
            sample = blocks[rng.integers(len(blocks), size=(500, len(blocks)))].sum(
                axis=1
            )
            means.extend(sample[:, 0] / sample[:, 1])
        lower = float(np.quantile(means, 0.05 / trials))
    return dict(
        n=len(rows),
        net=net,
        avg=net / len(rows),
        pf=pf,
        dd=dd,
        stressed=stressed,
        lower=lower,
        passed=bool(
            lower is not None
            and lower > 0
            and net > 0
            and pf >= 1.2
            and dd < 0.15
            and stressed > 0
        ),
    )


def walk(rows, now):
    # Validate a fixed rule per strategy and direction, using no future rows.
    start = now - 300 * DAY
    results = []
    windows = []
    for i in range(3):
        t = start + i * 30 * DAY
        train = list(independent(rows, t, t + 180 * DAY))
        tune = list(independent(rows, t + 180 * DAY, t + 210 * DAY))
        test = list(independent(rows, t + 210 * DAY, t + 240 * DAY))
        selected = (
            len(train) >= 100
            and len(tune) >= 10
            and sum(v[2] for v in train) > 0
            and sum(v[2] for v in tune) > 0
        )
        if selected:
            results.extend(test)
        windows.append(
            dict(
                train=len(train),
                validation=len(tune),
                test=len(test),
                positive=selected and sum(v[2] for v in test) > 0,
            )
        )
    stats = measure(results)
    stats["windows"] = windows
    stats["passed"] = (
        stats["passed"] and sum(v["positive"] for v in windows) / len(windows) >= 0.6
    )
    return stats


def monitoring(db, now, days):
    span = days * DAY
    count, online, errors = db.execute(
        "SELECT COUNT(*),coalesce(sum(ready),0),coalesce(max(errors),0) FROM heartbeat WHERE ts>? AND ts<=?",
        (now - span, now),
    ).fetchone()
    return dict(
        minutes=count,
        expected=span // 60,
        ready=online,
        errors=errors,
        ok=online >= 0.95 * span / 60 and not errors,
    )


def evaluate(db, now, config):
    grouped = defaultdict(list)
    for a, d, t, e, r, c in db.execute(
        """SELECT strategy,side,entry,exit,net_r,cost_r FROM trials WHERE valid=1 AND
        candidate=1 AND signature=? AND entry>=? AND exit<? ORDER BY entry,id""",
        (config, now - 310 * DAY, now),
    ):
        grouped[a, d].append((t, e, r, c))
    output = []
    for a in STRATEGIES:
        for d in ("Buy", "Sell"):
            row = db.execute(
                "SELECT state FROM qualification WHERE strategy=? AND side=? AND signature=?",
                (a, d, config),
            ).fetchone()
            rows = grouped[a, d]
            state = json.loads(row[0]) if row else {}
            if not state:
                stats = walk(rows, now)
                state = dict(
                    **stats, strategy=a, side=d, status="сбор данных", approved=False
                )
                if stats["passed"]:
                    state.update(start=now, status="контроль 90 дней")
            if "start" in state:
                start = state["start"]
                end = start + 90 * DAY
                if now >= end and "holdout" not in state:
                    test = measure(list(independent(rows, start, end)))
                    state.update(
                        holdout=test,
                        status="наблюдение 30 дней" if test["passed"] else "отказ",
                    )
                if now >= end + 30 * DAY and state["holdout"]["passed"]:
                    recent = list(independent(rows, now - 30 * DAY, now))
                    stats = measure(recent)
                    problems = db.execute(
                        "SELECT 1 FROM violations WHERE ts>=? LIMIT 1",
                        (now - 30 * DAY,),
                    ).fetchone()
                    days = len({int(v[0] // DAY) for v in recent})
                    ok = bool(
                        stats.get("net", 0) > 0
                        and days >= 15
                        and stats["dd"] < 0.15
                        and not problems
                        and monitoring(db, now, 30)["ok"]
                    )
                    state.update(
                        forward=stats,
                        approved=ok,
                        status="допуск" if ok else "нет подтверждения",
                    )
                with db:
                    db.execute(
                        "INSERT OR REPLACE INTO qualification VALUES(?,?,?,?)",
                        (a, d, config, json.dumps(state)),
                    )
            output.append(state)
    return output


def check(root, config):
    with closing(sqlite3.connect(root / "market_data.db", timeout=3)) as db:
        return evaluate(db, int(time.time()), config)


async def run(lab, cfg):
    while True:
        try:
            config = signature(cfg, getattr(lab.market, "manual", False))
            if lab.market.store.heavy:
                reports = await asyncio.to_thread(check, lab.market.root, config)
                if config == signature(cfg, getattr(lab.market, "manual", False)):
                    lab.reports = reports
                    lab.approved = {
                        (x["strategy"], x["side"]): x["approved"] for x in reports
                    }
                    lab.checked = time.time()
            else:
                lab.approved = {}
        except Exception:
            lab.approved = {}
            log.exception("research check")
        await asyncio.sleep(3600)
