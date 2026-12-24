# adapter.py - независимый адаптивный движок (v12)
import json
import sqlite3
import time

import analyzer
import storage
from runtime import DATA

KN = DATA / "knowledge.db"


class Adapter:
    def __init__(self):
        self.state = None
        self.CONFIG = None
        self.get_param = None
        self.config_api = None
        self.kn_conn, self.kn_cur = self._init()
        self.last_decision = {}
        self.canary = {}
        self.version = 0
        # Для гистерезиса смен стратегии: хранит (candidate_strategy, count)
        self._streaks = {}

    def _init(self):
        conn = sqlite3.connect(KN, check_same_thread=False)
        storage.setup(conn)
        c = conn.cursor()
        c.execute("""CREATE TABLE IF NOT EXISTS adaptive_log(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,
            symbol TEXT,param TEXT,old TEXT,new TEXT,reason TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS config_versions(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,
            version INT,overrides TEXT,note TEXT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS strategy_performance(id INTEGER PRIMARY KEY AUTOINCREMENT,ts REAL,
            symbol TEXT,strategy TEXT,trades INT,wr REAL,gross REAL,fees REAL,net REAL,avg_mfe REAL,avg_mae REAL)""")
        c.execute("""CREATE TABLE IF NOT EXISTS pair_knowledge(symbol TEXT PRIMARY KEY,ts REAL,strategy TEXT,
            risk_mult REAL,reason TEXT,locked INT)""")
        c.execute("""CREATE TABLE IF NOT EXISTS live_regime(symbol TEXT PRIMARY KEY,ts REAL,vol_rel REAL,
            trendiness REAL,wall_share REAL,atr_pct REAL,bo_active INT,bo_side TEXT)""")
        c.execute("CREATE INDEX IF NOT EXISTS adaptive_time ON adaptive_log(ts)")
        conn.commit()
        return conn, c

    def start(self, state, CONFIG, get_param, config_api):
        self.state = state
        self.CONFIG = CONFIG
        self.get_param = get_param
        self.config_api = config_api
        try:
            self.kn_cur.execute("SELECT MAX(version) FROM config_versions")
            r = self.kn_cur.fetchone()
            self.version = r[0] or 0
        except Exception:
            self.version = 0
        self.invalidate()
        self.record_settings("Стартовые настройки пар")

    # --- публикация live-метрик (вызывает бот) ---
    def publish_regime(self, symbol, reg, bo):
        self.kn_cur.execute(
            "INSERT OR REPLACE INTO live_regime(symbol,ts,vol_rel,trendiness,wall_share,atr_pct,bo_active,bo_side) VALUES(?,?,?,?,?,?,?,?)",
            (
                symbol,
                time.time(),
                reg.get("vol_rel", 1),
                reg.get("trendiness", 0),
                reg.get("wall_share", 0),
                reg.get("atr_pct", 0),
                1 if bo.get("active") else 0,
                bo.get("side") or "",
            ),
        )

    def read_regime(self, symbol):
        self.kn_cur.execute(
            "SELECT vol_rel,trendiness,wall_share,atr_pct,bo_active,bo_side FROM live_regime WHERE symbol=?",
            (symbol,),
        )
        r = self.kn_cur.fetchone()
        return r or (1.0, 0.0, 0.0, 0.0, 0, None)

    # --- журнал/версии/знания ---
    def log(self, symbol, param, old, new, reason):
        self.kn_cur.execute(
            "INSERT INTO adaptive_log(ts,symbol,param,old,new,reason) VALUES(?,?,?,?,?,?)",
            (time.time(), symbol, param, str(old), str(new), reason),
        )

    def bump(self, note):
        """Record a new config_versions entry only if overrides changed since last version.
        Avoid noisy duplicate entries when nothing actually changed.
        """
        try:
            cur_overrides = json.dumps(self.CONFIG.get("pair_overrides", {}), sort_keys=True)
        except Exception:
            cur_overrides = json.dumps(self.CONFIG.get("pair_overrides", {}))
        # fetch last overrides
        self.kn_cur.execute("SELECT overrides FROM config_versions ORDER BY version DESC LIMIT 1")
        r = self.kn_cur.fetchone()
        last_overrides = r[0] if r and r[0] is not None else None
        if last_overrides is not None:
            try:
                # normalize JSON string for comparison
                import json as _json

                last_norm = _json.dumps(_json.loads(last_overrides), sort_keys=True)
            except Exception:
                last_norm = last_overrides
        else:
            last_norm = None
        # If overrides identical, do not create a new version entry
        if last_norm == cur_overrides:
            return
        # Otherwise insert new version
        self.version += 1
        self.kn_cur.execute(
            "INSERT INTO config_versions(ts,version,overrides,note) VALUES(?,?,?,?)",
            (time.time(), self.version, cur_overrides, note),
        )

    def save_knowledge(self, symbol, strat, rm, reason, locked):
        if locked:
            return
        self.kn_cur.execute(
            "INSERT OR REPLACE INTO pair_knowledge(symbol,ts,strategy,risk_mult,reason,locked) VALUES(?,?,?,?,?,?)",
            (symbol, time.time(), strat, rm, reason, 1 if locked else 0),
        )

    # --- оценка пары ---
    def evaluate(self, symbol, reg, bo):
        """Automatic decisions never overwrite manual settings or compound risk."""
        if hasattr(self.state,"lab"):
            now=time.time()
            pick=self.state.lab.winner(symbol,now)
            strat=pick.get("strategy","OFF")
            rm=1 if pick else 0
            reason=(f"Оценка {pick['expected']:.3f} R" if pick else "нет подтверждённого преимущества")
            if pick.get("lane") == "practice":
                reason="Учебный вход · риск до 0,1%"
            elif not pick and getattr(self.state,"capital_only",False):
                reason="Основной счёт ждёт подтверждённого преимущества"
            elif not pick and self.CONFIG.get("paper_exploration"):
                reason="Ожидание учебного сигнала"
            self.canary[symbol]=rm
            self.last_decision[symbol]=dict(strategy=strat,risk_mult=rm,reason=reason,ts=now,suggestions=[])
            return
        self.publish_regime(symbol, reg, bo)
        rows = analyzer.get_rows(self.state.db_conn, symbol, 72)
        m = analyzer.trade_metrics(rows)
        h1, h2 = analyzer.halves(rows)
        scores = analyzer.strategy_scores(rows)
        suggestions = analyzer.adaptive_rules(
            m, h1, h2, self.get_param, symbol, analyzer.perf_by_exit(rows)
        )
        previous = self.last_decision.get(symbol, {})
        current = previous.get("strategy", "AUTO")
        sample = self.get_param(symbol, "min_sample")
        auto_bo = bo if self.CONFIG["auto_breakout"] else {}
        strat, rm, reason = analyzer.decide_strategy(
            scores, reg, auto_bo, current, False, m, h1, h2, min_sample=sample
        )
        mode = self.get_param(symbol, "adapter_mode")
        manual = self.get_param(symbol, "strategy")
        if manual != "AUTO" or mode == "manual" or not self.CONFIG["adaptive_enabled"]:
            strat = manual if manual != "AUTO" else analyzer.recommend(reg)[0]
            if strat == "FEE_NEGATIVE":
                strat = "OFF"
            rm = 0 if strat == "OFF" else 1
            reason = "фиксированная стратегия" if manual != "AUTO" else "режим без адаптации"
        else:
            if m["n"] < sample:
                rm = min(rm, self.get_param(symbol, "canary_fraction"))
            rm = min(1, rm * {"tight": 0.5, "balanced": 1, "aggressive": 1.5}[mode])
            # Do not delay a safety veto or keep an expired breakout alive.
            switching = not (strat == "TREND" and reg.get("channel"))
            if (
                switching
                and current not in ("AUTO", "OFF", "BREAKOUT")
                and scores.get(current, {}).get("net_per_trade", 1) > 0
                and strat not in ("BREAKOUT", "OFF", current)
            ):
                candidate, count = self._streaks.get(symbol, (None, 0))
                count = count + 1 if candidate == strat else 1
                self._streaks[symbol] = (strat, count)
                if (
                    count < self.CONFIG["adapter_hysteresis_count"]
                    or time.time() - previous["changed"] < self.CONFIG["hysteresis"]
                ):
                    strat = current
                    rm = min(rm, previous["risk_mult"])
                    reason = "ожидание подтверждения смены стратегии"
            else:
                self._streaks.pop(symbol, None)
        now = time.time()
        changed = now if current != strat else previous.get("changed", now)
        if current != strat or previous.get("risk_mult") != rm:
            self.log(
                symbol,
                "strategy × risk",
                f"{current} × {previous.get('risk_mult', '—')}",
                f"{strat} × {rm}",
                reason,
            )
        self.canary[symbol] = rm
        self.last_decision[symbol] = dict(
            strategy=strat, risk_mult=rm, reason=reason, ts=now, changed=changed, suggestions=suggestions
        )
        self.save_knowledge(symbol, strat, rm, reason, manual != "AUTO")
        self.kn_conn.commit()

    def invalidate(self):
        self.last_decision.clear()
        self.canary.clear()
        self._streaks.clear()

    def record_settings(self, note):
        self.bump(note)
        self.kn_conn.commit()

    def public_state(self):
        self.kn_cur.execute(
            "SELECT symbol,param,old,new,reason,ts FROM adaptive_log ORDER BY id DESC LIMIT 50"
        )
        log = [
            {"symbol": r[0], "param": r[1], "old": r[2], "new": r[3], "reason": r[4], "ts": r[5]}
            for r in self.kn_cur.fetchall()
        ]
        self.kn_cur.execute("SELECT version,note,ts FROM config_versions ORDER BY version DESC LIMIT 15")
        versions = [{"version": r[0], "note": r[1], "ts": r[2]} for r in self.kn_cur.fetchall()]
        pairs = {}
        for s in self.CONFIG["symbols"]:
            d = self.last_decision.get(s, {})
            pairs[s] = {
                "set": self.get_param(s, "strategy"),
                "adapter_strategy": d.get("strategy"),
                "adapter_mode": self.get_param(s, "adapter_mode"),
                "risk_mult": self.get_param(s, "risk_mult"),
                "locked": self.get_param(s, "strategy") != "AUTO",
                "canary": self.canary.get(s),
                "decision": d,
            }
        return {"pairs": pairs, "log": log, "versions": versions, "version": self.version}


adapter = Adapter()
