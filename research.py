"""Observations at decision time, stratified estimates and an isolated shadow ledger."""

import json
import statistics
import math
import risk as margin
from collections import defaultdict, deque
from signals import signals

STRATEGIES = (
    "WALL",
    "TREND",
    "BREAKOUT",
    "SWING",
    "GRID",
    "PULLBACK",
    "MEAN_REVERSION",
)
UNSAFE = {"panic", "illiquid", "uncertain", "high_vol"}
SAMPLE_TARGET = 100
FIELDS = (
    "atr_pct",
    "percentile",
    "adx",
    "slope",
    "relative_volume",
    "flow",
    "imbalance",
    "walls",
    "spread",
    "oi",
    "funding",
    "btc",
    "eth",
    "mtf",
    "hour",
    "direction",
    "horizon",
    "vol_rel",
    "corr_btc",
    "corr_eth",
    "corr_open",
    "depth_bid",
    "depth_ask",
    "flow_delta",
    "wall_delta",
    "wall_move",
    "oi_price",
    "confidence",
    "limit_order",
    "distance",
    "impact",
    "size",
    "trend1",
    "trend5",
    "trend15",
    "trend60",
    "trend240",
)


def features(bars):
    if len(bars) < 30:
        return {}
    ohlc = [tuple(map(float, r[1:6])) for r in bars[-80:]]
    tr, plus, minus = [], [], []
    ema = ohlc[0][3]
    for prev, r in zip(ohlc, ohlc[1:]):
        _, h, l, c, v = r
        tr.append(max(h, prev[3]) - min(l, prev[3]))
        up, down = h - prev[1], prev[2] - l
        plus.append(up if up > max(0, down) else 0)
        minus.append(down if down > max(0, up) else 0)
        old = ema
        ema += (c - ema) * 2 / 21
    dx = []
    for i in range(len(tr) - 13, len(tr) + 1):
        p, m = sum(plus[i - 14 : i]), sum(minus[i - 14 : i])
        dx.append(abs(p - m) / (p + m or 1))
    atrs = [sum(tr[i - 14 : i]) / 14 / ohlc[i][3] for i in range(14, len(tr) + 1)]
    return dict(
        adx=100 * statistics.mean(dx),
        slope=ema / old - 1,
        ema=ema,
        percentile=sum(a < atrs[-1] for a in atrs) / len(atrs),
        relative_volume=v / (statistics.mean(r[4] for r in ohlc[-21:-1]) or 1),
    )


def classify(x, cap):
    if x["spread"] > cap or x.get("relative_volume", 1) < 0.05:
        return "illiquid"
    if x.get("vol_rel", 1) > 4 or abs(x.get("btc", 0)) > 0.06:
        return "panic"
    if "adx" not in x or not x.get("fresh"):
        return "uncertain"
    if x["percentile"] > 0.95 and x["vol_rel"] > 1.8:
        return "high_vol"
    if x["adx"] >= 25 and x["mtf"] * x["slope"] > 0:
        return "bull" if x["slope"] > 0 else "bear"
    if x["percentile"] < 0.15:
        return "squeeze"
    return "range" if x["adx"] < 25 else "uncertain"


