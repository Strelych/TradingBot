"""v15.1 research only. No account, Lab or portfolio writes, no promotion path."""

import gzip
import json
import logging
import math
import sqlite3
import statistics
from concurrent.futures import ThreadPoolExecutor
from contextlib import closing
from copy import deepcopy

import risk
import research
import pullback_study

log = logging.getLogger(__name__)
# Version all hypotheses together. Never include these in validation.signature.
REVISION = "exits-1"
RULES = {
    "buffer": dict(buffer=0.0005),
    "steps": dict(half_at=1, lock_at=2),
    "early": dict(activation=0.65, distance=0.75),
    "wide": dict(activation=1.2, distance=1.25),
}
VIP0 = dict(maker=0.0002, taker=0.00055)
TARGET = 30
SCHEMA = """
CREATE TABLE IF NOT EXISTS snapshots(series TEXT PRIMARY KEY, ts REAL, state BLOB);
CREATE TABLE IF NOT EXISTS pairs(series TEXT, uid TEXT, opened REAL, closed REAL, body BLOB,
    PRIMARY KEY(series,uid));
CREATE INDEX IF NOT EXISTS pairs_time ON pairs(closed);
"""


def packed(obj):
    return gzip.compress(
        json.dumps(obj, allow_nan=False, separators=(",", ":")).encode(),
        compresslevel=2,
    )


def save(path, key, ts, snapshot, rows):
    with closing(sqlite3.connect(path, timeout=3)) as db, db:
        db.execute(
            "INSERT OR REPLACE INTO snapshots VALUES(?,?,?)",
            (key, ts, gzip.compress(snapshot, compresslevel=2)),
        )
        db.executemany(
            "INSERT OR IGNORE INTO pairs VALUES(?,?,?,?,?)",
            [(key, g["uid"], g["start"], g["end"], packed(g)) for g in rows],
        )
        if rows:
            db.execute("DELETE FROM pairs WHERE closed<?", (ts - 365 * 86400,))


def summarize(values):
    # Drawdown of cumulative closed R, not a portfolio equity simulation.
    net = peak = dd = stress = give = protected = negative = partials = 0
    for v in values:
        net += v["r"]
        peak = max(peak, net)
        dd = max(dd, peak - net)
        give += v["giveback"]
        stress += v["stress"]
        protected += v["protected"]
        negative += v["protected"] and v["r"] < 0
        partials += v.get("partial", False)
    n = len(values)
    return dict(
        n=n,
        net=net,
        avg=net / n if n else None,
        dd=dd,
        stress=stress,
        giveback=give / n if n else None,
        protected=protected,
        negative=negative,
        partials=partials,
        negative_rate=negative / protected if protected else None,
    )


def advise(samples):
    # Compare matched outcomes only. Confidence penalty corrects for the four
    # tested alternatives. Recommendations cannot change actual Lab ranks.
    if len(samples) < TARGET:
        return dict(rule="base", edge=0, n=len(samples))
    z = statistics.NormalDist().inv_cdf(1 - 0.025 / len(RULES))
    best = 0
    choice = "base"
    for rule in RULES:
        gaps = [v[rule]["r"] - v["base"]["r"] for v in samples]
        bound = statistics.mean(gaps) - z * max(
            0.1, statistics.stdev(gaps)
        ) / math.sqrt(len(gaps))
        if bound > best and sum(v[rule]["stress"] for v in samples) > 0:
            best, choice = bound, rule
    return dict(rule=choice, edge=best, n=len(samples))


def result(g, p, price, fee, net, mid, reason, ts):
    m = p["meta"]
    total = net + m.get("realized", 0)
    cost = (
        p["entry_commission"]
        + fee
        + max(0, m.get("funding", 0))
        + p["qty"] * (m.get("entry_friction", 0) + abs(price - mid))
        + m.get("spent", 0)
    )
    unit = g["risk"]
    return dict(
        ts=ts,
        r=total / unit,
        net=total,
        price=price,
        reason=reason,
        stress=(total - 0.5 * cost) / unit,
        protected=m.get("stop_rule", "STOP_LOSS") != "STOP_LOSS",
        giveback=max(0, p["mfe"] * g["notional"] - total) / unit,
        partial="realized" in m,
        leg=m.get("leg"),
        stop=m.get("stop_price"),
        changed=m.get("stop_changed_at"),
    )


