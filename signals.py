"""Entry proposals. No balance or execution side effects."""

from dataclasses import dataclass


@dataclass(frozen=True)
class Signal:
    side: str
    entry: float
    sl: float
    tp: float
    reason: str
    level: int = 0
    wall: dict | None = None
    time_stop: int | None = None
    market: bool = False


def signals(strategy, cfg, bid, ask, frame, imbalance, confirmations, walls):
    mid = (bid + ask) / 2
    sr = frame["sr"]
    atr = sr["atr"]
    trend = frame["trend"]
    aligned = sum(v == trend for v in frame["mtf"].values()) >= cfg["mtf_min_confirms"]
    if strategy == "TREND":
        channel = frame.get("channel")
        atr = frame.get("atr60", 0)
        if not channel or atr <= 0 or not aligned:
            return
        side, level = channel
        if trend != ("BULLISH" if side == "Buy" else "BEARISH"):
            return
        if bid <= level if side == "Buy" else ask >= level:
            return
        if abs(level - mid) > atr:
            return
        long = trend == "BULLISH"
        if (imbalance if long else -imbalance) < 0:
            return
        closes = sr["closes"][-20:]
        tolerance = cfg["trend_price_tolerance_pct"]
        if long and mid < max(closes) * (1 - tolerance):
            return
        if not long and mid > min(closes) * (1 + tolerance):
            return
        entry = ask if long else bid
        direction = 1 if long else -1
        stop = max(atr * cfg["trend_sl_atr_mult"], entry * cfg["min_sl_distance_pct"])
        target = max(entry * cfg["trend_tp_pct"], atr * cfg["trend_tp_atr_mult"])
        yield Signal(
            "Buy" if long else "Sell",
            entry,
            entry - direction * stop,
            entry + direction * target,
            "Канал 24h + EMA + MTF",
            market=True,
            time_stop=172800,
        )
    elif strategy == "BREAKOUT":
        bo = frame["bo"]
        atr = frame["atr15"]
        if not bo["active"] or atr <= 0:
            return
        long = bo["side"] == "Buy"
        if (long and bid <= bo["high"]) or (not long and ask >= bo["low"]):
            return
        entry = ask if long else bid
        direction = 1 if long else -1
        stop = max(atr * cfg["breakout_sl_atr_mult"], entry * 0.006)
        target = 3 * atr
        yield Signal(
            bo["side"],
            entry,
            entry - direction * stop,
            entry + direction * target,
            "Пробой с объёмом",
            time_stop=cfg["breakout_time_stop"],
            market=True,
        )
    elif strategy == "GRID":
        if trend == "BEARISH" or frame["bo"]["active"]:
            return
        step = cfg["grid_step_pct"]
        levels = cfg["grid_levels"]
        for i in range(1, levels + 1):
            entry = mid * (1 - i * step)
            yield Signal(
                "Buy",
                entry,
                mid * (1 - (levels + 2) * step),
                entry * (1 + step * cfg["grid_tp_mult"]),
                f"GRID {i}",
                level=i,
                time_stop=cfg["grid_time_stop_seconds"],
            )
    elif strategy == "SWING":
        zone = frame.get("zone")
        if not zone:
            return
        sup, res, hour_trend, hour_atr = zone
        if hour_trend == "BULLISH" and sup <= mid <= sup + hour_atr / 2:
            side, entry, direction = "Buy", min(bid, sup * 1.0002), 1
        elif hour_trend == "BEARISH" and res - hour_atr / 2 <= mid <= res:
            side, entry, direction = "Sell", max(ask, res * 0.9998), -1
        else:
            return
        yield Signal(
            side,
            entry,
            entry - direction * hour_atr * cfg["swing_sl_atr_mult"],
            entry + direction * hour_atr * cfg["swing_tp_atr_mult"],
            "Поддержка / сопротивление 1h",
            time_stop=cfg["swing_time_stop"],
        )
    elif strategy == "WALL":
        if abs(confirmations) < cfg["imbalance_confirmation_ticks"]:
            return
        long = confirmations > 0
        if cfg["require_trend_alignment"] and (not aligned or trend != ("BULLISH" if long else "BEARISH")):
            return
        candidates = [w for w in walls if w["side"] == ("bid" if long else "ask")]
        if not candidates:
            return
        wall = min(candidates, key=lambda w: abs(mid - w["price"]))
        direction = 1 if long else -1
        price = wall["price"] * (1 + direction * cfg["limit_order_offset_pct"])
        entry = min(price, bid) if long else max(price, ask)
        stop = max(
            abs(wall["price"] - entry) + wall["price"] * cfg["sl_behind_wall_pct"],
            entry * cfg["min_sl_distance_pct"],
        )
        target = max(atr * cfg["tp_atr_mult"], entry * cfg["min_tp_pct"])
        yield Signal(
            "Buy" if long else "Sell",
            entry,
            entry - direction * stop,
            entry + direction * target,
            "Стена",
            wall=wall,
        )
