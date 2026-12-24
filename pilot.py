"""v15.3 paper-only observer. No writes to the paired experiment or its samples."""

from dataclasses import replace
import math
import statistics

import grid_study
import learning
import research
from signals import signals
from storage import PRIVATE_DB

PORTFOLIO = "pilot"
PROBES = {"GRID": "grid3", "PULLBACK": "pullback2"}
BUFFER = 0.0005
SLOW = {"TREND", "SWING"}


def variant(sig, strategy, frame, bid, ask, cfg):
    if strategy != "GRID":
        return sig
    # One maker level. Avoid the old broad ladder stop with a very small TP.
    mid = (bid + ask) / 2
    sign = 1 if sig.side == "Buy" else -1
    step = min(0.006, max(0.0025, 2.5 * frame["sr"]["atr_pct"]))
    entry = mid * (1 - sign * step)
    stop = max(step, 0.0035)
    friction = (
        cfg["commission_maker"] + cfg["commission_taker"] + cfg["slippage_bps"] / 10000
    )
    target = 1.5 * stop + 3 * friction
    return replace(
        sig,
        entry=entry,
        sl=entry * (1 - sign * stop),
        tp=entry * (1 + sign * target),
        time_stop=min(7200, sig.time_stop),
        reason="GRID v3",
    )


def economics(bot, sig, frame, bid, ask, x, now):
    """Project a round trip at executable quotes, never deduct these estimates from PnL."""
    cfg = bot.CONFIG
    sign = 1 if sig.side == "Buy" else -1
    sell = "Sell" if sign == 1 else "Buy"
    info = frame["info"]
    mid = (bid + ask) / 2
    entry = (
        bot.market_price(sig.entry, sig.side)
        if sig.market
        else bot.round_tick(sig.entry, info)
    )
    target = bot.market_price(bot.round_tick(sig.tp, info), sell)
    stop = bot.market_price(bot.round_tick(sig.sl, info), sell)
    fee = entry * cfg["commission_taker" if sig.market else "commission_maker"]
    due = x.get("next_funding", 0)
    funding = (
        entry * max(0, sign * x.get("funding", 0))
        if now <= due <= now + (sig.time_stop or cfg["time_stop_seconds"])
        else 0
    )
    gain = sign * (target - entry) - fee - target * cfg["commission_taker"] - funding
    loss = abs(stop - entry) + fee + stop * cfg["commission_taker"] + funding
    # Stop and target are triggered on the exit quote. The spread estimate
    # below is only a friction diagnostic and a stress-test increment.
    cost = (
        fee
        + target * cfg["commission_taker"]
        + funding
        + abs(target - bot.round_tick(sig.tp, info))
    )
    cost += (abs(entry - mid) if sig.market else 0) + (ask - bid) / 2
    return dict(rr=gain / max(loss, 1e-12), cost_r=cost / max(loss, 1e-12))


def quality(strategy, sig, x, quote, frame):
    sign = 1 if sig.side == "Buy" else -1
    if quote["rr"] < 1.2:
        return "малая чистая цель"
    if quote["cost_r"] > (0.25 if strategy == "PULLBACK" else 0.35):
        return "дорогое исполнение"
    if strategy == "PULLBACK":
        if (
            sign * x.get("mtf", 0) < 1
            or sign * x.get("flow", 0) <= 0
            or sign * x.get("trend5", 0) <= 0
            or sign * x.get("trend15", 0) <= 0
            or x.get("adx", 0) < 25
        ):
            return "нет подтверждения отката"
    if strategy == "GRID":
        if (
            frame["bo"]["active"]
            or x.get("regime") not in ("level", "range", "squeeze")
            or sign * x.get("imbalance", 0) < 0.08
        ):
            return "нет подтверждения сетки"
    return ""


def rating(rows, quote):
    # Rows are non-overlapping within each strategy and side. Already net of costs.
    vals = [r[-1] for r in rows[-60:]]
    if not vals:
        return dict(n=0, expected=None, lower=None)
    avg = statistics.mean(vals)
    error = 1.645 * max(0.2, statistics.pstdev(vals)) / math.sqrt(len(vals))
    return dict(n=len(vals), expected=avg, lower=avg - error - 0.5 * quote["cost_r"])


def protection(rows, old, now):
    """Directional stop on the pilot only. Collect fresh evidence in independent probes."""
    if old.get("paused"):
        # Skip the first post-stop close, which may have entered before the stop.
        new = [r[-1] for r in rows if r[0] > old["since"]][1:]
        if (
            len(new) < 12
            or rating([[v] for v in new[-12:]], {"cost_r": 0})["lower"] <= 0
        ):
            return old
        return dict(scale=0.5, paused=False, since=now, recovered=True)
    if old.get("recovered") and sum(r[0] > old["since"] for r in rows) < 10:
        return old
    vals = [r[-1] for r in rows[-20:]]
    if (len(vals) >= 12 and max(vals[-12:]) <= 0) or (
        len(vals) == 20 and statistics.mean(vals) <= -0.10
    ):
        return dict(scale=0, paused=True, since=now)
    half = len(vals) < 10 or sum(vals[-10:]) < 0
    return dict(scale=0.5 if half else 1, paused=False)


