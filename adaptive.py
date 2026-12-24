"""Online experiments. Only the server's paper executor can place or fill orders."""

import gzip
import json
import math
import sqlite3
import statistics
import logging
from collections import defaultdict, deque
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from datetime import datetime, timezone, date
from types import SimpleNamespace
from uuid import uuid4

import learning
import research
from storage import DAY, atomic

VERSION = "15.0.0-1"
log = logging.getLogger(__name__)
SCHEMA = """
CREATE TABLE IF NOT EXISTS adaptive_state(id INTEGER PRIMARY KEY,body TEXT);
CREATE TABLE IF NOT EXISTS journal(id INTEGER PRIMARY KEY,ts REAL,version TEXT,book TEXT,kind TEXT,symbol TEXT,strategy TEXT,side TEXT,decision TEXT,reason TEXT,body TEXT);
CREATE INDEX IF NOT EXISTS journal_ts ON journal(ts);
CREATE INDEX IF NOT EXISTS journal_kind ON journal(kind,ts);
CREATE INDEX IF NOT EXISTS journal_version ON journal(version,kind,id);
CREATE INDEX IF NOT EXISTS journal_decision ON journal(decision);
CREATE TABLE IF NOT EXISTS runs(version TEXT PRIMARY KEY,start REAL,body TEXT);
CREATE TABLE IF NOT EXISTS fills(signature TEXT,entry REAL,exit REAL,filled INTEGER,features TEXT);
CREATE INDEX IF NOT EXISTS fills_sig ON fills(signature,entry);
"""
BOOKS = ("control", "candidate", "research")


def regime(prev, minute, raw):
    current = prev.get("regime", "uncertain")
    last = prev.get("minute", -2)
    if raw in research.UNSAFE:
        return dict(minute=minute, raw=raw, count=0, regime=raw)
    if minute <= last:
        return prev
    n = (
        min(3, prev.get("count", 0) + 1)
        if minute == last + 1 and prev["raw"] == raw
        else 1
    )
    return dict(minute=minute, raw=raw, count=n, regime=raw if n == 3 else current)


def corr(a, b):
    common = sorted(a.keys() & b.keys())[-168:]
    if len(common) < 24:
        return None
    try:
        return statistics.correlation([a[k] for k in common], [b[k] for k in common])
    except statistics.StatisticsError:
        return None


def impact(levels, qty, buy):
    prices = sorted(levels, reverse=not buy)
    cost = filled = 0
    for px in prices:
        take = min(qty - filled, levels[px])
        cost += px * take
        filled += take
        if filled >= qty:
            break
    return abs(cost / (filled * prices[0]) - 1) if filled > 0 else 0, filled


def estimate(rows, now, symbol, reg):
    # Rows are disjoint, sorted by close. Shrink sparse regimes to the direction.
    if not rows:
        return dict(n=0, expected=0, lower=None, effective=0)
    local = sum(r[2] == reg for r in rows)
    weighted = [
        (
            math.exp(-max(0, now - end) / (60 * DAY))
            * (1 if mode == reg else 0.25)
            * (1 if s == symbol else 0.8),
            r,
        )
        for end, s, mode, r in rows
    ]
    sw = sum(w for w, _ in weighted)
    n = sw * sw / max(1e-12, sum(w * w for w, _ in weighted))
    avg = sum(w * r for w, r in weighted) / (sw + 10)
    std = math.sqrt(sum(w * (r - avg) ** 2 for w, r in weighted) / max(sw, 1e-12))
    lower = avg - 1.96 * max(1, std) / math.sqrt(max(1, min(n, sw + local * 0.5)))
    return dict(
        n=len(rows), local=local, expected=avg, lower=lower, effective=round(n, 1)
    )


def direction(rows, previous, now):
    vals = [r[-1] for r in rows]
    if previous.get("paused"):
        fresh = [r[-1] for r in rows if r[0] > previous["since"]]
        if len(fresh) < 50 or statistics.mean(fresh[-50:]) <= 1.96 * max(
            1, statistics.pstdev(fresh[-50:])
        ) / math.sqrt(50):
            return previous
        return dict(scale=1, since=now, paused=False)
    if (
        len(vals) >= 50
        and statistics.mean(vals[-50:])
        + 1.96 * max(1, statistics.pstdev(vals[-50:])) / math.sqrt(50)
        < 0
    ):
        return dict(scale=0, since=now, paused=True)
    return dict(
        scale=0.5 if len(vals) >= 20 and sum(vals[-20:]) < 0 else 1, paused=False
    )


def paired_lower(values, variants):
    if len(values) < 30:
        return None
    import numpy as np

    # Circular moving blocks preserve short-range serial dependence.
    rng = np.random.default_rng(1500)
    n = len(values)
    size = max(3, round(n ** (1 / 3)))
    x = np.array(values)
    means = []
    for _ in range(32):
        idx = rng.integers(n, size=(256, math.ceil(n / size), 1))
        blocks = (idx + np.arange(size)) % n
        means.extend(x[blocks.reshape(256, -1)[:, :n]].mean(axis=1))
    return float(np.quantile(means, 0.025 / max(1, variants), method="lower"))