def partial(bot, g, p, px, mid, ts):
    """Sell/buy half at the visible executable quote. Leave a legal remainder."""
    meta = p["meta"]
    info = g["info"]
    units = p["qty"]
    q = bot.round_qty(units / 2, info)
    if q <= 0 or q >= units:
        return
    buy = p["side"] == "Buy"
    levels = g["visible"]
    if q > levels:
        return
    price = bot.market_price(px, "Sell" if buy else "Buy")
    if min(q, units - q) < info["min_qty"] or min(q, units - q) * price < info.get(
        "min_value", 0
    ):
        return
    share = q / units
    fee = price * q * bot.CONFIG["commission_taker"]
    entry_fee = p["entry_commission"] * share
    funding = meta.get("funding", 0) * share
    meta["realized"] = (
        (price - p["entry_price"]) * q * (1 if buy else -1) - fee - entry_fee - funding
    )
    meta["spent"] = (
        fee
        + entry_fee
        + max(0, funding)
        + q * (meta.get("entry_friction", 0) + abs(price - mid))
    )
    meta["leg"] = dict(ts=ts, qty=q, price=price, fee=fee, funding=funding)
    meta["funding"] = meta.get("funding", 0) - funding
    p["entry_commission"] -= entry_fee
    p["qty"] = round(units - q, 10)


def advance(bot, g, p, rule, ts, px, mid, atr, metric, *, variant=None):
    cfg = RULES[rule] if variant is None else variant
    if ts > p["timestamp"]:
        risk.charge(p, metric, ts)
    m = p["meta"]
    buy = p["side"] == "Buy"
    sign = 1 if buy else -1
    reason = bot.manage_position(p, px, atr, ts, variant=cfg)
    price = bot.market_price(px, "Sell" if buy else "Buy")
    fee = price * p["qty"] * bot.CONFIG["commission_taker"]
    net = (
        sign * (price - p["entry_price"]) * p["qty"]
        - fee
        - p["entry_commission"]
        - m.get("funding", 0)
    )
    if reason:
        return result(g, p, price, fee, net, mid, reason, ts)
    if rule == "steps" and ts - p["timestamp"] >= bot.get_param(
        p["symbol"], "grace_seconds"
    ):
        r = sign * (px - p["entry_price"]) * g["qty"] / g["risk"]
        if r >= cfg["half_at"] and "realized" not in m:
            partial(bot, g, p, px, mid, ts)
        if r >= cfg["lock_at"]:
            target = p["entry_price"] + sign * g["risk"] / g["qty"]
            if sign * (target - p["sl"]) > 0:
                p["sl"] = target
                m.update(stop_rule="STEP_STOP", stop_changed_at=ts, stop_price=target)


def blank(now):
    return dict(
        start=now,
        active={},
        history={},
        fence={},
        stats={},
        reasons={},
        skipped={},
        complete=0,
        ranked={},
        comparisons=[],
        batches={},
        dedup={},
        choices={},
    )


