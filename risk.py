"""Conservative isolated-margin estimates for the simulated shared account."""

import statistics
import math


def budget(lower, vol, dd):
    base = (
        0.0075
        if lower >= 0.5
        else 0.005
        if lower >= 0.25
        else 0.0025
        if lower >= 0.1
        else 0.001
    )
    cut = (
        0
        if dd >= 0.15
        else 0.25
        if dd >= 0.10
        else 0.5
        if dd >= 0.06
        else 0.75
        if dd >= 0.03
        else 1
    )
    return base * cut / max(1, vol)


def adaptive_budget(dd):
    return next(
        (
            limit
            for floor, limit in (
                (0.05, 0),
                (0.04, 0.00025),
                (0.03, 0.0005),
                (0.02, 0.00075),
            )
            if dd >= floor
        ),
        0.001,
    )


def correlated(a, b, returns):
    if a == b:
        return True
    left, right = returns.get(a, {}), returns.get(b, {})
    common = sorted(left.keys() & right.keys())[-720:]
    if len(common) < 720 or common[-1] - common[0] != 719 * 3600:
        return True
    try:
        return (
            abs(
                statistics.correlation(
                    [left[k] for k in common], [right[k] for k in common]
                )
            )
            >= 0.75
        )
    except statistics.StatisticsError:
        return True


def plan(
    symbol,
    side,
    price,
    stop,
    loss,
    qty,
    step,
    equity,
    fraction,
    margin_pct,
    max_lev,
    exposures,
    returns,
    *,
    adaptive=False,
):
    if (
        equity <= 0
        or len(exposures) >= 4
        or min(price, loss, qty, fraction, margin_pct) <= 0
    ):
        return {}
    used = sum(r for s, r, m in exposures)
    members = {symbol}
    for _ in exposures:
        connected = {
            s
            for s, _, _ in exposures
            if any(correlated(s, a, returns) for a in members)
        }
        if connected <= members:
            break
        members.update(connected)
    cluster = sum(r for s, r, m in exposures if s in members)
    single, total, group = (0.001, 0.004, 0.002) if adaptive else (0.0075, 0.02, 0.01)
    available = min(
        equity * min(single, fraction), equity * total - used, equity * group - cluster
    )
    margin = min(equity * margin_pct, equity * 0.40 - sum(m for s, r, m in exposures))
    if min(margin, available) <= 0:
        return {}
    # 1% allowance for maintenance, settlement and the distance to bankruptcy.
    lev_cap = min(
        10, int(max_lev), math.floor(1 / (3 * abs(price - stop) / price + 0.01))
    )
    if lev_cap < 1:
        return {}
    qty = round(
        math.floor(min(qty, available / loss, margin * lev_cap / price) / step) * step,
        10,
    )
    if qty <= 0:
        return {}
    lev = max(1, math.ceil(qty * price / margin - 1e-12))
    distance = price * (1 / lev - 0.01)
    return dict(
        qty=qty,
        risk=qty * loss,
        leverage=lev,
        liquidation=price - distance if side == "Buy" else price + distance,
    )


def mark(stats, quotes, guard):
    if any(p["current_pnl"] is None for p in quotes):
        guard["stale"] = True
        return
    eq = (
        stats["initial_balance"]
        + stats["total_pnl"]
        + sum(p["current_pnl"] for p in quotes)
    )
    peak = max(eq, guard.get("peak", stats["initial_balance"]))
    day = guard.setdefault("day_open", eq - stats["daily_pnl"])
    dd = max(0, (peak - eq) / max(0.01, peak))
    guard.update(
        equity=eq,
        peak=peak,
        dd=dd,
        stale=False,
        halted=guard.get("halted", False) or dd >= 0.05,
        daily=guard.get("daily", False) or eq <= day * 0.99,
    )


def charge(position, metric, now):
    """Use last known rate at settlement. Never apply the same timestamp twice."""
    m = position.setdefault("meta", {})
    due = m.get("due", 0)
    if due and now >= due:
        if position["timestamp"] < due:
            sign = 1 if position["side"] == "Buy" else -1
            paid = sign * m["rate"] * m["mark"] * position["qty"]
            m["funding"] = m.get("funding", 0) + paid
            position["funding_paid"] = m["funding"]
        m["due"] = 0
    if metric and metric.get("next_funding", 0) > now:
        m.update(
            due=metric["next_funding"], rate=metric["funding"], mark=metric["mark"]
        )