def admission(report, variants=1):
    a = report["candidate"]
    b = report["control"]
    diffs = [row["candidate"] - row["control"] for row in report["days"]]
    lower = paired_lower(diffs, variants)
    checks = dict(
        days=len(diffs) >= 30,
        trades=a["independent"] >= 100,
        active=a["active"] >= 20,
        net=a["net"] > 0,
        edge=a["net"] > b["net"],
        factor=a["profit"] > 0 and a["profit"] >= 1.2 * a["loss"],
        drawdown=a["dd"] < 0.05 and a["dd"] <= b["dd"],
        stress=a["net"] > 0.5 * a["cost"],
        ready=report["ready"] >= 0.95,
        confidence=lower is not None and lower > 0,
    )
    return dict(
        checks=checks, passed=all(checks.values()), lower=lower, variants=variants
    )


class Account:
    """Independent balance and order reserves, shared read-only market input."""

    fields = (
        "stats",
        "open_positions",
        "guard",
        "pending_id",
        "daily_commission",
        "daily_trades",
        "breakeven_trades",
        "cooldown_until",
        "picks",
        "metrics",
        "seen",
        "invalid",
    )

    def __init__(self, league, name, raw=None, *, research_only=False):
        self.league = league
        self.book_id = name
        self.research_only = name == "research" or research_only
        self.shadow = name.startswith("shadow:")
        self.adaptive_policy = name != "control"
        self.lab = self
        self.engine = league.bot.PaperTradingEngine(500)
        self.guard = {}
        self.pending_orders = []
        self.pending_id = 1
        self.open_positions = {}
        self.picks = {}
        self.cooldown_until = {}
        self.seen = league.now
        self.invalid = ""
        self.current_trading_day = datetime.fromtimestamp(
            league.now, timezone.utc
        ).date()
        self.daily_commission = self.daily_trades = self.breakeven_trades = 0
        self.stats = dict(
            initial_balance=500,
            virtual_balance=500,
            total_trades=0,
            total_pnl=0,
            daily_pnl=0,
            winning_trades=0,
            losing_trades=0,
        )
        self.metrics = dict(
            independent=0, fence=0, active=0, last=-1, profit=0, loss=0, cost=0, dd=0
        )
        if raw:
            for k in self.fields:
                setattr(self, k, raw[k])
            self.engine.balance = raw["balance"]
            self.current_trading_day = date.fromisoformat(raw["day"])
            self.pending_orders = [SimpleNamespace(**p) for p in raw["pending"]]

    def __getattr__(self, key):
        return getattr(self.league.main, key)

    def dump(self):
        return dict(
            {k: getattr(self, k) for k in self.fields},
            balance=self.engine.balance,
            day=str(self.current_trading_day),
            pending=[vars(p) for p in self.pending_orders],
        )

    def winner(self, s, now):
        return self.picks.get(s, {})

    def sync_balance(self):
        self.stats["virtual_balance"] = self.engine.balance

    def save_stats(self):
        pass

    def result(self):
        m = self.metrics
        return dict(
            **m,
            net=self.stats["total_pnl"],
            equity=self.guard.get("equity", 500),
            halted=self.guard.get("halted", False),
            trades=self.stats["total_trades"],
            daily_trades=self.daily_trades,
            daily_trade_limit=self.league.bot.daily_trade_limit(self),
            positions=len(self.open_positions),
            pending=len(self.pending_orders),
            pf=m["profit"] / m["loss"] if m["loss"] else None,
            stress=self.stats["total_pnl"] - 0.5 * m["cost"],
        )


def archive_journal(root, db, now):
    # Archive verbose events before the account DB reaches its cap. Closed
    # trades, policy changes, daily comparisons and exclusions remain queryable.
    for _ in range(12):
        block = db.execute(
            """SELECT * FROM journal WHERE ts<? AND kind IN
            ('decision','observation','executable','cancel','fill') ORDER BY ts,id LIMIT 1000""",
            (now - 7 * DAY,),
        ).fetchall()
        if not block:
            break
        path = root / "decisions" / f"{block[0][0]}-{block[-1][0]}.jsonl.gz"
        atomic(
            path,
            gzip.compress(
                b"".join(
                    (json.dumps(row, ensure_ascii=False) + "\n").encode()
                    for row in block
                ),
                compresslevel=3,
            ),
        )
        with db:
            db.executemany("DELETE FROM journal WHERE id=?", [(r[0],) for r in block])
        if len(block) < 1000:
            break


