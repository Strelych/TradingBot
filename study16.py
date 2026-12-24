"""Forward-only v16. A separate observer, four independent paper books, no promotion."""

from copy import deepcopy
from dataclasses import replace
import math

import exit_study
import grid_study
import horizons16
import maker16
import pilot
import research
from signals import Signal, signals
from storage import DAY

EXITS = {
    "base": {},
    "one": {"be_r": 1},
    "later": {"be_r": 1.5},
    "fixed": {"fixed": True},
    "half": {"be_r": 1, "half_at": 1, "lock_at": 2},
    "atr": {"be_r": 1, "volatility": True},
}


def aligned(frame, btc, x, sign):
    direction = "BULLISH" if sign == 1 else "BEARISH"
    trend = frame.get("trends", {})
    return (
        trend.get("60") == trend.get("240") == direction
        and btc.get("trends", {}).get("60") == direction
        and x.get("relative_volume", 0) > 1
        and x.get("oi", 0) > 0
        and sign * x.get("flow", 0) > 0
    )


def retest(frame, btc, x, bid, ask):
    """First closed minute confirming a retest after the hourly channel breakout."""
    channel = frame.get("channel")
    atr = frame.get("atr60", 0)
    closes = frame["sr"]["closes"]
    if not channel or atr <= 0 or len(closes) < 3:
        return
    d, level = channel
    sign = 1 if d == "Buy" else -1
    entry = ask if sign == 1 else bid
    if not aligned(frame, btc, x, sign):
        return
    # The crossing candle is a full hour. Disallow touches prior to its close.
    hour = frame.get("hour")
    if not hour or frame["minute"] - int(hour[-1][0]) // 60000 < 62:
        return
    if (
        abs(closes[-2] - level) > 0.25 * atr
        or sign * (closes[-1] - closes[-2]) <= 0
        or sign * (closes[-1] - level) <= 0
        or not 0 < sign * (entry - level) <= 0.75 * atr
    ):
        return
    stop = max(1.5 * atr, 0.006 * entry)
    return Signal(
        d,
        entry,
        entry - sign * stop,
        entry + 3 * sign * stop,
        "TREND v2",
        market=True,
        time_stop=3 * DAY,
    )


def pullback(frame, btc, x, bid, ask):
    """15m EMA retest with closed-minute resumption and higher-timeframe confirmation."""
    ema = x.get("ema", 0)
    atr = frame.get("atr15", 0)
    closes = frame["sr"]["closes"]
    sign = 1 if x.get("slope", 0) > 0 else -1
    if (
        not ema
        or atr <= 0
        or len(closes) < 4
        or x.get("adx", 0) < 25
        or not aligned(frame, btc, x, sign)
    ):
        return
    entry = ask if sign == 1 else bid
    if (
        sign * x.get("trend15", 0) <= 0
        or abs(closes[-2] - ema) > 0.5 * atr
        or sign * (closes[-2] - closes[-3]) >= 0
        or sign * (closes[-1] - closes[-2]) <= 0
        or sign * (closes[-1] - ema) <= 0
        or not 0 < sign * (entry - ema) <= atr
    ):
        return
    stop = max(1.75 * atr, 0.007 * entry)
    return Signal(
        "Buy" if sign == 1 else "Sell",
        entry,
        entry - sign * stop,
        entry + sign * stop * 2.75,
        "PULLBACK v3",
        market=True,
        time_stop=DAY,
    )


def resting(sig, frame, bid, ask):
    sign = 1 if sig.side == "Buy" else -1
    tick = frame["info"]["tick"]
    anchor = frame["channel"][1] if sig.reason == "TREND v2" else frame["reg"]["ema"]
    px = min(bid, anchor) if sign == 1 else max(ask, anchor)
    px = (math.floor(px / tick) if sign == 1 else math.ceil(px / tick)) * tick
    shift = px - sig.entry
    return replace(sig, entry=px, sl=sig.sl + shift, tp=sig.tp + shift, market=False)


