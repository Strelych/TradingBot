"""Forward-only matching on filled PULLBACK shadows. No trading callbacks."""

VERSION = "pullback-1"
MAX_COST_R = 0.25
RULES = ("base", "cost", "quality", "both")


def new(ts):
    return {
        "version": VERSION,
        "start": ts,
        "max_cost_r": MAX_COST_R,
        "excluded": 0,
        "outcomes": {
            rule: {
                "accepted": 0,
                "wins": 0,
                "net": 0,
                "r": 0,
                "stress": 0,
                "long": 0,
                "short": 0,
                "independent": 0,
                "independent_r": 0,
            }
            for rule in RULES
        },
    }


def decide(p, cfg, active):
    """Freeze inputs at the actual simulated entry, before management or exit."""
    meta = p["meta"]
    x = meta["features"]
    sign = 1 if p["side"] == "Buy" else -1
    entry, qty = p["entry_price"], p["qty"]
    # Known entry friction plus estimated exit at today's spread and fee settings.
    cost = p["entry_commission"] + qty * (
        meta["entry_friction"]
        + entry
        * (cfg["commission_taker"] + cfg["slippage_bps"] / 10000 + p["spread_pct"] / 2)
    )
    cost_r = cost / meta["risk"]
    quality = (
        x.get("trend5") == x.get("trend15") == sign and sign * x.get("flow", 0) > 0
    )
    cheap = cost_r <= MAX_COST_R
    # One common non-overlapping subset, chosen at entry independent of the filters.
    independent = not any(
        g.get("pullback", {}).get("independent") and "base" not in g["results"]
        for g in active.values()
    )
    return {
        "version": VERSION,
        "cost_r": cost_r,
        "independent": independent,
        "trend5": x.get("trend5"),
        "trend15": x.get("trend15"),
        "flow": x.get("flow"),
        "allow": {
            "base": True,
            "cost": cheap,
            "quality": quality,
            "both": cheap and quality,
        },
    }


def settle(stats, decision, side, result):
    for rule, accepted in decision["allow"].items():
        if not accepted:
            continue
        row = stats["outcomes"][rule]
        row["accepted"] += 1
        row["wins"] += int(result["net"] > 0)
        row["long" if side == "Buy" else "short"] += 1
        for key in ("net", "r", "stress"):
            row[key] += result[key]
        if decision["independent"]:
            row["independent"] += 1
            row["independent_r"] += result["r"]