def estimate(rows, symbol, hour):
    # Partial pooling: shrink the pair/time estimate towards a zero-centred prior.
    if not rows:
        return dict(n=0, expected=0, lower=None)
    w = [1 + 0.5 * (s == symbol) + 0.5 * (h // 6 == hour // 6) for s, h, r in rows]
    values = [r for s, h, r in rows]
    n = len(values)
    avg = sum(a * b for a, b in zip(w, values)) / (sum(w) + 30)
    bound = avg - 1.96 * max(1, statistics.pstdev(values)) / math.sqrt(n)
    return dict(n=n, expected=avg, lower=bound)


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS trials(id INTEGER PRIMARY KEY, symbol TEXT,strategy TEXT,side TEXT,
        regime TEXT,entry REAL,exit REAL,net_r REAL,cost_r REAL,stop INTEGER,mfe REAL,mae REAL,
        features TEXT,valid INTEGER);
    CREATE INDEX IF NOT EXISTS trials_exit ON trials(exit);
    CREATE TABLE IF NOT EXISTS qualification(strategy TEXT,side TEXT,signature TEXT,state TEXT,PRIMARY KEY(strategy,side,signature));
    CREATE TABLE IF NOT EXISTS violations(ts REAL,reason TEXT);
    CREATE TABLE IF NOT EXISTS models_pinned(name TEXT PRIMARY KEY);
    CREATE TABLE IF NOT EXISTS shadow(key TEXT PRIMARY KEY,body TEXT);
    """)
    names = {r[1] for r in db.execute("PRAGMA table_info(trials)")}
    for name, kind in (("candidate", "INTEGER"), ("signature", "TEXT")):
        if name not in names:
            db.execute(f"ALTER TABLE trials ADD COLUMN {name} {kind}")


class Lab:
    def __init__(self, db, market):
        schema(db)
        self.db = db
        self.market = market
        self.ranks = {}
        self.last = {}
        self.signature = ""
        self.checked = 0
        self.approved = {}
        self.model = None
        self.model_info = {}
        self.open = {k: json.loads(v) for k, v in db.execute("SELECT * FROM shadow")}
        for p in self.open.values():
            p["valid"] = False
        self.samples = defaultdict(lambda: deque(maxlen=2000))
        for s, a, d, r, t, value in db.execute(
            "SELECT symbol,strategy,side,regime,entry,net_r FROM (SELECT * FROM trials WHERE valid=1 ORDER BY exit DESC LIMIT 50000) ORDER BY exit"
        ):
            self.samples[a, d, r].append((s, int(t // 3600) % 24, value))

    def retire(self, symbol):
        self.ranks.pop(symbol, None)
        self.last.pop(symbol, None)
        with self.db:
            for key, p in list(self.open.items()):
                if p["symbol"] == symbol:
                    self.db.execute("DELETE FROM shadow WHERE key=?", (key,))
                    del self.open[key]

    def resolve(self, s, now, bid, ask, frame, manage, cfg):
        for key, p in list(self.open.items()):
            if p["symbol"] != s:
                continue
            long = p["side"] == "Buy"
            if (
                now - p["seen"] > 10
                or now - self.market.metrics.get(s, {}).get("ts", 0) > 180
                or p.get("signature") != self.signature
            ):
                p["valid"] = False
            p["seen"] = now
            if p["pending"]:
                if now - p["timestamp"] >= p["timeout"]:
                    with self.db:
                        self.db.execute("DELETE FROM shadow WHERE key=?", (key,))
                    del self.open[key]
                    continue
                if ask > p["entry_price"] if long else bid < p["entry_price"]:
                    continue
                p.update(pending=False, timestamp=now)
            px = bid if long else ask
            margin.charge(p, self.market.metrics.get(s), now)
            reason = manage(p, px, p["atr"], now)
            if not reason:
                continue
            sign = 1 if long else -1
            slip = cfg["slippage_bps"] / 10000
            fill = px * (1 - sign * slip)
            costs = (
                p["entry_commission"]
                + fill * cfg["commission_taker"]
                + p.get("funding_paid", 0)
            )
            r = (sign * (fill - p["entry_price"]) - costs) / p["risk"]
            friction = (
                costs + slip * px + p["slip"] + p["features"]["spread"] * px
            ) / p["risk"]
            a, d, reg, t = p["strategy"], p["side"], p["regime"], p["timestamp"]
            with self.db:
                self.db.execute(
                    "INSERT INTO trials VALUES(NULL,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        s,
                        a,
                        d,
                        reg,
                        t,
                        now,
                        r,
                        friction,
                        int(reason == "STOP_LOSS"),
                        p["mfe"],
                        p["mae"],
                        json.dumps(p["features"]),
                        int(p["valid"]),
                        int(p.get("candidate", False)),
                        p.get("signature", ""),
                    ),
                )
                self.db.execute("DELETE FROM shadow WHERE key=?", (key,))
            if p["valid"]:
                self.samples[a, d, reg].append((s, int(t // 3600) % 24, r))
            del self.open[key]

    def observe(
        self, s, now, frame, bid, ask, imb, counter, walls, cfg, manage, manual
    ):
        if self.market.store.level >= 90 or "account" in getattr(
            self.market.store, "capped", []
        ):
            return
        league = getattr(self, "league", None)
        if league is None:
            self.resolve(s, now, bid, ask, frame, manage, cfg)
        if now - self.last.get(s, 0) < 5:
            if league and (
                2 * (ask - bid) / (ask + bid) > cfg["max_spread_pct"]
                or now - frame["ts"] > 60
                or now - self.market.metrics.get(s, {}).get("ts", 0) > 180
            ):
                previous = league.regimes.get(s, {})
                if previous.get("regime") not in UNSAFE:
                    unsafe = (
                        "illiquid"
                        if 2 * (ask - bid) / (ask + bid) > cfg["max_spread_pct"]
                        else "uncertain"
                    )
                    league.regimes[s] = dict(
                        minute=frame.get("minute", int(now // 60) - 1),
                        raw=unsafe,
                        count=0,
                        regime=unsafe,
                    )
                    frame["reg"]["regime"] = unsafe
                    self.ranks.pop(s, None)
                    league.event("market", "regime", s, reason=unsafe)
            return
        self.last[s] = now
        m = self.market
        metric = m.metrics.get(s, {})
        x = dict(frame["reg"], **metric)
        hour = int(now // 3600) % 24
        x.update(
            spread=2 * (ask - bid) / (ask + bid),
            flow=m.imbalance(s, now),
            walls=len(walls),
            imbalance=imb,
            fresh=now - metric.get("ts", 0) < 180 and now - frame["ts"] < 60,
            mtf=sum(
                {"BULLISH": 1, "BEARISH": -1}.get(v, 0) for v in frame["mtf"].values()
            ),
            hour=hour,
        )
        for ref in ("BTC", "ETH"):
            x[ref.lower()] = m.returns.get(ref + "USDT", {}).get(
                int(now // 3600) * 3600 - 3600, 0
            )
        reg = classify(x, cfg["max_spread_pct"])
        if league:
            reg = league.analyze(s, frame, x, reg, now, walls, bid, ask)
        frame["reg"]["regime"] = reg
        ranks = []
        for a in STRATEGIES:
            for sig in signals(a, cfg, bid, ask, frame, imb, counter, walls):
                sign = 1 if sig.side == "Buy" else -1
                entry = (
                    sig.entry * (1 + sign * cfg["slippage_bps"] / 10000)
                    if sig.market
                    else sig.entry
                )
                fee = (
                    entry
                    * cfg["commission_taker" if sig.market else "commission_maker"]
                )
                cost = fee + sig.sl * (
                    cfg["commission_taker"] + cfg["slippage_bps"] / 10000
                )
                risk = abs(entry - sig.sl) + cost
                if min(sig.sl, sig.tp, risk) <= 0:
                    continue
                horizon = sig.time_stop or cfg["time_stop_seconds"]
                vector = dict(
                    x, direction=sign, horizon=horizon, strategy=a, regime=reg, symbol=s
                )
                prediction = None
                permitted = True
                if self.model is not None:
                    import learning

                    prediction = learning.infer(
                        self.model.predict(learning.vector(vector), thread_count=1)
                    )
                    permitted = learning.allows(prediction)
                vector.update(
                    prediction=prediction,
                    model=self.model_info.get("active"),
                    permitted=permitted,
                )
                metrics = estimate(self.samples[a, sig.side, reg], s, hour)
                viable = (
                    permitted
                    and reg not in UNSAFE
                    and sign * (sig.tp - entry) > cost
                    and (
                        a == "GRID"
                        or sign * (sig.tp - entry) - cost
                        >= risk * cfg["min_reward_risk"]
                    )
                )
                candidate = (
                    viable and metrics["n"] >= SAMPLE_TARGET and metrics["lower"] > 0
                )
                selected = (
                    viable
                    and manual in ("AUTO", a)
                    and (manual != "AUTO" or a != "BREAKOUT" or cfg["auto_breakout"])
                )
                eligible = (
                    selected
                    and candidate
                    and now - self.checked < 7200
                    and self.approved.get((a, sig.side), False)
                )
                # This lane never marks a trial as a validation candidate.
                practice = (
                    cfg.get("paper_exploration", False) and selected and x["fresh"]
                )
                ranks.append(
                    dict(
                        strategy=a,
                        side=sig.side,
                        eligible=bool(eligible),
                        practice=bool(practice),
                        market_order=sig.market,
                        prediction=prediction,
                        model=vector["model"],
                        **metrics,
                    )
                )
                if league:
                    league.observe(
                        s,
                        now,
                        frame,
                        bid,
                        ask,
                        imb,
                        sig,
                        vector,
                        ranks[-1],
                        candidate,
                        selected,
                    )
                    continue
                key = f"{s}:{a}:{sig.level}"
                if key in self.open or now - frame["ts"] > 60:
                    continue
                u = m.universe
                valid = bool(
                    x["fresh"]
                    and (
                        getattr(m, "manual", False)
                        or (
                            u.get("verified")
                            and u["day"] == int(now // 86400) * 86400
                            and s in u["symbols"]
                        )
                    )
                )
                p = dict(
                    symbol=s,
                    strategy=a,
                    side=sig.side,
                    timestamp=now,
                    entry_price=entry,
                    entry_commission=fee,
                    sl=sig.sl,
                    tp=sig.tp,
                    qty=1,
                    pending=not sig.market,
                    timeout=3600 if a == "GRID" else cfg["order_timeout_seconds"],
                    time_stop=horizon,
                    seen=now,
                    valid=valid,
                    signature=self.signature,
                    candidate=candidate,
                    regime=reg,
                    features=vector,
                    risk=risk,
                    slip=abs(sig.entry - entry),
                    atr=frame["atr60"]
                    if a in ("TREND", "SWING")
                    else frame["atr15"]
                    if a in ("BREAKOUT", "PULLBACK", "MEAN_REVERSION")
                    else frame["sr"]["atr"],
                    mfe=0,
                    mae=0,
                )
                with self.db:
                    self.db.execute(
                        "INSERT INTO shadow VALUES(?,?)", (key, json.dumps(p))
                    )
                self.open[key] = p
        ranks.sort(
            key=lambda r: (
                r["eligible"],
                r["practice"] and r["market_order"],
                r["practice"],
                r["lower"] if r["lower"] is not None else -1e9,
            ),
            reverse=True,
        )
        self.ranks[s] = dict(ts=now, regime=reg, features=x, candidates=ranks)

    def progress(self, now):
        """Track the sample floor separately from strict admission and ML training."""
        reports = {(t["strategy"], t["side"]): t for t in getattr(self, "reports", [])}
        results = []
        for strategy in STRATEGIES:
            for side in ("Buy", "Sell"):
                groups = {
                    reg: rows
                    for (a, d, reg), rows in self.samples.items()
                    if a == strategy and d == side and rows
                }
                usable = {k: len(v) for k, v in groups.items() if k not in UNSAFE}
                best = max(usable, key=usable.get, default=None)
                pending = [
                    p["pending"]
                    for p in self.open.values()
                    if p["strategy"] == strategy and p["side"] == side
                ]
                report = reports.get((strategy, side), {})
                stage = report.get("status", "сбор данных")
                if stage in ("контроль 90 дней", "наблюдение 30 дней"):
                    days = 90 if stage == "контроль 90 дней" else 120
                    remaining = max(
                        0, math.ceil((report["start"] + days * 86400 - now) / 86400)
                    )
                    stage += f" · осталось {remaining} дн."
                results.append(
                    dict(
                        strategy=strategy,
                        side=side,
                        regime=best,
                        count=usable.get(best, 0),
                        target=SAMPLE_TARGET,
                        total=sum(map(len, groups.values())),
                        net=sum(v for rows in groups.values() for _, _, v in rows),
                        pending=sum(pending),
                        opened=len(pending) - sum(pending),
                        approved=self.approved.get((strategy, side), False),
                        stage=stage,
                    )
                )
        return results

    def winner(self, s, now):
        if hasattr(self, "league"):
            if getattr(getattr(self.league,"main",None), "capital_only", False):
                return self.league.choose(s, now, "capital")
            return self.league.choose(
                s, now, "candidate" if self.league.promoted else "control"
            )
        return self.baseline(s, now)

    def baseline(self, s, now):
        row = self.ranks.get(s, {})
        if now - row.get("ts", 0) <= 10:
            for choice in row.get("candidates", []):
                if choice["eligible"] and self.approved.get(
                    (choice["strategy"], choice["side"])
                ):
                    return choice
            for choice in row.get("candidates", []):
                if (
                    choice.get("practice")
                    and now - self.market.metrics.get(s, {}).get("ts", 0) < 180
                ):
                    return dict(choice, eligible=False, lane="practice")
        return {}