def check_selective(score, cost):
    if score.get("n", 0) < 100:
        return "меньше 100 наблюдений"
    if (score.get("lower") or 0) <= cost * 0.5:
        return "нет преимущества при расходах ×1,5"
    if score.get("reason") != "допуск":
        return score.get("reason") or "нет допуска"
    return ""


def fees(p, net, px, paid):
    """Static re-pricing of the same fills, including the same realized funding."""
    entry = p["qty"] * p["entry_price"]
    exit_notional = px * p["qty"]
    rate = exit_study.VIP0[
        "taker" if p["meta"]["estimate"]["market_order"] else "maker"
    ]
    return (
        net
        + p["entry_commission"]
        + paid
        - entry * rate
        - exit_notional * exit_study.VIP0["taker"]
    )


class Study(pilot.Study):
    revision = "v16.3-1"
    database = "study16.db"
    accounts = ("alpha", "maker", "selective", "adaptive_exit")

    def __init__(self, source):
        super().__init__(source)
        self.models = {}
        self.predictions = {}
        self.data.setdefault(
            "maker",
            dict(
                watch={}, history={}, samples=0, fills=0, excluded=0, brier=0, tested=0
            ),
        )
        self.data.setdefault(
            "matched",
            dict(
                pending={},
                finished=0,
                excluded=0,
                rules={
                    k: dict(r=0, stress=0, wins=0, partial=0, stops=0) for k in EXITS
                },
            ),
        )
        self.data.setdefault("minutes", dict(last=-1, ready=0))
        self.data.setdefault("forecasts", [])
        for k, b in self.books.items():
            b.exit_variant = (
                EXITS["atr"] if k == "adaptive_exit" else {"buffer": pilot.BUFFER}
            )
            audit = self.data["stats"][k].setdefault(
                "audit",
                dict(vip=0, best=0, symbols={}, active=[], independent=0, fence=None),
            )
            audit.setdefault("recipes", {})

    def review(self):
        # Do not train on or overwrite the v15.3 history.
        self.last_review = self.now

    def multiplier(self, b, a, d):
        if b.book_id == "selective":
            return min(0.5, self.source.multiplier(b, a, d))
        return 0.5

    def pending_signal(self, po, frame):
        p = po.meta["estimate"]
        if p["regime"] != frame["reg"].get("regime"):
            return False
        if p["recipe"] in ("PULLBACK v3", "TREND v2"):
            btc = self.main.frames.get("BTCUSDT", {})
            rank = self.lab.ranks.get(po.symbol, {})
            sign = 1 if po.side == "Buy" else -1
            return (
                0 <= self.now - btc.get("ts", 0) <= 60
                and self.bot.fresh_book("BTCUSDT", self.now)
                and aligned(frame, btc, rank.get("features", {}), sign)
            )
        if p["recipe"] == "GRID v3":
            return frame["reg"].get("adx", 100) <= 25
        return any(
            r["strategy"] == po.strategy
            and r["side"] == po.side
            and r.get("level") == po.grid_level
            and (r["practice"] or r["eligible"])
            and not check_selective(
                dict(r["score"], reason=r.get("reason")), p["cost_r"]
            )
            for r in self.lab.ranks.get(po.symbol, {}).get("candidates", [])
        )

    def expiry(self, po):
        return (
            maker16.TTL
            if po.meta["estimate"]["book"] == "maker"
            else super().expiry(po)
        )

    def order(self, b, po, kind, now=None):
        super().order(b, po, kind, now)
        if kind == "fill":
            a = self.data["stats"][b.book_id]["audit"]
            # Reserve the non-overlapping cohort before seeing the outcome.
            if a["fence"] is None:
                a["fence"] = po.order_id

    def settle(self, b, p, net, px, fee, label, now):
        super().settle(b, p, net, px, fee, label, now)
        a = self.data["stats"][b.book_id]["audit"]
        if a["fence"] == p["meta"]["order"]:
            a["independent"] += 1
            a["fence"] = None
        day = int((now - self.data["start"]) // DAY)
        if day not in a["active"]:
            a["active"].append(day)
        a["vip"] += fees(p, net, px, fee)
        recipe = p["meta"]["estimate"]["recipe"]
        row = a["recipes"].setdefault(
            recipe + ":" + p["side"], dict(n=0, wins=0, net=0)
        )
        row["n"] += 1
        row["wins"] += int(net > 0)
        row["net"] += net
        a["best"] = max(net, a["best"])
        s = p["symbol"]
        a["symbols"][s] = a["symbols"].get(s, 0) + net
        # The private history for recipe variants must never enter League.rows.
        self.data["history"].clear()

    def track(self, p, info):
        matches = self.data["matched"]
        if len(matches["pending"]) >= 64:
            matches["excluded"] += 1
            return
        clone = dict(p, meta={k: v for k, v in p["meta"].items() if k != "estimate"})
        matches["pending"][str(p["meta"]["order"])] = dict(
            symbol=p["symbol"],
            info=dict(info),
            start=self.now,
            risk=p["meta"]["risk"],
            qty=p["qty"],
            notional=p["notional"],
            results={},
            copies={k: deepcopy(clone) for k in EXITS},
        )

    def compare_exits(self, removed=()):
        db = self.data["matched"]
        for uid, g in list(db["pending"].items()):
            s = g["symbol"]
            if (
                s in removed
                or self.now - self.data["last"] > 10
                or not self.bot.fresh_book(s, self.now)
            ):
                del db["pending"][uid]
                db["excluded"] += 1
                continue
            if removed:
                continue
            book = self.main.orderbooks[s]
            bid, ask = max(book["bids"]), min(book["asks"])
            frame = self.main.frames.get(s)
            for k, p in list(g["copies"].items()):
                buy = p["side"] == "Buy"
                px = bid if buy else ask
                g["visible"] = book["bids" if buy else "asks"][px]
                if frame and self.now - frame["ts"] <= 60:
                    p["atr"] = self.bot.strategy_atr(frame, p["strategy"]) or p["atr"]
                row = exit_study.advance(
                    self.bot,
                    g,
                    p,
                    "steps" if k == "half" else k,
                    self.now,
                    px,
                    (ask + bid) / 2,
                    p["atr"],
                    self.main.market.metrics.get(s),
                    variant=EXITS[k],
                )
                if row:
                    g["results"][k] = row
                    del g["copies"][k]
            if not g["copies"]:
                db["finished"] += 1
                for k, r in g["results"].items():
                    st = db["rules"][k]
                    st["wins"] += int(r["r"] > 0)
                    st["r"] += r["r"]
                    st["stress"] += r["stress"]
                    st["stops"] += int(r["reason"] == "STOP_LOSS")
                    st["partial"] += int(r["partial"])
                self.event(
                    self.books["adaptive_exit"],
                    "matched",
                    symbol=s,
                    order=uid,
                    start=g["start"],
                    outcomes=g["results"],
                )
                del db["pending"][uid]

    def retire(self, symbols, now):
        self.now = now
        self.compare_exits(symbols)
        maker16.update(self, symbols)
        super().retire(symbols, now)

    def forecast(self, s, a, d, x, t):
        key = (s, a, d)
        item = self.predictions.get(key)
        if not item or item[0] != t or item[1] != self.ml.get("checked"):
            item = (t, self.ml.get("checked"), horizons16.predict(self, d, x))
            self.predictions[key] = item
        return item[2]

    def consider(
        self, s, a, sig, recipe, book, frame, bid, ask, imb, x, forecast, score=None
    ):
        q = pilot.economics(self.bot, sig, frame, bid, ask, x, self.now)
        sign = 1 if sig.side == "Buy" else -1
        score = score or {}
        p = dict(
            book=book,
            symbol=s,
            strategy=a,
            side=sig.side,
            recipe=recipe,
            level=sig.level,
            lane="practice",
            entry=sig.entry,
            sl=sig.sl,
            tp=sig.tp,
            signal_ts=self.lab.ranks[s]["ts"],
            regime=frame["reg"]["regime"],
            forecast=forecast,
            market_order=sig.market,
            imbalance=sign * imb,
            lower=score.get("lower"),
            n=score.get("n", 0),
            **q,
        )
        why = ""
        if q["rr"] < 1.2:
            why = "цель меньше 1,2 R"
        elif q["cost_r"] > (0.25 if a == "PULLBACK" else 0.35):
            why = "высокие расходы"
        elif book == "maker":
            if a == "GRID":
                why = pilot.quality(a, sig, x, q, frame)
            if not why:
                why = maker16.observe(self, p, sig, frame, bid, ask)
        if book == "selective" and not why:
            why = check_selective(score, q["cost_r"])
        return p, why, (sig, frame, bid, ask, imb)

    def offers(self):
        btc = self.main.frames.get("BTCUSDT", {})
        ref_ok = (
            0 <= self.now - btc.get("ts", 0) <= 60
            and self.bot.fresh_book("BTCUSDT", self.now)
            and btc.get("reg", {}).get("regime") not in research.UNSAFE
        )
        cfg = self.bot.CONFIG
        forecast_rows = []
        for s in cfg["symbols"]:
            f = self.main.frames.get(s)
            rank = self.lab.ranks.get(s, {})
            if (
                not f
                or not 0 <= self.now - f["ts"] <= 60
                or s not in self.source.prepared
                or not self.bot.fresh_book(s, self.now)
                or not 0 <= self.now - rank.get("ts", 0) <= 10
            ):
                continue
            ob = self.main.orderbooks[s]
            bid, ask = max(ob["bids"]), min(ob["asks"])
            imb, ctr, walls = self.source.prepared[s]
            regime = f["reg"].get("regime", "uncertain")
            safe = regime not in research.UNSAFE
            for row in rank["candidates"]:
                a, d, level = row["strategy"], row["side"], row["level"]
                if level > 1:
                    continue
                x = self.source.features.get((s, a, d, level))
                if (
                    not x
                    or not x.get("fresh")
                    or not 0 <= self.now - x.get("ts", 0) < 180
                ):
                    continue
                prediction = self.forecast(s, a, d, x, rank["ts"])
                forecast_rows.append(
                    dict(
                        symbol=s,
                        strategy=a,
                        side=d,
                        forecast=prediction,
                        reason=row.get("reason"),
                    )
                )
                if not safe or not (row["practice"] or row["eligible"]):
                    continue
                sig = next(
                    (
                        v
                        for v in signals(a, cfg, bid, ask, f, imb, ctr, walls)
                        if v.side == d and v.level == level
                    ),
                    None,
                )
                if not sig:
                    continue
                score = dict(row.get("score", {}), reason=row.get("reason"))
                yield self.consider(
                    s, a, sig, a, "selective", f, bid, ask, imb, x, prediction, score
                )
                if a == "GRID":
                    limit = pilot.variant(sig, a, f, bid, ask, cfg)
                    yield self.consider(
                        s, a, limit, "GRID v3", "maker", f, bid, ask, imb, x, prediction
                    )
                # Same actual market fill for every alternative exit.
                if sig.market:
                    yield self.consider(
                        s, a, sig, a, "adaptive_exit", f, bid, ask, imb, x, prediction
                    )
            x = dict(rank.get("features", {}), regime=regime)
            if not (
                safe
                and ref_ok
                and x.get("fresh")
                and 0 <= self.now - x.get("ts", 0) < 180
            ):
                continue
            for a, setup, market_book in (
                ("TREND", retest, "alpha"),
                ("PULLBACK", pullback, "adaptive_exit"),
            ):
                if self.bot.get_param(s, "strategy") not in ("AUTO", a):
                    continue
                sig = setup(f, btc, x, bid, ask)
                if not sig:
                    continue
                side = sig.side
                vec = dict(
                    x,
                    strategy=a,
                    symbol=s,
                    direction=1 if side == "Buy" else -1,
                    limit_order=0,
                    horizon=sig.time_stop,
                )
                prediction = horizons16.predict(self, side, vec)
                forecast_rows.append(
                    dict(
                        symbol=s,
                        strategy=sig.reason,
                        side=side,
                        forecast=prediction,
                        reason="исследование",
                    )
                )
                yield self.consider(
                    s, a, sig, sig.reason, market_book, f, bid, ask, imb, x, prediction
                )
                yield self.consider(
                    s,
                    a,
                    resting(sig, f, bid, ask),
                    sig.reason,
                    "maker",
                    f,
                    bid,
                    ask,
                    imb,
                    x,
                    prediction,
                )
        self.data["forecasts"] = forecast_rows

    def rank(self):
        def priority(row):
            p = row[0]
            net = p.get("execution", {}).get("per_order")
            return (
                p["lower"] if p["lower"] is not None else -100,
                p["recipe"] in ("TREND v2", "PULLBACK v3"),
                net if net is not None else 0,
                -p["cost_r"],
            )

        choices = []
        for p, why, args in sorted(self.offers(), key=priority, reverse=True):
            b = self.books[p["book"]]
            s, a = p["symbol"], p["strategy"]
            reason = why or pilot.capacity(b, a) or self.enter(b, p, *args)
            if not reason and b.book_id == "adaptive_exit":
                self.track(b.open_positions[s], args[1]["info"])
            choice = dict(p, reason=reason or "принято")
            choices.append(choice)
            key = (b.book_id, s, p["recipe"], p["side"])
            stamp = (reason, int(self.now // 300))
            if not reason or self.seen.get(key) != stamp:
                self.seen[key] = stamp
                metrics = self.lab.ranks[s].get("features", {})
                self.event(
                    b,
                    "decision",
                    **choice,
                    features={k: metrics[k] for k in research.FIELDS if k in metrics},
                )
                if reason:
                    grid_study.count(self.data["stats"][b.book_id]["blocked"], reason)
        self.data["choices"] = choices

    def tick(self, now):
        self.now = now
        self.compare_exits()
        maker16.update(self)
        m = self.data["minutes"]
        minute = int((now - self.data["start"]) // 60)
        if minute != m["last"]:
            m["ready"] += int(self.source.healthy(now) and self.main.is_trading)
            m["last"] = minute
        super().tick(now)

    def report(self):
        report = super().report()
        maker = self.data["maker"]
        mat = self.data["matched"]
        m = self.data["minutes"]
        report.update(
            ready=m["ready"] / max(1, m["last"] + 1),
            forecasts=self.data["forecasts"],
            execution=dict(
                samples=maker["samples"],
                fills=maker["fills"],
                pending=len(maker["watch"]),
                excluded=maker["excluded"],
                brier=maker["brier"] / maker["tested"] if maker["tested"] else None,
                groups={k: maker16.forecast(v) for k, v in maker["history"].items()},
            ),
            matched=dict(
                finished=mat["finished"],
                pending=len(mat["pending"]),
                excluded=mat["excluded"],
                rules=mat["rules"],
            ),
            fees=dict(
                maker=self.bot.CONFIG["commission_maker"],
                taker=self.bot.CONFIG["commission_taker"],
            ),
            reference=exit_study.VIP0,
        )
        for k, r in report["books"].items():
            b = self.books[k]
            a = self.data["stats"][k]["audit"]
            r.update(
                vip=a["vip"],
                independent=a["independent"],
                active=len(a["active"]),
                recipes=a["recipes"],
                without_best=r["net"] - a["best"],
                without_pair=r["net"] - max([0, *a["symbols"].values()]),
                orders=[
                    dict(
                        symbol=o.symbol,
                        side=o.side,
                        price=o.price,
                        qty=o.qty,
                        recipe=o.meta["estimate"]["recipe"],
                    )
                    for o in b.pending_orders
                ],
            )
            r["checks"] = dict(
                days=m["last"] >= 30 * 1440,
                trades=r["independent"] >= 100,
                active=r["active"] >= 20,
                profit=r["net"] > 0,
                factor=r["profit"] > 0 and r["profit"] >= 1.2 * r["loss"],
                stress=r["stress"] > 0,
                dd=r["dd"] < 0.05,
                ready=report["ready"] >= 0.95,
                diversity=r["without_best"] > 0 and r["without_pair"] > 0,
            )
        return report


class Observer(grid_study.Observer):
    factory = Study
    label = "v16"
