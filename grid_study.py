"""GRID-only forward comparison. Never register these accounts in League."""

import json
import logging
import sqlite3
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import adaptive
import research
from signals import Signal

log = logging.getLogger(__name__)
REVISION = "grid-2.1"
VARIANTS = ("base", "A", "B", "C")
HOLD = 120
THRESHOLD = 0.15
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(series TEXT PRIMARY KEY, ts REAL, state TEXT);
CREATE TABLE IF NOT EXISTS events(series TEXT, ts REAL, variant TEXT, kind TEXT, body TEXT);
CREATE INDEX IF NOT EXISTS event_time ON events(ts);
"""


def save(path, key, ts, state, events):
    with closing(sqlite3.connect(path)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO snapshots VALUES(?,?,?)",
            (key, ts, json.dumps(state, allow_nan=False)),
        )
        db.executemany(
            "INSERT INTO events VALUES(?,?,?,?,?)",
            (
                (key, t, v, k, json.dumps(body, allow_nan=False))
                for t, v, k, body in events
            ),
        )
        db.execute("DELETE FROM events WHERE ts < ?", (ts - 90 * 86400,))


def sample(history, stamp, imbalance):
    """Count distinct Lab refreshes, never repeated ticks from the same frame."""
    if history and stamp <= history[-1][0]:
        return
    if history and stamp - history[-1][0] > 10:
        history.clear()
    history.append([stamp, imbalance])
    del history[:-5]


def confirmed(history, side):
    sign = 1 if side == "Buy" else -1
    return len(history) == 5 and all(
        sign * sum(x for _, x in history[i : i + 3]) / 3 >= THRESHOLD for i in range(3)
    )


def ladder(cfg, frame, mid, side, variant):
    sign = 1 if side == "Buy" else -1
    levels = cfg["grid_levels"]
    step = cfg["grid_step_pct"]
    target = step * cfg["grid_tp_mult"]
    if variant in ("B", "C"):
        step = min(0.004, max(0.002, 2.5 * frame["sr"]["atr_pct"]))
        cost = (
            cfg["commission_maker"]
            + cfg["commission_taker"]
            + cfg["slippage_bps"] / 10000
        )
        # Leave room for stressed costs and one tick of rounding.
        target = max(step * cfg["grid_tp_mult"], 2 * cost + frame["info"]["tick"] / mid)
    stop = mid * (1 - sign * (levels + 2) * step)
    for level in range(1, (min(4, levels) if variant == "C" else 1) + 1):
        price = mid * (1 - sign * level * step)
        yield Signal(
            side,
            price,
            stop,
            price * (1 + sign * target),
            "GRID " + str(level),
            level=level,
            time_stop=min(172800, cfg["grid_time_stop_seconds"]),
        )


def counters():
    return dict(
        placed=0,
        filled=0,
        partial=0,
        cancelled=0,
        wait=0,
        r=0,
        reasons={},
        blocked={},
        marks=[],
        missed=0,
        move30=[0, 0],
        move60=[0, 0],
    )


def count(group, key):
    group[key] = group.get(key, 0) + 1


class Study:
    """Private execution callbacks for adaptive.Account and the paper engine."""

    revision = REVISION
    accounts = VARIANTS
    database = "grid_study.db"

    def __init__(self, source):
        self.source = source
        self.main, self.bot, self.lab = source.main, source.bot, source.lab
        self.now = source.now
        self.version = source.version
        self.key = self.revision + ":" + self.version
        self.path = source.root / "research" / self.database
        self.path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)
            row = db.execute(
                "SELECT state FROM snapshots WHERE series=?", (self.key,)
            ).fetchone()
        state = json.loads(row[0]) if row else {}
        self.data = state.get(
            "data",
            dict(
                start=self.now,
                last=0,
                gaps=0,
                history={},
                stats={k: counters() for k in self.accounts},
                recent=[],
            ),
        )
        self.books = {
            k: adaptive.Account(self, k, state.get("books", {}).get(k), research_only=True)
            for k in self.accounts
        }
        self.events = []
        self.saved = 0
        self.job = None
        self.pool = ThreadPoolExecutor(1, thread_name_prefix=self.revision)

    @property
    def fault(self):
        return self.source.fault

    def risk_event(self, b, now):
        # The shared guard already updates the private account. Never call League.risk_event.
        pass

    def multiplier(self, b, a, d):
        return self.source.multiplier(b, a, d)

    def event(self, b, kind, **body):
        self.events.append((self.now, b.book_id, kind, body))
        recent = self.data["recent"]
        recent.append(dict(ts=self.now, variant=b.book_id, kind=kind, **body))
        del recent[:-24]

    def link(self, b, po, pick, now):
        po.meta.update(grid_id=po.order_id, level=po.grid_level)
        self.data["stats"][b.book_id]["placed"] += 1
        self.event(
            b,
            "placed",
            symbol=po.symbol,
            side=po.side,
            level=po.grid_level,
            price=po.price,
            qty=po.qty,
            order=po.order_id,
            daily_trade_limit=po.meta["daily_trade_limit"],
            sl=po.sl,
            tp=po.tp,
            risk=po.meta["risk"],
        )

    def order(self, b, po, kind, now=None):
        stats = self.data["stats"][b.book_id]
        age = self.now - po.created_at
        stats["wait"] += age
        reason = po.meta.get("cancel_reason", "защита счёта")
        if kind == "cancel":
            stats["cancelled"] += 1
            count(stats["reasons"], reason)
        else:
            stats["filled"] += 1
            stats["partial"] += int("requested_qty" in po.meta)
            stats["marks"].append(
                dict(
                    ts=self.now,
                    symbol=po.symbol,
                    price=po.price,
                    side=po.side,
                    order=po.order_id,
                    next=30,
                )
            )
        self.event(
            b,
            kind,
            symbol=po.symbol,
            side=po.side,
            level=po.grid_level,
            price=po.price,
            qty=po.qty,
            order=po.order_id,
            age=age,
            reason=reason if kind == "cancel" else "",
        )

    def settle(self, b, p, net, px, fee, label, now):
        meta = p["meta"]
        mid = self.mid
        cost = (
            p["entry_commission"]
            + fee
            + max(0, meta.get("funding", 0))
            + abs(px - mid) * p["qty"]
        )
        b.metrics["cost"] += cost
        b.metrics["profit" if net > 0 else "loss"] += abs(net)
        self.data["stats"][b.book_id]["r"] += meta["net_r"]
        self.event(
            b,
            "closed",
            symbol=p["symbol"],
            side=p["side"],
            level=meta["level"],
            order=meta["grid_id"],
            price=px,
            reason=label,
            net=net,
            r=meta["net_r"],
            cost=cost,
        )

    def markouts(self, b):
        stats = self.data["stats"][b.book_id]
        for m in list(stats["marks"]):
            elapsed = self.now - m["ts"]
            s = m["symbol"]
            while m["next"] <= elapsed:
                delay = m["next"]
                if elapsed <= delay + 2 and self.bot.fresh_book(s, self.now):
                    book = self.main.orderbooks[s]
                    buy = m["side"] == "Buy"
                    px = max(book["bids"]) if buy else min(book["asks"])
                    move = (px / m["price"] - 1) * (1 if buy else -1)
                    pair = stats["move" + str(delay)]
                    pair[0] += move
                    pair[1] += 1
                    self.event(
                        b, "mark", symbol=s, order=m["order"], delay=delay, move=move
                    )
                else:
                    stats["missed"] += 1
                m["next"] += 30
                if delay == 60:
                    stats["marks"].remove(m)
                    break

    def cancel(self, b, po, reason):
        po.meta["cancel_reason"] = reason
        self.bot.cancel(po, account=b)

    def retire(self, symbols, now):
        """Do not extend the experiment's market subscriptions for a private position."""
        self.now = now
        for b in self.books.values():
            for po in list(b.pending_orders):
                if po.symbol in symbols:
                    self.cancel(b, po, "смена состава пар")
            for key, p in list(b.open_positions.items()):
                s = p["symbol"]
                if s not in symbols:
                    continue
                if not self.bot.fresh_book(s, now):
                    raise RuntimeError("no executable quote on symbol removal")
                book = self.main.orderbooks[s]
                bid, ask = max(book["bids"]), min(book["asks"])
                self.mid = (bid + ask) / 2
                px = bid if p["side"] == "Buy" else ask
                self.bot.finalize_close(
                    key, p, px, "смена состава пар", now=now, account=b
                )

    def process(self, b, s, rank, side, imb, history, new):
        bot, now = self.bot, self.now
        cfg = bot.CONFIG
        pos = [p for p in b.pending_orders if p.symbol == s]
        if not bot.fresh_book(s, now):
            for po in pos:
                self.cancel(b, po, "нет свежего стакана")
            return
        book = self.main.orderbooks[s]
        bid, ask = max(book["bids"]), min(book["asks"])
        self.mid = (bid + ask) / 2
        spread = (ask - bid) / self.mid
        frame = self.main.frames.get(s)
        closed = bot.manage_exits(s, now, frame, bid, ask, account=b)
        b.picks[s] = dict(strategy="GRID", side=side, lane="practice")
        reason = bot.block_reason(s, now, spread, frame, "GRID", account=b)
        if not reason:
            if frame["bo"]["active"] or frame["reg"].get("adx", 0) > 25:
                reason = "пробой или сильный тренд"
            elif not side or now - rank["ts"] > 10:
                reason = "нет допуска GRID"
            elif bot.total_notional(account=b) > cfg["max_total_notional"]:
                reason = "лимит номинала"
        remaining = None
        for po in pos:
            age = now - po.created_at
            why = reason or bot.block_reason(
                s, now, spread, frame, "GRID", po.commission, account=b
            )
            if not why:
                if (
                    frame["trend"] == ("BEARISH" if po.side == "Buy" else "BULLISH")
                    or bot.get_param(s, "allowed_side") not in ("BOTH", po.side)
                    or not self.multiplier(b, "GRID", po.side)
                ):
                    why = "тренд или запрет стороны"
                elif age >= 3600:
                    why = "истёк срок"
                elif po.side != side:
                    if b.book_id == "base":
                        why = "смена стороны"
                    elif confirmed(history, side):
                        why = "подтверждённый разворот"
                    elif age >= HOLD:
                        why = "смена стороны после удержания"
            if why:
                self.cancel(b, po, why)
                continue
            if ask <= po.price if po.side == "Buy" else bid >= po.price:
                if remaining is None:
                    remaining = {k: dict(book[k]) for k in ("bids", "asks")}
                if not bot.limit_fill(po, remaining, frame["info"], account=b):
                    self.cancel(b, po, "недостаточно объёма")
                    continue
                b.pending_orders.remove(po)
                bot.fill(po, now, frame, account=b)
                bot.manage_exits(s, now, frame, bid, ask, account=b)
                bot.guard_account(now, b)
                if (
                    b.guard.get("daily")
                    or b.guard.get("halted")
                    or b.guard.get("stale")
                ):
                    return
        if (
            reason
            or not new
            or closed
            or any(p.symbol == s for p in b.pending_orders)
            or any(p["symbol"] == s for p in b.open_positions.values())
        ):
            return
        # Anchor the full batch once. Never refill a level while its siblings exist.
        for sig in ladder(cfg, frame, self.mid, side, b.book_id):
            b.picks[s]["level"] = sig.level
            why = bot.submit(
                s, "GRID", sig, now, frame, spread, imb, bid, ask, account=b
            )
            if why:
                count(self.data["stats"][b.book_id]["blocked"], why)
                break

    def tick(self, now):
        self.now = now
        if self.job and self.job.done():
            self.job.result()
            self.job = None
        if len(self.events) > 5000 or self.main.store.level >= 90:
            raise RuntimeError("grid storage paused")
        last = self.data["last"]
        gap = bool(last and now - last > 10)
        self.data["last"] = now
        if gap:
            self.data["gaps"] += 1
            self.data["history"].clear()
        live = set()
        for b in self.books.values():
            if gap:
                for po in list(b.pending_orders):
                    self.cancel(b, po, "разрыв данных")
            self.bot.roll_day(now, b)
            self.bot.guard_account(now, b)
            self.markouts(b)
            live.update(p.symbol for p in b.pending_orders)
            live.update(p["symbol"] for p in b.open_positions.values())
        symbols = self.bot.CONFIG["symbols"]
        for s in list(symbols) + sorted(live - set(symbols)):
            rank = self.lab.ranks.get(s, {})
            row = next(
                (
                    x
                    for x in rank.get("candidates", [])
                    if x["strategy"] == "GRID" and x["level"] == 1 and x["practice"]
                ),
                None,
            )
            side = (
                row["side"] if row and s in symbols and now - rank["ts"] <= 10 else None
            )
            history = self.data["history"].setdefault(s, [])
            if (
                not side
                or not self.bot.fresh_book(s, now)
                or rank.get("regime") in research.UNSAFE
            ):
                history.clear()
                side = None
            if not side and s not in live:
                continue
            new = bool(side and (not history or rank["ts"] > history[-1][0]))
            imb = rank.get("features", {}).get("imbalance", 0)
            if new:
                sample(history, rank["ts"], imb)
            if new or s in live:
                for b in self.books.values():
                    self.process(b, s, rank, side, imb, history, new)
        for b in self.books.values():
            self.bot.guard_account(now, b)
            b.metrics["dd"] = max(b.metrics["dd"], b.guard.get("dd", 0))
        if not self.job and now - self.saved >= 5:
            self.flush()

    def flush(self):
        snapshot = deepcopy(
            dict(data=self.data, books={k: b.dump() for k, b in self.books.items()})
        )
        self.job = self.pool.submit(
            save, self.path, self.key, self.now, snapshot, self.events
        )
        self.events = []
        self.saved = self.now

    def close(self):
        try:
            if self.job:
                self.job.result()
            self.flush()
            self.job.result()
        finally:
            self.pool.shutdown()

    def report(self):
        variants = {}
        for k, b in self.books.items():
            v = self.data["stats"][k]
            row = b.result()
            done = v["filled"] + v["cancelled"]
            row.update({name: value for name, value in v.items() if name != "marks"})
            row.update(
                fill_rate=v["filled"] / done if done else None,
                avg_wait=v["wait"] / done if done else None,
                avg_r=v["r"] / row["trades"] if row["trades"] else None,
                halted=bool(b.guard.get("daily") or b.guard.get("halted")),
                stale=b.guard.get("stale", False),
            )
            variants[k] = row
        return dict(
            series=self.key,
            start=self.data["start"],
            last=self.data["last"],
            gaps=self.data["gaps"],
            variants=variants,
            recent=self.data["recent"],
            hold=HOLD,
            threshold=THRESHOLD,
            admissible=False,
        )


class Observer:
    """Contain errors in the research module, including startup and shutdown."""

    factory = Study
    label = "GRID"

    def __init__(self, source):
        self.error = None
        self.study = None
        try:
            self.study = self.factory(source)
        except Exception:
            self.fail()

    def fail(self):
        self.error = f"Исследование {self.label} приостановлено. Проверьте журнал сервера."
        log.exception("%s study failed", self.label)

    def tick(self, now):
        if not self.error:
            try:
                if self.study.version != self.study.source.version:
                    self.study.close()
                    self.study = self.factory(self.study.source)
                self.study.tick(now)
            except Exception:
                self.fail()

    def retire(self, symbols, now):
        if not self.error:
            try:
                self.study.retire(symbols, now)
            except Exception:
                self.fail()

    def close(self):
        if self.study:
            try:
                if self.error:
                    self.study.pool.shutdown()
                else:
                    self.study.close()
            except Exception:
                self.fail()

    def report(self):
        return dict(error=self.error) if self.error else self.study.report()