def write(root, body, events, trials, fills, signal, archive, cleanup):
    with closing(sqlite3.connect(root / "market_data.db", timeout=10)) as db, db:
        db.execute("INSERT OR REPLACE INTO adaptive_state VALUES(1,?)", (body,))
        db.executemany("INSERT INTO journal VALUES(NULL,?,?,?,?,?,?,?,?,?,?)", events)
        db.executemany(
            "INSERT INTO trials VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)", trials
        )
        db.executemany("INSERT INTO fills VALUES(?,?,?,?,?)", fills)
        db.executemany("INSERT OR REPLACE INTO runs VALUES(?,?,?)", archive)
        if cleanup:
            db.execute(
                "DELETE FROM journal WHERE id IN (SELECT id FROM journal WHERE ts<? AND kind NOT IN ('policy','model','comparison','risk','closed','regime') LIMIT 5000)",
                (cleanup - 90 * DAY,),
            )
            db.execute("DELETE FROM fills WHERE entry<?", (cleanup - 365 * DAY,))
    atomic(root / "research" / "live.json", signal.encode())
    if cleanup:
        with closing(sqlite3.connect(root / "market_data.db", timeout=10)) as db:
            archive_journal(root, db, cleanup)


class League:
    def __init__(self, bot, main, now):
        self.bot, self.main, self.now = bot, main, now
        self.lab = main.lab
        self.lab.league = self
        self.root = main.market.root
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="paper-ledger")
        self.job = None
        self.fault = ""
        self.events = []
        self.trials = []
        self.fills = []
        self.archive = []
        self.last_save = self.last_clean = 0
        self.seen = {}
        self.prepared = {}
        self.cache = {}
        self.queue = []
        self.features = {}
        self.observation_ids = {}
        self.model = None
        db = main.db_conn
        db.executescript(SCHEMA)
        row = db.execute("SELECT body FROM adaptive_state WHERE id=1").fetchone()
        old = json.loads(row[0]) if row else {}
        self.restore(old)
        for key in list(self.lab.open):
            self.event(
                "shadow", "excluded", reason="legacy_unverified", body={"key": key}
            )
        if self.lab.open:
            with db:
                db.execute("DELETE FROM shadow")
        self.lab.open = {}
        self.sync_shadows()

    def restore(self, old, model=None):
        sig = self.lab.signature
        tag = f"{VERSION}:{sig}:{int(self.bot.CONFIG['paper_exploration'])}"
        same = old.get("tag") == tag and model is None
        variants = old.get("variants", 0)
        if old and not same:
            self.archive.append((old["version"], old["start"], json.dumps(old)))
            old = {}
        self.tag = tag
        self.signature = sig
        self.start = old.get("start", self.now)
        self.model_name = old.get("model", model)
        self.version = old.get(
            "version", f"{tag}:{self.model_name or 'rules'}:{int(self.start)}"
        )
        self.variants = variants + int(not same)
        self.promoted = old.get("promoted", False)
        self.rejected = old.get("rejected", False)
        if not same:
            for po in list(self.main.pending_orders):
                self.bot.cancel(po)
        self.main.adaptive_policy = self.promoted
        self.progress_at = 0
        self.regimes = old.get("regimes", {})
        self.status = old.get("status", {})
        self.days = old.get("days", [])
        self.origin = old.get(
            "origin",
            dict(
                dict.fromkeys(BOOKS, 500),
                main=self.main.guard.get(
                    "equity",
                    self.main.stats["initial_balance"] + self.main.stats["total_pnl"],
                ),
            ),
        )
        self.previous = old.get("previous", self.origin)
        self.ready = old.get("ready", 0)
        self.check = old.get("check", {})
        self.last_hour = old.get("hour", -1)
        self.checked = old.get("checked", 0)
        self.last_min = old.get("minute", -1)
        self.books = {n: Account(self, n, old.get("books", {}).get(n)) for n in BOOKS}
        self.shadows = {}
        for name, value in old.get("shadows", {}).items():
            if 0 <= self.now - old["ts"] <= 10 and self.now - value["seen"] <= 10:
                self.shadows[name] = Account(self, name, value)
            else:
                self.event(
                    name, "excluded", reason="restart_gap", body={"seen": value["seen"]}
                )
        self.rows = defaultdict(lambda: deque(maxlen=2000))
        self.lab.samples.clear()
        self.lab.last.clear()
        self.lab.ranks.clear()
        self.cache.clear()
        self.seen.clear()
        for row in self.main.db_conn.execute(
            "SELECT strategy,side,regime,symbol,entry,exit,net_r FROM (SELECT * FROM trials WHERE valid=1 AND signature=? ORDER BY exit DESC LIMIT 50000) ORDER BY exit",
            (sig,),
        ):
            self.sample(*row)
        self.model = learning.bundle(self.root, self.model_name)
        if not same:
            self.event(
                "system",
                "policy",
                reason="start",
                body={"model": self.model_name, "tag": tag},
            )

    def sample(self, a, d, reg, s, t, end, value):
        self.lab.samples[a, d, reg].append((s, int(t // 3600) % 24, value))
        rows = self.rows[a, d]
        if not rows or t >= rows[-1][0]:
            rows.append((end, s, reg, value))

    def event(self, book, kind, s="", a="", side="", uid="", reason="", body=None):
        if len(self.events) > 10000:
            self.fault = "очередь журнала переполнена"
            return
        self.events.append(
            (
                self.now,
                self.version,
                book,
                kind,
                s,
                a,
                side,
                uid,
                reason,
                json.dumps(body or {}, ensure_ascii=False, separators=(",", ":")),
            )
        )

    def held(self):
        return {
            p["symbol"]
            for b in [*self.books.values(), *self.shadows.values()]
            for p in b.open_positions.values()
        }

    def analyze(self, s, f, x, raw, now, walls, bid, ask):
        ob = self.main.orderbooks[s]
        prev = self.cache.get(s, {})
        prices = [w["price"] for w in walls]
        returns = self.main.market.returns
        hist = returns.get(s, {})
        ref = lambda key: corr(hist, returns.get(key, {})) or 0
        mid = (bid + ask) / 2
        x.update(
            depth_bid=sum(k * v for k, v in ob["bids"].items()),
            depth_ask=sum(k * v for k, v in ob["asks"].items()),
            wall_delta=len(walls) - len(prev.get("prices", [])),
            wall_move=(prices[0] - prev["prices"][0]) / mid
            if prices and prev.get("prices")
            else 0,
            appeared=len(set(prices) - set(prev.get("prices", []))),
            vanished=len(set(prev.get("prices", [])) - set(prices)),
            flow_delta=x["flow"] - prev.get("flow", x["flow"]),
            corr_btc=ref("BTCUSDT"),
            corr_eth=ref("ETHUSDT"),
            corr_open=max(
                [abs(ref(p["symbol"])) for p in self.main.open_positions.values()]
                or [0]
            ),
            oi_price=x.get("oi", 0) * (mid / f["sr"]["closes"][-5] - 1),
        )
        self.cache[s] = dict(flow=x["flow"], prices=prices)
        for k, v in f.get("trends", f["mtf"]).items():
            x["trend" + k] = {"BULLISH": 1, "BEARISH": -1}.get(v, 0)
        if raw not in research.UNSAFE:
            if f["bo"]["active"]:
                raw = "breakout"
            elif walls and raw == "range":
                raw = "level"
        prev = self.regimes.get(s, {})
        state = regime(prev, f.get("minute", int(now // 60) - 1), raw)
        self.regimes[s] = state
        x["confidence"] = state["count"] / 3
        if prev.get("regime") != state["regime"]:
            self.event("market", "regime", s, reason=state["regime"], body=state)
        return state["regime"]

    def multiplier(self, b, a, d):
        if getattr(b, "shadow", False) or getattr(b, "book_id", "") == "research":
            return 1
        return self.status.get(a + ":" + d, {}).get("scale", 1)

    def observe(self, s, now, f, bid, ask, imb, sig, x, row, candidate, selected):
        a, d, reg = x["strategy"], sig.side, x["regime"]
        key = f"shadow:{s}:{a}:{sig.level}"
        uid = uuid4().hex
        ob = self.main.orderbooks[s]
        qty = min(
            0.5 / max(abs(sig.entry - sig.sl), 1e-12),
            self.bot.CONFIG["max_notional"] / sig.entry,
        )
        slip, depth = impact(ob["asks" if d == "Buy" else "bids"], qty, d == "Buy")
        x.update(
            size=qty,
            impact=slip,
            depth=depth,
            limit_order=int(not sig.market),
            distance=abs(sig.entry / (0.5 * (bid + ask)) - 1),
        )
        self.features[s, a, d, sig.level] = x
        score = estimate(self.rows[a, d], now, s, reg)
        row.update(
            uid=uid,
            level=sig.level,
            score=score,
            selected=selected,
            trial_candidate=candidate,
        )
        pred = None
        if self.model:
            pred = learning.predict(self.model, x)
            if (
                pred["fill"] is not None
                and not sig.market
                and score["lower"] is not None
            ):
                score["lower"] = min(score["lower"], score["lower"] * pred["fill"])
            if score["lower"] is not None:
                score["lower"] = min(score["lower"], pred["expected"])
        row["forecast"] = pred
        row["regime"] = reg
        reason = (
            "режим " + reg
            if reg in research.UNSAFE
            else "условия сигнала"
            if not selected
            else "теневой режим"
            if not self.multiplier(self.main, a, d)
            else "мало данных"
            if score["n"] < 100
            else "нижняя граница ≤ 0"
            if score["lower"] <= 0
            else "модель"
            if pred and not learning.allows(pred)
            else "допуск"
        )
        row["reason"] = reason
        stamp = (reason, d, reg, int(now // 300))
        if self.seen.get(key) == stamp:
            row["uid"] = self.observation_ids[key]
        else:
            self.observation_ids[key] = uid
            self.event(
                "signals",
                "observation",
                s,
                a,
                d,
                uid,
                reason,
                dict(features=x, rank=row, entry=sig.entry, sl=sig.sl, tp=sig.tp),
            )
            self.seen[key] = stamp
            if reg in research.UNSAFE:
                self.event("shadow", "excluded", s, a, d, uid, reason)
        if reg in research.UNSAFE or not x["fresh"] or key in self.shadows:
            return
        self.queue.append((key, row, x, sig, bid, ask, imb))

    def choose(self, s, now, role):
        source = self.lab.ranks.get(s, {})
        if (
            now - source.get("ts", 0) > 10
            or now - self.main.market.metrics.get(s, {}).get("ts", 0) > 180
        ):
            return {}
        if role == "control":
            pick = self.lab.baseline(s, now)
            if pick and self.multiplier(self.main, pick["strategy"], pick["side"]):
                return pick
            return {}
        rows = [r for r in source["candidates"] if r["eligible"] or r["practice"]]
        if role == "capital":
            # Main-only. Never relax the shared exploration flag, change the
            # paired books, or let a stale research decision open a new trade.
            rows = [
                r for r in rows if r["eligible"] and r["reason"] == "допуск"
                and self.lab.approved.get((r["strategy"],r["side"]), False)
                and 0 <= now-self.lab.checked < 7200
                and (r["score"].get("lower") or 0) > 0
                and self.multiplier(self.main,r["strategy"],r["side"])
            ]
        if role == "candidate":
            rows = [
                r
                for r in rows
                if r["reason"] == "допуск"
                and self.multiplier(self.main, r["strategy"], r["side"])
            ]
        if not rows:
            return {}
        if role == "capital" and not self.promoted:
            # Keep the existing baseline order until the paired review promotes
            # a challenger. Independently verified entries only in either case.
            r = rows[0]
        elif role == "research":
            r = min(rows, key=lambda r: r["score"]["n"])
        else:
            r = max(rows, key=lambda r: r["score"]["lower"])
        return dict(
            r,
            lane="validated" if r["eligible"] else "practice",
            lower=r["score"]["lower"],
            model=self.model_name if role == "candidate" or (role=="capital" and self.promoted) else None,
        )

    def link(self, b, po, pick, now):
        features = self.features.get(
            (po.symbol, po.strategy, po.side, po.grid_level), {}
        )
        po.meta.update(
            decision=pick.get("uid", uuid4().hex),
            signature=self.signature,
            run=self.version,
            features=dict(
                features,
                strategy=po.strategy,
                symbol=po.symbol,
                regime=po.meta["regime"],
                direction=1 if po.side == "Buy" else -1,
                horizon=po.time_stop or self.bot.CONFIG["time_stop_seconds"],
            ),
        )
        po.meta["observation"] = po.meta["decision"]
        po.meta["decision"] = uuid4().hex
        self.event(
            getattr(b, "book_id", "main"),
            "executable",
            po.symbol,
            po.strategy,
            po.side,
            po.meta["decision"],
            body={
                "observation": po.meta["observation"],
                "daily_trade_limit": self.bot.daily_trade_limit(b),
                "price": po.price,
                "qty": po.qty,
                "risk": po.meta["risk"],
                "estimate": pick,
                "features": po.meta["features"],
            },
        )

    def order(self, b, po, kind, now=None):
        meta = getattr(po, "meta", {})
        self.event(
            getattr(b, "book_id", "main"),
            kind,
            po.symbol,
            po.strategy,
            po.side,
            meta.get("decision", ""),
            reason=meta.get("cancel_reason", "") if kind == "cancel" else "",
            body=dict(qty=po.qty, requested=meta.get("requested_qty", po.qty)),
        )
        if (
            getattr(b, "shadow", False)
            and not b.invalid
            and meta.get("features", {}).get("limit_order")
        ):
            self.fills.append(
                (
                    self.signature,
                    meta["decision_time"],
                    now or self.now,
                    int(kind == "fill"),
                    json.dumps(meta["features"]),
                )
            )

    def settle(self, b, p, net, px, commission, reason, now):
        a, d, s, m = p["strategy"], p["side"], p["symbol"], p["meta"]
        ob = self.main.orderbooks.get(s, {})
        mid = (
            (max(ob["bids"]) + min(ob["asks"])) / 2
            if ob.get("asks") and ob.get("bids")
            else px
        )
        costs = (
            commission
            + p["entry_commission"]
            + max(0, m.get("funding", 0))
            + p["qty"] * (m.get("entry_friction", 0) + abs(mid - px))
        )
        t = m.get("decision_time", p["timestamp"])
        self.event(
            getattr(b, "book_id", "main"),
            "closed",
            s,
            a,
            d,
            m.get("decision", ""),
            reason,
            dict(
                net=net,
                cost=costs,
                r=m.get("net_r"),
                regime=m.get("regime"),
                entry=t,
                run=m.get("run"),
            ),
        )
        if not hasattr(b, "book_id"):
            return
        if b.shadow:
            valid = not b.invalid and m["signature"] == self.signature
            args = (a, d, m["regime"], s, t, now, m["net_r"])
            if valid:
                self.sample(*args)
            else:
                self.event(
                    b.book_id,
                    "excluded",
                    s,
                    a,
                    d,
                    m["decision"],
                    b.invalid or "version",
                )
            self.trials.append(
                (
                    s,
                    a,
                    d,
                    m["regime"],
                    t,
                    now,
                    m["net_r"],
                    costs / m["risk"],
                    int(reason == "STOP_LOSS"),
                    p["mfe"],
                    p["mae"],
                    json.dumps(m["features"]),
                    int(valid),
                    int(m["estimate"]["trial_candidate"]),
                    m["signature"],
                )
            )
        else:
            r = b.metrics
            if t >= r["fence"]:
                r["independent"] += 1
                r["fence"] = now
            day = int((now - self.start) // DAY)
            if day != r["last"]:
                r["active"] += 1
                r["last"] = day
            r["profit"] += max(net, 0)
            r["loss"] += max(-net, 0)
            r["cost"] += costs

    def decision(self, b, s, result):
        role = getattr(b, "book_id", "main")
        pick = b.lab.winner(s, self.now)
        if not pick:
            return
        key = (role, s)
        mark = (
            pick["strategy"],
            pick["side"],
            result["entry_state"],
            result["status"],
            int(self.now // 60),
        )
        if self.seen.get(key) != mark:
            self.event(
                role,
                "decision",
                s,
                *mark[:2],
                pick["uid"],
                result["status"],
                dict(state=mark[2], forecast=pick.get("forecast"), score=pick["score"]),
            )
            self.seen[key] = mark

    def sync_shadows(self):
        self.lab.open = {
            k: dict(
                symbol=k.split(":")[1],
                strategy=k.split(":")[2],
                pending=bool(b.pending_orders),
                side=next(iter(b.picks.values()))["side"],
            )
            for k, b in self.shadows.items()
        }

    def shadow_step(self, now):
        bot = self.bot
        for key, b in list(self.shadows.items()):
            s = key.split(":")[1]
            if (
                now - b.seen > 10
                or now - self.main.market.metrics.get(s, {}).get("ts", 0) > 180
                or s not in self.main.orderbooks
            ):
                self.event(key, "excluded", s, reason="gap_or_missing_metrics")
                del self.shadows[key]
                continue
            if bot.fresh_book(s, now):
                b.seen = now
            else:
                b.invalid = "stale_book"
                if b.pending_orders:
                    self.event(key, "excluded", s, reason=b.invalid)
            if b.pending_orders:
                pick = b.picks[s]
                live = self.lab.ranks.get(s, {}).get("candidates", [])
                if not any(
                    (r["strategy"], r["side"], r["level"])
                    == (pick["strategy"], pick["side"], pick["level"])
                    for r in live
                ):
                    bot.cancel(b.pending_orders[0], account=b)
            bot.roll_day(now, b)
            bot.guard_account(now, b)
            bot.process_tick(s, now, b)
            if not (b.open_positions or b.pending_orders):
                del self.shadows[key]
        for key, row, x, sig, bid, ask, imb in self.queue:
            if key in self.shadows:
                continue
            s, a = x["symbol"], x["strategy"]
            b = Account(self, key)
            b.picks[s] = row
            bot.guard_account(now, b)
            reason = bot.submit(
                s,
                a,
                sig,
                now,
                self.main.frames[s],
                x["spread"],
                imb,
                bid,
                ask,
                account=b,
            )
            if reason:
                stamp = (reason, int(now // 60))
                if self.seen.get(("blocked", key)) != stamp:
                    self.event(key, "excluded", s, a, sig.side, row["uid"], reason)
                    self.seen["blocked", key] = stamp
                continue
            meta = (
                b.pending_orders[0].meta
                if b.pending_orders
                else next(iter(b.open_positions.values()))["meta"]
            )
            meta["features"] = x
            self.shadows[key] = b
        self.queue.clear()
        self.sync_shadows()

    def risk_event(self, b, now):
        role = getattr(b, "book_id", "main")
        stamp = (int(now // 3600), b.guard.get("halted"), b.guard.get("daily"))
        key = ("risk", role)
        if self.seen.get(key) != stamp:
            self.event(role, "risk", body=b.guard)
            self.seen[key] = stamp

    def report(self):
        return dict(
            start=self.start,
            origin=self.origin,
            version=self.version,
            model=self.model_name,
            promoted=self.promoted,
            rejected=self.rejected,
            days=self.days,
            ready=min(1, self.ready / max(1, self.last_min + 1)),
            check=self.check,
            main=dict(
                trades=self.main.stats["total_trades"],
                daily_trades=self.main.daily_trades,
                daily_trade_limit=self.bot.daily_trade_limit(self.main),
                equity=self.main.guard.get("equity"),
                net=self.main.stats["total_pnl"],
                dd=self.main.guard.get("dd"),
            ),
            **{name: b.result() for name, b in self.books.items()},
        )

    def review(self, now):
        minute = int((now - self.start) // 60)
        if minute != self.last_min:
            self.last_min = minute
            self.ready += int(self.healthy(now) and self.main.is_trading)
        hour = int(now // 3600)
        if self.last_hour != hour:
            self.last_hour = hour
            for (a, d), rows in self.rows.items():
                key = a + ":" + d
                old = self.status.get(key, {})
                new = direction(rows, old, now)
                if old.get("scale", 1) != new["scale"]:
                    self.event(
                        "system", "policy", "", a, d, reason="direction", body=new
                    )
                self.status[key] = new
        if int((now - self.start) // DAY) > len(self.days):
            equity = {n: b.guard.get("equity", 500) for n, b in self.books.items()}
            equity["main"] = self.main.guard.get("equity", self.previous["main"])
            while int((now - self.start) // DAY) > len(self.days) + 1:
                self.days.append(dict.fromkeys(equity, 0))
            self.days.append({k: v - self.previous[k] for k, v in equity.items()})
            self.previous = equity
            report = self.report()
            self.check = admission(report, self.variants)
            self.event(
                "system",
                "comparison",
                body=dict(self.check, day=len(self.days), values=equity),
            )
            if (
                self.check["passed"]
                and not self.promoted
                and not self.rejected
                and self.healthy(now)
            ):
                self.promoted = self.main.adaptive_policy = True
                self.event("system", "policy", reason="promote", body=self.check)
        if self.promoted:
            recent = self.days[-7:]
            if (
                self.books["candidate"].guard.get("halted")
                or self.main.guard.get("halted")
                or (
                    len(recent) == 7
                    and sum(d["candidate"] for d in recent)
                    < min(0, sum(d["control"] for d in recent))
                )
            ):
                self.rejected = True
                self.promoted = self.main.adaptive_policy = False
                self.event("system", "policy", reason="rollback", body=self.check)

    def healthy(self, now):
        return bool(
            self.bot.heartbeat(now)[1]
            and not self.fault
            and self.main.store.heavy
            and all(
                now - self.main.market.metrics.get(s, {}).get("ts", 0) < 180
                for s in self.bot.CONFIG["symbols"]
            )
        )

    def step(self, now, symbols):
        self.now = now
        bot = self.bot
        info = self.lab.model_info
        if info.get("checked", 0) > self.checked:
            self.event("system", "model", reason=info.get("status", ""), body=info)
            self.checked = info["checked"]
        model = (
            info.get("challenger")
            if info.get("signature") == self.lab.signature
            else None
        )
        if (
            self.tag
            != f"{VERSION}:{self.lab.signature}:{int(bot.CONFIG['paper_exploration'])}"
        ):
            self.restore(self.dump())
        elif (
            model
            and self.model_name != model
            and not self.promoted
            and (
                self.rejected
                or (
                    len(self.days) >= 30
                    and self.books["candidate"].metrics["independent"] >= 100
                )
                or not self.model_name
            )
        ):
            self.restore(self.dump(), model)
            with self.main.db_conn:
                self.main.db_conn.execute(
                    "INSERT OR IGNORE INTO models_pinned VALUES(?)", (model,)
                )
        self.prepared = {}
        for s in symbols:
            if bot.fresh_book(s, now):
                book = self.main.orderbooks[s]
                self.prepared[s] = bot.prepare_signal(
                    s,
                    now,
                    book,
                    max(book["bids"]),
                    min(book["asks"]),
                    self.main.frames.get(s),
                )
        self.shadow_step(now)
        for name, b in self.books.items():
            bot.roll_day(now, b)
            bot.guard_account(now, b)
            b.picks = {s: self.choose(s, now, name) for s in symbols}
            live = {p["symbol"] for p in b.open_positions.values()} | {
                p.symbol for p in b.pending_orders
            }
            for s in sorted(
                symbols, key=lambda s: b.picks[s].get("lower") or 0, reverse=True
            ):
                if s in live or b.picks[s]:
                    result = bot.process_tick(s, now, b)
                    self.decision(b, s, result)
            bot.guard_account(now, b)
            b.metrics["dd"] = max(b.metrics["dd"], b.guard.get("dd", 0))
        self.review(now)

    def dump(self):
        return dict(
            ts=self.now,
            checked=self.checked,
            tag=self.tag,
            version=self.version,
            variants=self.variants,
            model=self.model_name,
            start=self.start,
            promoted=self.promoted,
            rejected=self.rejected,
            regimes=self.regimes,
            status=self.status,
            origin=self.origin,
            previous=self.previous,
            days=self.days,
            ready=self.ready,
            check=self.check,
            hour=self.last_hour,
            minute=self.last_min,
            books={n: b.dump() for n, b in self.books.items()},
            shadows={n: b.dump() for n, b in self.shadows.items()},
        )

    def checkpoint(self, now, force=False):
        if not force and now - self.last_save < 3:
            return
        if self.job:
            if not force and not self.job.done():
                return
            try:
                self.job.result()
            except Exception:
                log.exception("adaptive ledger")
                self.fault = "ошибка сохранения"
                if force:
                    raise
                return
        if self.main.store.level >= 90 or "account" in self.main.store.capped:
            self.fault = "недостаточно места"
            return
        self.last_save = now
        clean = now if now - self.last_clean > 3600 else 0
        if clean:
            self.last_clean = now
        signal = json.dumps(
            dict(
                ts=now,
                healthy=self.healthy(now),
                rest=self.main.pacer.report(),
                symbols=self.bot.CONFIG["symbols"],
            )
        )
        self.job = self.pool.submit(
            write,
            self.root,
            json.dumps(self.dump()),
            self.events,
            self.trials,
            self.fills,
            signal,
            self.archive,
            clean,
        )
        self.events = []
        self.trials = []
        self.fills = []
        self.archive = []

    def close(self):
        self.checkpoint(self.now, True)
        self.pool.shutdown()
        if self.job:
            self.job.result()

    def api(self, path):
        db = self.main.db_conn
        if path == "intelligence":
            return {
                s: dict(
                    **self.lab.ranks.get(s, {}),
                    current=self.lab.winner(s, self.now),
                    choice=self.choose(s, self.now, "candidate"),
                    status=self.main.last_book.get(s, {}).get("status"),
                    confirmed=self.regimes.get(s, {}),
                )
                for s in self.bot.CONFIG["symbols"]
            }
        if path == "experiments":
            return dict(
                self.report(),
                archives=[
                    dict(version=v, start=t)
                    for v, t in db.execute(
                        "SELECT version,start FROM runs ORDER BY start DESC LIMIT 50"
                    )
                ],
            )
        if path == "performance":
            return [
                dict(
                    strategy=a, side=d, regime=r, n=n, net=net, expected=avg, wins=wins
                )
                for a, d, r, n, net, avg, wins in db.execute(
                    "SELECT strategy,side,regime,count(*),sum(net_r),avg(net_r),sum(net_r>0) FROM trials WHERE signature=? AND valid=1 GROUP BY strategy,side,regime ORDER BY sum(net_r) DESC",
                    (self.signature,),
                )
            ]
        if path == "executions":
            return [
                dict(book=b, strategy=a, side=d, regime=r, n=n, net=net, wins=wins)
                for b, a, d, r, n, net, wins in db.execute(
                    """SELECT book,strategy,side,json_extract(body,'$.regime'),count(*),
                    sum(json_extract(body,'$.net')),sum(json_extract(body,'$.net')>0)
                    FROM journal WHERE version=? AND kind='closed' AND book IN ('main','control','candidate','research')
                    AND json_extract(body,'$.run')=version GROUP BY 1,2,3,4 ORDER BY 6 DESC""",
                    (self.version,),
                )
            ]
        if path == "decisions":
            return [
                dict(
                    ts=t,
                    book=b,
                    kind=k,
                    symbol=s,
                    strategy=a,
                    side=d,
                    decision=u,
                    reason=r,
                    body=json.loads(body),
                )
                for t, b, k, s, a, d, u, r, body in db.execute(
                    "SELECT ts,book,kind,symbol,strategy,side,decision,reason,body FROM journal ORDER BY id DESC LIMIT 100"
                )
            ]
        info = self.lab.model_info
        if not self.progress_at or self.now - self.progress_at > 60:
            self.progress = learning.progress(db, self.signature, self.now)
            self.progress_at = self.now
        return dict(
            progress=self.progress,
            ml=info,
            next=info.get("checked", 0) + 7 * DAY,
            signature=self.signature,
            active=self.model_name if self.promoted else None,
            challenger=self.model_name,
            directions=self.status,
            error=self.fault,
            excluded=dict(
                db.execute(
                    "SELECT reason,count(*) FROM journal WHERE version=? AND kind='excluded' GROUP BY reason",
                    (self.version,),
                )
            ),
            history=[
                dict(ts=t, version=v, reason=r, body=json.loads(body))
                for t, v, r, body in db.execute(
                    "SELECT ts,version,reason,body FROM journal WHERE kind IN ('policy','model') ORDER BY id DESC LIMIT 50"
                )
            ],
        )