def capacity(book, strategy):
    used = [p["strategy"] for p in book.open_positions.values()]
    used.extend(po.strategy for po in book.pending_orders)
    if strategy in SLOW and sum(a in SLOW for a in used) >= 2:
        return "два места заняты долгими позициями"
    if used.count(strategy) >= 2:
        return "два места заняты стратегией"
    return ""


class Study(grid_study.Study):
    revision = "pilot-15.3-1"
    database = PRIVATE_DB
    accounts = (PORTFOLIO, *PROBES.values())

    def __init__(self, source):
        super().__init__(source)
        self.ml, self.model, self.ml_error = {}, None, ""
        self.last_rank = 0
        self.last_review = 0
        self.seen = {}
        self.data.setdefault("directions", {})
        self.data.setdefault("curve", [])
        self.data.setdefault("choices", [])
        self.data.setdefault("changes", [])
        for b in self.books.values():
            b.exit_variant = {"buffer": BUFFER}
            self.data["stats"][b.book_id].setdefault("results", {})

    def history(self, a, side):
        if a in PROBES:
            return self.data["history"].get(a + ":" + side, [])
        # dict.get avoids populating the official defaultdict.
        return list(self.source.rows.get((a, side), ()))

    def review(self):
        for a in research.STRATEGIES:
            for side in ("Buy", "Sell"):
                key = a + ":" + side
                old = self.data["directions"].get(key, {})
                new = protection(self.history(a, side), old, self.now)
                self.data["directions"][key] = new
                if old and new != old:
                    change = dict(ts=self.now, direction=key, scale=new["scale"])
                    self.data["changes"].append(change)
                    del self.data["changes"][:-30]
                    self.event(
                        self.books[PORTFOLIO],
                        "policy",
                        direction=key,
                        scale=new["scale"],
                    )
        self.last_review = self.now

    def multiplier(self, b, a, d):
        if b.book_id != PORTFOLIO:
            return 0.5
        private = self.data["directions"].get(a + ":" + d, {}).get("scale", 0.5)
        return min(private, self.source.multiplier(b, a, d))

    def link(self, b, po, pick, now):
        po.meta.update(order=po.order_id, level=po.grid_level)
        self.data["stats"][b.book_id]["placed"] += 1
        self.event(
            b,
            "placed",
            order=po.order_id,
            symbol=po.symbol,
            strategy=po.strategy,
            side=po.side,
            qty=po.qty,
            price=po.price,
            sl=po.sl,
            tp=po.tp,
            decision=pick,
            risk=po.meta["risk"],
        )

    def order(self, b, po, kind, now=None):
        stats = self.data["stats"][b.book_id]
        if kind == "cancel":
            stats["cancelled"] += 1
        else:
            stats["filled"] += 1
            stats["partial"] += int("requested_qty" in po.meta)
        self.event(
            b,
            kind,
            order=po.order_id,
            symbol=po.symbol,
            strategy=po.strategy,
            side=po.side,
            qty=po.qty,
            price=po.price,
            reason=po.meta.get("cancel_reason", ""),
        )

    def settle(self, b, p, net, px, fee, label, now):
        m = p["meta"]
        cost = (
            fee
            + p["entry_commission"]
            + max(0, m.get("funding", 0))
            + p["qty"] * (m.get("entry_friction", 0) + abs(px - self.mid))
        )
        b.metrics["cost"] += cost
        if m["decision_time"] >= b.metrics["fence"]:
            b.metrics.update(independent=b.metrics["independent"] + 1, fence=now)
        day = int((now - self.data["start"]) // 86400)
        if day != b.metrics["last"]:
            b.metrics.update(last=day, active=b.metrics["active"] + 1)
        b.metrics["profit" if net > 0 else "loss"] += abs(net)
        stats = self.data["stats"][b.book_id]
        key = p["strategy"] + ":" + p["side"]
        r = stats["results"].setdefault(key, dict(n=0, net=0, wins=0))
        r["n"] += 1
        r["net"] += net
        r["wins"] += int(net > 0)
        if b.book_id != PORTFOLIO:
            history = self.data["history"].setdefault(key, [])
            if not history or m["decision_time"] >= history[-1][0]:
                history.append([now, m["net_r"]])
                del history[:-200]
        self.event(
            b,
            "closed",
            order=m["order"],
            symbol=p["symbol"],
            strategy=p["strategy"],
            side=p["side"],
            price=px,
            reason=label,
            net=net,
            r=m["net_r"],
            cost=cost,
        )

    def pending_signal(self, po, frame):
        return po.strategy == "GRID" or any(
            r["strategy"] == po.strategy and r["side"] == po.side
            and (r["practice"] or r["eligible"])
            for r in self.lab.ranks.get(po.symbol, {}).get("candidates", [])
        )

    def expiry(self, po):
        return 600 if po.strategy=="GRID" else self.bot.CONFIG["order_timeout_seconds"]

    def manage(self, b):
        bot, now = self.bot, self.now
        bot.roll_day(now, b)
        bot.guard_account(now, b)
        live = {p["symbol"] for p in b.open_positions.values()} | {
            p.symbol for p in b.pending_orders
        }
        for s in live:
            fresh = bot.fresh_book(s, now)
            if fresh:
                ob = self.main.orderbooks[s]
                bid, ask = max(ob["bids"]), min(ob["asks"])
                self.mid = (bid + ask) / 2
                frame = self.main.frames.get(s)
                bot.manage_exits(s, now, frame, bid, ask, account=b)
            for po in list(b.pending_orders):
                if po.symbol != s:
                    continue
                a = po.strategy
                if not fresh:
                    self.cancel(b, po, "нет стакана")
                    continue
                reason = bot.block_reason(
                    s, now, (ask - bid) / self.mid, frame, a, po.commission, account=b
                )
                if not reason and (
                    now - po.created_at
                    >= self.expiry(po)
                    or not self.multiplier(b, a, po.side)
                    or not bot.CONFIG["paper_exploration"]
                    or bot.get_param(s, "strategy") not in ("AUTO", a)
                    or not self.pending_signal(po, frame)
                    or bot.get_param(s, "allowed_side") not in ("BOTH", po.side)
                    or bot.total_notional(account=b) > bot.CONFIG["max_total_notional"]
                    or (
                        a == "GRID"
                        and (
                            frame["bo"]["active"]
                            or frame["reg"]["regime"]
                            not in ("range", "level", "squeeze")
                            or frame["trend"]
                            == ("BEARISH" if po.side == "Buy" else "BULLISH")
                        )
                    )
                ):
                    reason = "изменение условий или срок"
                if reason:
                    self.cancel(b, po, reason)
                    continue
                if ask <= po.price if po.side == "Buy" else bid >= po.price:
                    available = {k: dict(ob[k]) for k in ("bids", "asks")}
                    if not bot.limit_fill(po, available, frame["info"], account=b):
                        self.cancel(b, po, "недостаточно объёма")
                        continue
                    b.pending_orders.remove(po)
                    bot.fill(po, now, frame, account=b)
                    bot.manage_exits(s, now, frame, bid, ask, account=b)
            bot.guard_account(now, b)

    def offers(self):
        bot, now = self.bot, self.now
        for s in bot.CONFIG["symbols"]:
            rank = self.lab.ranks.get(s, {})
            frame = self.main.frames.get(s)
            if (
                not frame
                or s not in self.source.prepared
                or not bot.fresh_book(s, now)
                or not 0 <= now - rank.get("ts", 0) <= 10
                or frame["reg"].get("regime", "uncertain") in research.UNSAFE
            ):
                continue
            ob = self.main.orderbooks[s]
            bid, ask = max(ob["bids"]), min(ob["asks"])
            imb, ctr, walls = self.source.prepared[s]
            for row in rank["candidates"]:
                if not (row["practice"] or row["eligible"]) or row["level"] > 1:
                    continue
                a, d, level = row["strategy"], row["side"], row["level"]
                original = next(
                    (
                        p
                        for p in signals(
                            a, bot.CONFIG, bid, ask, frame, imb, ctr, walls
                        )
                        if p.level == level and p.side == d
                    ),
                    None,
                )
                if not original:
                    continue
                x = self.source.features.get((s, a, d, level))
                if not x or not x.get("fresh") or not 0 <= now - x.get("ts", 0) < 180:
                    continue
                sig = variant(original, a, frame, bid, ask, bot.CONFIG)
                quote = economics(bot, sig, frame, bid, ask, x, now)
                score = rating(self.history(a, d), quote)
                pred = learning.predict(self.model, x) if self.model else None
                pick = dict(
                    strategy=a,
                    side=d,
                    level=level,
                    lane="practice",
                    symbol=s,
                    regime=x["regime"],
                    forecast=pred,
                    artifact=self.ml.get("artifact"),
                    **score,
                    **quote,
                )
                why = quality(a, sig, x, quote, frame)
                yield pick, why, sig, frame, bid, ask, imb

    def gate(self, p):
        a, d = p["strategy"], p["side"]
        if not self.multiplier(self.books[PORTFOLIO], a, d):
            return "направление на паузе"
        if p["n"] < 12:
            return "меньше 12 наблюдений"
        if p["lower"] <= 0:
            return "нет преимущества при расходах ×1,5"
        # Predictions learned from standard entries are advisory for modified variants.
        if (
            a not in PROBES
            and self.ml.get("passed")
            and self.now < self.ml["next"]
            and self.ml["metrics"].get(a, {}).get("n", 0) >= 20
            and p["forecast"]
            and not learning.allows(p["forecast"])
        ):
            return "отклонено CatBoost"
        return ""

    def enter(self, b, pick, sig, frame, bid, ask, imb):
        s, a = pick["symbol"], pick["strategy"]
        if self.bot.has_position_for_symbol(s, b) or any(
            po.symbol == s for po in b.pending_orders
        ):
            return "пара занята"
        if b.book_id == PORTFOLIO and (why := capacity(b, a)):
            return why
        b.picks[s] = pick
        self.mid = (bid + ask) / 2
        return (
            self.bot.submit(
                s,
                a,
                sig,
                self.now,
                frame,
                (ask - bid) / self.mid,
                imb,
                bid,
                ask,
                account=b,
            )
            or ""
        )

    def rank(self):
        ordered = sorted(
            self.offers(),
            key=lambda row: (
                row[0]["lower"] if row[0]["lower"] is not None else -100,
                -row[0]["cost_r"],
            ),
            reverse=True,
        )
        choices = []
        for pick, why, *args in ordered:
            a = pick["strategy"]
            if a in PROBES:
                probe = self.books[PROBES[a]]
                blocked = why or self.enter(probe, pick, *args)
                if blocked:
                    grid_study.count(
                        self.data["stats"][probe.book_id]["blocked"], blocked
                    )
            b = self.books[PORTFOLIO]
            reason = why or self.gate(pick) or self.enter(b, pick, *args)
            choice = dict(pick, reason=reason or "принято")
            choices.append(choice)
            key = (pick["symbol"], a, pick["side"])
            stamp = (reason, int(self.now // 300))
            if not reason or self.seen.get(key) != stamp:
                self.seen[key] = stamp
                self.event(b, "decision", **choice)
                if reason:
                    grid_study.count(self.data["stats"][PORTFOLIO]["blocked"], reason)
        self.data["choices"] = choices

    def tick(self, now):
        self.now = now
        if self.job and self.job.done():
            self.job.result()
            self.job = None
        if len(self.events) > 5000 or self.main.store.level >= 90:
            raise RuntimeError("pilot storage paused")
        if self.data["last"] and now - self.data["last"] > 10:
            self.data["gaps"] += 1
            for b in self.books.values():
                for po in list(b.pending_orders):
                    self.cancel(b, po, "разрыв данных")
        self.data["last"] = now
        if now - self.last_review >= 60:
            self.review()
        for b in self.books.values():
            self.manage(b)
        if now - self.last_rank >= 5:
            self.rank()
            self.last_rank = now
        for b in self.books.values():
            self.bot.guard_account(now, b)
            b.metrics["dd"] = max(b.metrics["dd"], b.guard.get("dd", 0))
        curve = self.data["curve"]
        if not curve or now - curve[-1][0] >= 3600:
            curve.append(
                [now, *[b.guard.get("equity", 500) for b in self.books.values()]]
            )
            del curve[: -24 * 90]
        if not self.job and now - self.saved >= 5:
            self.flush()

    def report(self):
        books = {}
        for name, b in self.books.items():
            row = b.result()
            stats = self.data["stats"][name]
            row.update(
                {
                    k: stats[k]
                    for k in (
                        "placed",
                        "filled",
                        "partial",
                        "cancelled",
                        "blocked",
                        "results",
                    )
                }
            )
            row.update(
                halted=b.guard.get("halted", False),
                daily=b.guard.get("daily", False),
                stale=b.guard.get("stale", False),
                risk=sum(r for _, r, _ in self.bot.exposures(account=b)),
                open=[
                    dict(
                        symbol=p["symbol"],
                        strategy=p["strategy"],
                        side=p["side"],
                        price=p["entry_price"],
                        qty=p["qty"],
                    )
                    for p in b.open_positions.values()
                ],
            )
            books[name] = row
        return dict(
            series=self.key,
            admissible=False,
            books=books,
            ml=self.ml,
            ml_error=self.ml_error,
            **{
                k: self.data[k]
                for k in (
                    "start",
                    "last",
                    "gaps",
                    "directions",
                    "changes",
                    "choices",
                    "recent",
                    "curve",
                )
            },
        )


class Observer(grid_study.Observer):
    factory = Study
    label = "v15.3"