class Study:
    def __init__(self, league):
        self.league = league
        self.bot = league.bot
        self.path = league.root / "research" / "exit_study.db"
        self.path.parent.mkdir(exist_ok=True)
        with closing(sqlite3.connect(self.path)) as db:
            db.executescript(SCHEMA)
            self.key = REVISION + ":" + league.version
            row = db.execute(
                "SELECT state FROM snapshots WHERE series=?", (self.key,)
            ).fetchone()
        self.data = json.loads(gzip.decompress(row[0])) if row else blank(league.now)
        self.data.setdefault("pullback", pullback_study.new(league.now))
        self.job = None
        self.pending = []
        self.last = 0
        self.pool = ThreadPoolExecutor(1, thread_name_prefix="exit-study")

    def skip(self, key):
        skipped = self.data["skipped"]
        skipped[key] = skipped.get(key, 0) + 1

    def opened(self, p, ts, info):
        m = p["meta"]
        if not m.get("decision") or m.get("run") != self.league.version:
            return
        if len(self.data["active"]) >= 256:
            self.skip("capacity")
            return
        uid = m["decision"]
        a, d = p["strategy"], p["side"]
        history = self.data["history"].get(a + ":" + d, [])
        advice = self.data["choices"].get(m["observation"], {}).get("advice") or advise(
            history
        )
        # Strip forecasts and features from the clones. Only execution state is needed.
        clone = dict(
            p, meta={k: v for k, v in m.items() if k not in ("features", "estimate")}
        )
        self.data["active"][uid] = dict(
            uid=uid,
            obs=m["observation"],
            symbol=p["symbol"],
            a=a,
            d=d,
            mode=m["regime"],
            start=ts,
            seen=ts,
            entry=p["entry_price"],
            qty=p["qty"],
            notional=p["notional"],
            risk=m["risk"],
            info=dict(info),
            market=m["estimate"]["market_order"],
            advice=advice,
            results={},
            copies={k: deepcopy(clone) for k in RULES},
        )
        if a == "PULLBACK" and m["decision_time"] >= self.data["pullback"]["start"]:
            self.data["active"][uid]["pullback"] = pullback_study.decide(
                p, self.bot.CONFIG, self.data["active"]
            )

    def closed(self, p, ts, net, *, commission, px, reason, valid):
        uid = p["meta"].get("decision")
        g = self.data["active"].get(uid)
        if not g:
            return
        if not valid:
            self.drop(uid, "invalid_shadow")
            return
        book = self.league.main.orderbooks[p["symbol"]]
        mid = (max(book["bids"]) + min(book["asks"])) / 2
        g["results"]["base"] = result(g, p, px, commission, net, mid, reason, ts)
        if "pullback" in g:
            pullback_study.settle(
                self.data["pullback"], g["pullback"], g["d"], g["results"]["base"]
            )
        # Reprice identical fills. Do not feed this scenario to the selector.
        vip = deepcopy(p)
        vip["entry_commission"] = (
            p["notional"] * VIP0["taker" if g["market"] else "maker"]
        )
        fee = px * p["qty"] * VIP0["taker"]
        adjusted = (
            net + p["entry_commission"] + commission - vip["entry_commission"] - fee
        )
        g["results"]["vip0"] = result(g, vip, px, fee, adjusted, mid, reason, ts)

    def drop(self, uid, why):
        group = self.data["active"].pop(uid, None)
        if group and "pullback" in group and "base" not in group["results"]:
            self.data["pullback"]["excluded"] += 1
        self.skip(why)

    def finish(self, g, ts):
        data = self.data
        del data["active"][g["uid"]]
        g["end"] = ts
        g["results"]["advisor"] = g["results"][g["advice"]["rule"]]
        key = g["a"] + ":" + g["d"]
        data["complete"] += 1
        g["independent"] = g["start"] >= data["fence"].get(key, 0)
        if g["independent"]:
            data["fence"][key] = ts
            history = data["history"].setdefault(key, [])
            # Keep compact sufficient measurements in the live checkpoint.
            history.append(
                {
                    rule: {
                        name: v.get(name)
                        for name in (
                            "r",
                            "ts",
                            "stress",
                            "giveback",
                            "partial",
                            "protected",
                        )
                    }
                    for rule, v in g["results"].items()
                }
            )
            del history[:-200]
        for k, batch in list(data["batches"].items()):
            for role in ("control", "alternative"):
                if (
                    batch[role] == g["obs"]
                    and role + "_r" not in batch
                    and g["start"] >= batch["ts"]
                ):
                    batch[role + "_r"] = g["results"][
                        "base" if role == "control" else "advisor"
                    ]["r"]
            if "control_r" in batch and "alternative_r" in batch:
                data["comparisons"].append(data["batches"].pop(k))
                del data["comparisons"][:-500]
        self.pending.append(g)

    def simulate(self, ts):
        bot = self.bot
        st = self.league.main
        live = {
            p["meta"].get("decision")
            for b in self.league.shadows.values()
            for p in b.open_positions.values()
        }
        for uid, g in list(self.data["active"].items()):
            s = g["symbol"]
            metric = st.market.metrics.get(s, {})
            if (
                ts - g["seen"] > 10
                or not bot.fresh_book(s, ts)
                or ts - metric.get("ts", 0) > 180
            ):
                self.drop(uid, "data_gap")
                continue
            if g["start"] == ts and g["market"]:
                continue
            g["seen"] = ts
            book = st.orderbooks[s]
            bid, ask = max(book["bids"]), min(book["asks"])
            px = bid if g["d"] == "Buy" else ask
            g["visible"] = book["bids" if g["d"] == "Buy" else "asks"][px]
            frame = st.frames.get(s)
            for k, p in list(g["copies"].items()):
                if frame and ts - frame["ts"] <= 60:
                    p["atr"] = bot.strategy_atr(frame, p["strategy"]) or p["atr"]
                res = advance(bot, g, p, k, ts, px, (bid + ask) / 2, p["atr"], metric)
                if res:
                    g["results"][k] = res
                    del g["copies"][k]
            if not g["copies"] and "base" in g["results"]:
                self.finish(g, ts)
            elif "base" not in g["results"] and uid not in live:
                self.drop(uid, "lost_reference")

    def count(self, a, d, reg, field):
        key = "|".join((a, d, reg or "unknown"))
        row = self.data["stats"].setdefault(key, {})
        row[field] = row.get(field, 0) + 1

    def signals(self, ts):
        data = self.data
        for s, src in self.league.lab.ranks.items():
            if src["ts"] != ts:
                continue
            winner = self.league.lab.winner(s, ts)
            data["ranked"].pop(s, None)
            options = []
            for row in src["candidates"]:
                uid = row["uid"]
                a, d = row["strategy"], row["side"]
                choice = data["choices"].get(uid)
                if not choice:
                    advice = advise(data["history"].get(a + ":" + d, []))
                    choice = dict(ts=ts, advice=advice)
                    data["choices"][uid] = choice
                    self.count(a, d, src["regime"], "signals")
                    if row["selected"]:
                        self.count(a, d, src["regime"], "eligible")
                if not row["selected"] or not (row["eligible"] or row["practice"]):
                    continue
                if not self.league.multiplier(self.league.main, a, d):
                    continue
                if winner.get("uid") == uid and not choice.get("selected"):
                    choice["selected"] = True
                    self.count(a, d, src["regime"], "chosen")
                if not winner:
                    continue
                if row["eligible"] != winner["eligible"]:
                    continue
                if winner["uid"] != uid and not choice.get("miss"):
                    choice["miss"] = True
                    why = (
                        "приоритет рыночной заявки"
                        if winner.get("market_order")
                        and not row["market_order"]
                        and not winner["eligible"]
                        else "другой сигнал"
                    )
                    self.reject(a, why)
                advice = choice["advice"]
                options.append(
                    (
                        row["expected"] + advice["edge"],
                        uid == winner["uid"],
                        uid,
                        a,
                        d,
                        advice,
                    )
                )
            if options and winner and any(r[1] for r in options):
                best = max(options, key=lambda r: r[:2])
                if not any(r[-1]["edge"] > 0 for r in options):
                    best = next(r for r in options if r[1])
                _, _, uid, a, d, advice = best
                data["ranked"][s] = dict(
                    ts=ts,
                    strategy=a,
                    side=d,
                    rule=advice["rule"],
                    n=advice["n"],
                    edge=advice["edge"],
                    baseline=winner["strategy"],
                )
                k = winner["uid"]
                if not data["choices"][k].get("paired") and not data["choices"][
                    uid
                ].get("paired"):
                    data["choices"][k]["paired"] = data["choices"][uid]["paired"] = True
                    data["batches"][k] = dict(
                        ts=ts,
                        control=k,
                        alternative=uid,
                        changed=uid != k,
                        rule=advice["rule"],
                    )

    def reject(self, a, why):
        reasons = self.data["reasons"].setdefault(a, {})
        reasons[why] = reasons.get(why, 0) + 1

    def tick(self, ts, offset):
        if self.key != REVISION + ":" + self.league.version:
            self.flush(ts, True)
            self.key = REVISION + ":" + self.league.version
            self.data = blank(ts)
            self.data["pullback"] = pullback_study.new(ts)
        self.signals(ts)
        for t, _, role, kind, s, a, d, uid, why, body in self.league.events[offset:]:
            if role == "main" and kind in ("executable", "fill", "closed"):
                obj = json.loads(body)
                if kind == "executable":
                    reg = obj["estimate"].get("regime")
                    self.data["dedup"][uid] = [ts, reg]
                else:
                    reg = obj.get("regime") or self.data["dedup"].get(uid, [0, None])[1]
                if kind == "closed" and obj.get("run") != self.league.version:
                    continue
                self.count(a, d, reg, kind)
            elif (
                role == "main"
                and kind == "decision"
                and json.loads(body)["state"] in ("blocked", "managed")
            ):
                self.reject(a, why)
            elif role.startswith("shadow:") and kind == "excluded" and a:
                self.reject(a, why)
            elif role.startswith("shadow:") and kind == "executable":
                self.count(
                    a,
                    d,
                    json.loads(body)["estimate"].get("regime"),
                    "executable_shadow",
                )
        self.simulate(ts)
        if ts - self.last >= 5:
            active = {g["obs"] for g in self.data["active"].values()}
            active.update(
                p.meta.get("observation")
                for b in self.league.shadows.values()
                for p in b.pending_orders
            )
            for k, batch in list(self.data["batches"].items()):
                if ts - batch["ts"] > 310 and any(
                    batch[r] not in active and r + "_r" not in batch
                    for r in ("control", "alternative")
                ):
                    del self.data["batches"][k]
            for field, ttl in (
                ("choices", 360),
                ("batches", 3 * 86400),
                ("ranked", 15),
                ("dedup", 4000),
            ):
                self.data[field] = {
                    k: v
                    for k, v in self.data[field].items()
                    if ts - (v[0] if field == "dedup" else v["ts"]) <= ttl
                }
            self.flush(ts)

    def flush(self, ts, force=False):
        if self.job:
            if not force and not self.job.done():
                return
            self.job.result()
        # Freeze the tick in C before handing it to the private writer.
        self.job = self.pool.submit(
            save,
            self.path,
            self.key,
            ts,
            json.dumps(self.data, allow_nan=False, separators=(",", ":")).encode(),
            self.pending,
        )
        self.pending = []
        self.last = ts
        if force:
            self.job.result()

    def report(self):
        data = self.data
        all_rows = [v for samples in data["history"].values() for v in samples]
        all_rows.sort(key=lambda v: v["base"]["ts"])
        table = {
            rule: summarize([r[rule] for r in all_rows])
            for rule in ("base", *RULES, "advisor", "vip0")
        }
        return dict(
            series=self.key,
            start=data["start"],
            active=len(data["active"]),
            complete=data["complete"],
            skipped=data["skipped"],
            variants=table,
            pullback=dict(
                data["pullback"],
                pending=sum(
                    "pullback" in g and "base" not in g["results"]
                    for g in data["active"].values()
                ),
            ),
            rules=RULES,
            reference=VIP0,
            fees=dict(
                maker=self.bot.CONFIG["commission_maker"],
                taker=self.bot.CONFIG["commission_taker"],
            ),
            funnel=[
                dict(
                    strategy=k.split("|")[0],
                    side=k.split("|")[1],
                    regime=k.split("|")[2],
                    **v,
                )
                for k, v in sorted(data["stats"].items())
            ],
            strategies=research.STRATEGIES,
            reasons=data["reasons"],
            ranked=data["ranked"],
            recommendations={k: advise(v) for k, v in data["history"].items()},
            target=TARGET,
            paired=len(data["comparisons"]),
            changed=sum(v["changed"] for v in data["comparisons"]),
            advantage=sum(
                v["alternative_r"] - v["control_r"] for v in data["comparisons"]
            ),
        )


class Observer:
    """Fail closed for research. A study outage must not pause the live paper engine."""

    def __init__(self, league):
        self.league = league
        self.study = None
        self.error = ""
        try:
            self.study = Study(league)
        except Exception:
            self.fail()

    def fail(self):
        log.exception("exit research isolated")
        self.error = "Ошибка дополнительного исследования выходов"

    def capture(self, method, *args, **kwargs):
        if self.error:
            return
        try:
            store = self.league.main.store
            if not store.heavy or store.level >= 85:
                if self.study.data["active"]:
                    for uid in list(self.study.data["active"]):
                        self.study.drop(uid, "storage_pause")
                return
            getattr(self.study, method)(*args, **kwargs)
        except Exception:
            self.fail()

    def close(self):
        if self.study:
            try:
                self.capture("flush", self.league.now, True)
            finally:
                self.study.pool.shutdown()

    def report(self):
        return dict(
            self.study.report() if self.study and not self.error else {},
            error=self.error,
        )
