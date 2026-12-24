"""Forward study of resting quotes, including quotes rejected by the learned filter."""

import math
import statistics
import risk

TTL = 180
FOLLOW = 300


def bucket(p):
    return ":".join(
        [
            p["recipe"],
            p["side"],
            p["regime"],
            "aligned" if p["imbalance"] >= 0.15 else "weak",
        ]
    )


def forecast(rows):
    # Beta(1,1) smoothing. A cancelled order has zero realized opportunity.
    fills = [r for r in rows if r is not None]
    n = len(fills)
    prob = (n + 1) / (len(rows) + 2)
    net = statistics.mean(r[0] for r in fills) if n else None
    return dict(
        n=len(rows),
        fills=n,
        fill=prob if rows else None,
        adverse=(1 + sum(r[1] for r in fills)) / (n + 2) if n else None,
        recovery=(1 + sum(r[2] for r in fills)) / (n + 2) if n else None,
        net=net,
        per_order=net * prob if n else None,
    )


def veto(pred):
    if pred["n"] >= 100 and pred["fill"] < 0.02:
        return "малая вероятность исполнения"
    if pred["fills"] >= 20:
        if pred["adverse"] > 0.60:
            return "цена часто идёт против заявки"
        if pred["net"] <= 0 or pred["recovery"] < 0.35:
            return "нет преимущества после исполнения"
    return ""


def observe(st, p, sig, frame, bid, ask):
    db = st.data["maker"]
    key = bucket(p)
    pred = forecast(db["history"].get(key, []))
    p["execution"] = pred
    s = p["symbol"]
    info = frame["info"]
    price = st.bot.round_tick(sig.entry, info)
    if price <= 0 or (price >= ask if p["side"] == "Buy" else price <= bid):
        return "лимит пересекает спред"
    # One unlevered minimum-lot counterfactual per pair. Its examples are
    # never counted as account trades. Rejected proposals continue to produce labels.
    if s not in db["watch"]:
        qty = round(
            math.ceil(
                max(info["min_qty"], info.get("min_value", 0) / price)
                / info["qty_step"]
            )
            * info["qty_step"],
            10,
        )
        db["watch"][s] = dict(
            key=key,
            side=p["side"],
            sign=1 if p["side"] == "Buy" else -1,
            price=price,
            mid=(bid + ask) / 2,
            ts=st.now,
            seen=st.now,
            qty=qty,
            meta={},
            forecast=pred,
        )
    return veto(pred)


def update(st, removed=()):
    db = st.data["maker"]
    for s, w in list(db["watch"].items()):
        if s in removed or st.now - w["seen"] > 10 or not st.bot.fresh_book(s, st.now):
            del db["watch"][s]
            db["excluded"] += 1
            continue
        if removed:
            continue
        w["seen"] = st.now
        book = st.main.orderbooks[s]
        bid, ask = max(book["bids"]), min(book["asks"])
        buy = w["sign"] == 1
        px = bid if buy else ask
        entry = w["price"]
        if "timestamp" not in w:
            if st.now - w["ts"] >= TTL:
                finish(st, s, w, None)
                continue
            if ask > entry if buy else bid < entry:
                continue
            levels = book["asks" if buy else "bids"]
            if (
                sum(
                    q for price, q in levels.items() if w["sign"] * (entry - price) >= 0
                )
                < w["qty"]
            ):
                continue
            w.update(timestamp=st.now, recovered=False)
        risk.charge(w, st.main.market.metrics.get(s), st.now)
        elapsed = st.now - w["timestamp"]
        w["recovered"] |= w["sign"] * (px - w["mid"]) >= 0
        if elapsed >= 60 and "adverse" not in w:
            w["adverse"] = w["sign"] * (px - entry) < 0
        if elapsed >= FOLLOW:
            out = st.bot.market_price(px, "Sell" if buy else "Buy")
            cfg = st.bot.CONFIG
            net = (
                w["sign"] * (out - entry)
                - entry * cfg["commission_maker"]
                - out * cfg["commission_taker"]
                - w["meta"].get("funding", 0) / w["qty"]
            )
            finish(st, s, w, [10000 * net / entry, w["adverse"], w["recovered"]])


def finish(st, s, w, outcome):
    db = st.data["maker"]
    del db["watch"][s]
    rows = db["history"].setdefault(w["key"], [])
    rows.append(outcome)
    del rows[:-500]
    db["samples"] += 1
    db["fills"] += int(outcome is not None)
    if w["forecast"]["fill"] is not None:
        db["brier"] += (w["forecast"]["fill"] - int(outcome is not None)) ** 2
        db["tested"] += 1
    st.event(
        st.books["maker"],
        "execution",
        symbol=s,
        side=w["side"],
        group=w["key"],
        start=w["ts"],
        predicted=w["forecast"],
        outcome=outcome,
    )
