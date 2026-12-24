"""Bybit public market data, paper account, and local web controls."""

import asyncio
import json
import logging
import math
import sqlite3
import time
from contextlib import asynccontextmanager
from datetime import datetime, timezone
from urllib.parse import urlsplit

import aiohttp
import websockets
from fastapi import FastAPI, HTTPException, Request, WebSocket, WebSocketDisconnect
from fastapi.responses import HTMLResponse, JSONResponse

import os
import base64
import secrets
import sys
import adaptive
import exit_study
import grid_study
import pilot
import study16
import horizons16
import fast_learning
import psutil
import market
import risk
import research
import learning
import validation
import storage
import adapter
import analyzer
import config_api
from runtime import DATA, FEED
from signals import signals
from web_ui import WEB_PAGE

VERSION = "v16.3.0-paper"
BRANCH = os.getenv("BOT_BRANCH", "unknown")
REVISION = os.getenv("BOT_REVISION", "unknown")

logging.basicConfig(
    level=logging.INFO, format="%(asctime)s - %(name)s - %(levelname)s - %(message)s"
)
logger = logging.getLogger("BotServer")

CONFIG = {
    "virtual_balance": 500.0,
    "leverage": 10,
    "symbols": ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"],
    "pair_overrides": {},
    "allowed_side": "BOTH",
    "locked_strict": False,
    "margin_pct": 0.1,
    "max_risk_pct": 0.01,
    "max_notional": 1000.0,
    "max_total_notional": 1500.0,
    "max_open_positions": 4,
    "max_pending_orders": 12,
    "max_daily_trades": 30,
    "main_daily_trade_limit": -1,
    "research_daily_trade_limit": -1,
    "max_daily_commission": 10.0,
    "daily_loss_halt_pct": 0.03,
    "sl_budget_ratio": 0.64,
    "slippage_bps": 2.0,
    "strategy": "AUTO",
    "risk_mult": 1.0,
    "adapter_mode": "balanced",
    "wall_volume_multiplier": 6.0,
    "wall_min_age_seconds": 60,
    "wall_persistence_check": 5,
    "limit_order_offset_pct": 0.0001,
    "order_timeout_seconds": 60,
    "sl_behind_wall_pct": 0.002,
    "min_sl_distance_pct": 0.004,
    "be_threshold_pct": 0.003,
    "trail_activation_pct": 0.01,
    "trail_atr_mult": 1.5,
    "trail_min_pct": 0.006,
    "tp_atr_mult": 3.0,
    "min_tp_pct": 0.008,
    "tp_round_number_preference": True,
    "grace_seconds": 2.0,
    "time_stop_seconds": 900,
    "trend_sl_atr_mult": 2.5,
    "trend_trail_atr_mult": 2.0,
    "imbalance_threshold": 0.5,
    "imbalance_confirmation_ticks": 6,
    "trend_tp_pct": 0.012,
    "trend_tp_atr_mult": 4.5,
    "min_reward_risk": 1.0,
    "swing_sl_atr_mult": 2.5,
    "swing_tp_atr_mult": 4.0,
    "swing_time_stop": 86400,
    "swing_risk_mult": 0.75,
    "grid_levels": 4,
    "grid_step_pct": 0.004,
    "grid_tp_mult": 1.2,
    "allow_grid_with_position": False,
    "grid_time_stop_seconds": 43200,
    "breakout_lookback": 24,
    "breakout_max_range_pct": 0.06,
    "breakout_volume_mult": 3.0,
    "breakout_sl_atr_mult": 1.5,
    "breakout_trail_atr_mult": 3.0,
    "breakout_cooldown_seconds": 7200,
    "breakout_time_stop": 21600,
    "min_atr_pct_abs": 0.0016,
    "trading_hours_blacklist": [],
    "max_spread_pct": 0.0006,
    "atr_period": 14,
    "trend_price_tolerance_pct": 0.005,
    "require_trend_alignment": True,
    "mtf_timeframes": ["5", "15"],
    "mtf_min_confirms": 2,
    "adapter_hysteresis_count": 3,
    "canary_fraction": 0.25,
    "loss_cooldown_seconds": 300,
    "min_atr_rel": 0.4,
    "max_atr_rel": 4.0,
    "adaptive_enabled": True,
    "min_sample": 20,
    "hysteresis": 21600,
    "commission_maker": 0.00036,
    "commission_taker": 0.001,
    "ema_period": 20,
    "update_interval": 0.2,
    "data_stale_threshold": 5,
    "ws_ping_interval": 20,
    "ws_ping_timeout": 10,
    "bybit_base_url": "https://api.bybit.com",
    "autostart": True,
    "paper_exploration": False,
    "auto_breakout": False,
}
config_api.init_config_api(CONFIG, DATA / "config_override.json")


def get_param(symbol, key):
    """Получение параметра с приоритетом: override пары -> глобальный CONFIG -> sensible default
    Defaults are intentionally loose (allowed_side=BOTH, locked=False, risk_mult=1.0)
    """
    overrides = CONFIG.get("pair_overrides") or {}
    pair_override = overrides.get(symbol) or {}
    # Сначала ищем в override пары, потом в глобальном CONFIG
    if key in pair_override:
        return pair_override[key]
    # fall back to global CONFIG
    if key in CONFIG:
        return CONFIG.get(key)
    # final sensible defaults
    if key == "allowed_side":
        return "BOTH"
    if key == "locked":
        return False
    if key == "risk_mult":
        return 1.0
    return None


def price_decimals(p):
    p = abs(p)
    if p >= 1000:
        return 2
    if p >= 100:
        return 3
    if p >= 1:
        return 4
    if p >= 0.01:
        return 6
    return 8


# --- Throttled logging for warnings (PR1 2.5)
_last_log = {}


def log_warn_throttle(symbol, reason_key, msg, interval=60):
    """Log warning at most once per (symbol, reason_key) per interval seconds."""
    now = time.time()
    k = (symbol, reason_key)
    last = _last_log.get(k, 0)
    if now - last >= interval:
        logger.warning(msg)
        _last_log[k] = now
    else:
        # optionally, keep a debug for suppressed logs
        logger.debug(f"throttled warning {symbol} {reason_key} (suppressed)")


# --- REST observability (BUG-1 PR1)
_rest_state = {"fails": 0, "last_err": "", "ok": True}


def rest_fail(msg):
    _rest_state["fails"] += 1
    _rest_state["last_err"] = msg[:80]
    _rest_state["ok"] = False
    log_warn_throttle("REST", "down", f"⚠️ REST down: {msg}", 60)


async def fetch_json(url, params=None, ep="rest"):
    pacer = state.pacer
    try:
        for attempt in range(3):
            await pacer.acquire()
            if not state.http_session or state.http_session.closed:
                await init_http_session()
            async with state.http_session.get(url, params=params) as r:
                if r.status == 403:
                    pacer.pause(r.headers, 600)
                    pacer.limits += 1
                    rest_fail(f"HTTP 403 {ep}, пауза 10 мин")
                    await close_http_session()
                    return None
                data = await r.json() if r.status == 200 else {}
                if r.status == 429 or data.get("retCode") in (10006, 429):
                    pacer.pause(r.headers, 2 ** (attempt + 1))
                    pacer.limits += 1
                    rest_fail(f"Bybit rate limit: {ep}")
                    continue
                if r.status != 200:
                    rest_fail(f"HTTP {r.status} {ep}")
                    return None
                if data.get("retCode") != 0 or not data.get("result", {}).get("list"):
                    rest_fail(f"{ep}: {data.get('retMsg', 'empty data')}")
                    return None
                if r.headers.get("X-Bapi-Limit-Status") == "0":
                    pacer.pause(r.headers, 1)
                _rest_state.update(ok=True, fails=0, last_err="")
                return data
        return None
    except Exception as e:
        rest_fail(f"{type(e).__name__}: {e} [{ep}]")
        return None


def round_price(p):
    return round(p, price_decimals(p))


def round_grid(p):
    if p >= 1000:
        return 100
    if p >= 100:
        return 10
    if p >= 10:
        return 1
    if p >= 1:
        return 0.1
    if p >= 0.1:
        return 0.01
    return 0.001


def tp_to_round(p, side):
    g = round_grid(p)
    return math.ceil(p / g) * g if side == "Buy" else math.floor(p / g) * g


def median(v):
    if not v:
        return 0
    s = sorted(v)
    n = len(s)
    return s[n // 2] if n % 2 else (s[n // 2 - 1] + s[n // 2]) / 2


class BotState:
    def __init__(self):
        self.is_trading = False
        self.orderbooks = {s: {"bids": {}, "asks": {}} for s in CONFIG["symbols"]}
        self.last_prices = {s: 0.0 for s in CONFIG["symbols"]}
        self.last_update_time = {s: 0.0 for s in CONFIG["symbols"]}
        self.clients = set()
        self.start_time = None
        self.bybit_ws = None
        self.db_conn = self.db_cursor = None
        self.http_session = None
        self.pacer = market.RestPacer()
        self.candle_cache = {}
        self.sym_info = {}
        self.ws_connected = False
        self.support_resistance = {s: {} for s in CONFIG["symbols"]}
        self.current_trading_day = datetime.now(timezone.utc).date()
        self.pending_orders = []
        self.pending_id = 1
        self.imbalance_counters = {}
        self.cooldown_until = {s: 0.0 for s in CONFIG["symbols"]}
        self.tick_total = {}
        self.tick_walls = {}
        self.atr_hist = {}
        self.daily_trades = 0
        self.daily_commission = 0.0
        self.breakeven_trades = 0
        self.demo_step = 0
        self.frames = {}
        self.last_snapshot = 0
        self.session_paused = False
        self.saved = None
        self.last_book = {}
        self.last_tick = 0.0
        self.loop_errors = 0
        self.guard = {}
        self.stats = {
            "virtual_balance": CONFIG["virtual_balance"],
            "initial_balance": CONFIG["virtual_balance"],
            "total_trades": 0,
            "winning_trades": 0,
            "losing_trades": 0,
            "total_pnl": 0.0,
            "daily_pnl": 0.0,
            "open_positions": {},
        }
        self.open_positions = self.stats["open_positions"]

    def sync_balance(self):
        self.stats["virtual_balance"] = paper_engine.balance

    def load_stats(self):
        try:
            self.db_cursor.execute("SELECT * FROM session_stats WHERE id=1")
            r = self.db_cursor.fetchone()
            if r:
                self.stats = {
                    "virtual_balance": r[2],
                    "initial_balance": r[1],
                    "total_trades": r[3],
                    "winning_trades": r[4],
                    "losing_trades": r[5],
                    "total_pnl": r[6],
                    "daily_pnl": r[7],
                    "start_time": r[8],
                    "open_positions": {},
                }
                self.open_positions = self.stats["open_positions"]
            self.db_cursor.execute(
                "SELECT COUNT(*) FROM trades WHERE gross_pnl>0 AND pnl<=0"
            )
            self.breakeven_trades = (
                self.db_cursor.fetchone()[0]
                + self.db_conn.execute(
                    "SELECT coalesce(sum(be),0) FROM archive"
                ).fetchone()[0]
            )
        except sqlite3.Error:
            logger.exception("load_stats")
            raise

    def save_stats(self):
        # Pending orders are session-only. Their full reserves must be free on recovery.
        cash = paper_engine.balance + sum(
            p.margin + p.commission for p in self.pending_orders
        )
        meta = json.dumps(
            dict(
                day=str(self.current_trading_day),
                trades=self.daily_trades,
                commission=self.daily_commission,
                cooldown=self.cooldown_until,
                demo_step=self.demo_step,
                paused=self.session_paused,
                guard={
                    k: v
                    for k, v in self.guard.items()
                    if k not in ("equity", "stale", "dd")
                },
            )
        )
        signature = (
            meta,
            cash,
            self.stats["total_trades"],
            json.dumps(self.open_positions),
        )
        if self.saved == signature:
            return
        with self.db_conn:
            self.db_cursor.execute(
                """UPDATE session_stats SET current_balance=?,total_trades=?,winning_trades=?,
                losing_trades=?,total_pnl=?,daily_pnl=?,last_updated=? WHERE id=1""",
                (
                    cash,
                    self.stats["total_trades"],
                    self.stats["winning_trades"],
                    self.stats["losing_trades"],
                    self.stats["total_pnl"],
                    self.stats["daily_pnl"],
                    time.time(),
                ),
            )
            self.db_cursor.execute(
                "INSERT OR REPLACE INTO runtime VALUES(1,?)", (meta,)
            )
            save_open_positions()
        self.saved = signature


state = BotState()


def main_account():
    return state


def engine_for(account):
    return account.engine if account is not None else paper_engine


def has_position_for_symbol(symbol, account=None):
    state = account if account is not None else main_account()
    return any(k == symbol or k.startswith(symbol + "#") for k in state.open_positions)


def has_plain_position(symbol):
    return symbol in state.open_positions


def total_notional(account=None):
    state = account if account is not None else main_account()
    return sum(p["notional"] for p in state.open_positions.values()) + sum(
        po.notional for po in state.pending_orders
    )


def eff_risk_mult(symbol, strat, account=None):
    state = account if account is not None else main_account()
    if strat == "OFF":
        return 0.0
    v = get_param(symbol, "risk_mult")
    base = v if v is not None else 1.0
    canary_val = 1 if hasattr(state, "book_id") else adapter.adapter.canary.get(symbol)
    # Если канарейка=None (пара еще не оценена), используем 1.0
    # Если канарейка=0.0 (OFF), блокируем торговлю возвращая 0
    # Если канарейка в диапазоне (0,1], используем её для снижения риска
    mult = canary_val if canary_val is not None else 1.0
    return base * mult


def init_db():
    conn = sqlite3.connect(DATA / "market_data.db", check_same_thread=False)
    c = conn.cursor()
    storage.setup(conn)
    storage.schema(conn)
    c.execute("""CREATE TABLE IF NOT EXISTS market_snapshots(id INTEGER PRIMARY KEY AUTOINCREMENT,
        timestamp REAL,symbol TEXT,price REAL,imbalance REAL,signal TEXT,trend TEXT)""")
    c.execute("""CREATE TABLE IF NOT EXISTS trades(id INTEGER PRIMARY KEY AUTOINCREMENT,timestamp REAL,
        symbol TEXT,side TEXT,entry_price REAL,exit_price REAL,qty REAL,pnl REAL,exit_reason TEXT,
        entry_trend TEXT,status TEXT,exit_timestamp REAL,initial_tp REAL,initial_sl REAL,margin_used REAL,
        gross_pnl REAL,wall_price REAL,strategy TEXT,spread_pct REAL,atr_pct REAL,imbalance REAL,wall_age REAL,
        mtf5 TEXT,mtf15 TEXT,mfe REAL,mae REAL)""")
    c.execute("""CREATE TABLE IF NOT EXISTS session_stats(id INTEGER PRIMARY KEY CHECK(id=1),initial_balance REAL,
        current_balance REAL,total_trades INTEGER,winning_trades INTEGER,losing_trades INTEGER,
        total_pnl REAL,daily_pnl REAL,start_time REAL,last_updated REAL)""")
    # Persistent account checkpoint
    c.execute("""CREATE TABLE IF NOT EXISTS open_positions(key TEXT PRIMARY KEY,
        symbol TEXT, side TEXT, entry_price REAL, qty REAL, timestamp REAL, atr REAL,
        sl REAL, tp REAL, strategy TEXT, margin_used REAL, notional REAL,
        entry_commission REAL, wall_price REAL, wall_age REAL, entry_trend TEXT,
        time_stop REAL, highest REAL, mfe REAL, mae REAL, spread_pct REAL,
        atr_pct REAL, imbalance REAL, mtf5 TEXT, mtf15 TEXT)""")
    columns = {row[1] for row in c.execute("PRAGMA table_info(open_positions)")}
    if "initial_sl" not in columns:
        c.execute("ALTER TABLE open_positions ADD COLUMN initial_sl REAL")
    trade_columns = {r[1] for r in c.execute("PRAGMA table_info(trades)")}
    for name in ("mfe", "mae"):
        if name not in trade_columns:
            c.execute(f"ALTER TABLE trades ADD COLUMN {name} REAL")
    if "meta" not in columns:
        c.execute("ALTER TABLE open_positions ADD COLUMN meta TEXT")
    if "meta" not in trade_columns:
        c.execute("ALTER TABLE trades ADD COLUMN meta TEXT")
    c.execute("CREATE TABLE IF NOT EXISTS runtime(id INTEGER PRIMARY KEY,meta TEXT)")
    c.execute("CREATE INDEX IF NOT EXISTS trades_exit ON trades(exit_timestamp)")
    c.execute(
        "CREATE INDEX IF NOT EXISTS snapshots_time ON market_snapshots(timestamp)"
    )
    c.execute("SELECT COUNT(*) FROM session_stats")
    if c.fetchone()[0] == 0:
        c.execute(
            """INSERT INTO session_stats(id,initial_balance,current_balance,total_trades,winning_trades,
            losing_trades,total_pnl,daily_pnl,start_time,last_updated) VALUES(1,?,?,0,0,0,0,0,?,?)""",
            (
                CONFIG["virtual_balance"],
                CONFIG["virtual_balance"],
                time.time(),
                time.time(),
            ),
        )
    conn.commit()
    return conn, c


async def init_http_session():
    state.http_session = aiohttp.ClientSession(
        trust_env=True, timeout=aiohttp.ClientTimeout(total=10)
    )


async def close_http_session():
    if state.http_session:
        await state.http_session.close()


# fetch_json moved up to line 108 with REST observability


async def get_symbol_info(symbol):
    now = time.time()
    if symbol in state.sym_info and now - state.sym_info[symbol][0] < 3600:
        return state.sym_info[symbol][1]
    data = await fetch_json(
        f"{CONFIG['bybit_base_url']}/v5/market/instruments-info",
        {"category": "linear", "symbol": symbol},
        ep="info",
    )
    info = {}
    if data and data.get("result", {}).get("list"):
        it = data["result"]["list"][0]
        info = {
            "qty_step": float(it["lotSizeFilter"]["qtyStep"]),
            "min_qty": float(it["lotSizeFilter"]["minOrderQty"]),
            "tick": float(it["priceFilter"]["tickSize"]),
            "min_value": float(it["lotSizeFilter"].get("minNotionalValue", 0)),
        }
    if info:
        state.sym_info[symbol] = (now, info)
    return info


def round_qty(qty, info):
    step = info.get("qty_step", 0.0001)
    return round(math.floor(qty / step) * step, 10)


def round_tick(price, info):
    tick = info.get("tick", 0.000001)
    return round(round(price / tick) * tick, 12)


CANDLE_INTERVALS = ("1", "5", "15", "60", "240")


async def candle_topics(ws, op, symbols):
    topics = [f"kline.{tf}.{s}" for s in symbols for tf in CANDLE_INTERVALS]
    for i in range(0, len(topics), 20):
        await ws.send(json.dumps({"op": op, "args": topics[i : i + 20]}))


def confirmed_candle(topic, row, now):
    """Advance exactly one contiguous bar. REST bootstraps and repairs gaps."""
    try:
        _, tf, symbol = topic.split(".")
        key = symbol, tf
        cached = state.candle_cache.get(key)
        if (
            not cached
            or tf not in CANDLE_INTERVALS
            or symbol not in CONFIG["symbols"]
            or row["confirm"] is not True
            or str(row["interval"]) != tf
        ):
            return
        limit, expiry, bars = cached
        start = int(row["start"])
        width = int(tf) * 60000
        boundary = start + width
        if (
            start % width
            or start != int(bars[-1][0])
            or boundary != expiry * 1000
            or int(row["end"]) != boundary - 1
            or not boundary <= now * 1000 < boundary + width
        ):
            return
        values = [row[k] for k in ("open", "high", "low", "close", "volume")]
        o, h, low, c, volume = map(float, values)
        if not (
            math.isfinite(o + h + low + c + volume)
            and volume >= 0
            and 0 < low <= min(o, c) <= max(o, c) <= h
        ):
            return
        # Last row is only a clock sentinel, never passed to indicator calculations.
        updated = [*bars[:-1], [start, *values], [boundary]][-limit:]
        state.candle_cache[key] = (limit, (boundary + width) / 1000, updated)
        state.pacer.candle_ws += 1
        if tf == "60" and hasattr(state, "market"):
            if state.market.roll_hour(symbol, updated, boundary // 1000):
                state.pacer.hour_reuse += 1
    except (ValueError, KeyError, TypeError, OverflowError):
        log_warn_throttle("kline", "invalid", "Некорректная свеча WS, ожидаем REST")


async def get_klines(symbol, interval, limit):
    # Only closed bars are used. The forming bar is a boundary sentinel.
    key = symbol, interval
    cached = state.candle_cache.get(key)
    if cached and cached[0] == limit and cached[1] > time.time():
        return cached[2]
    if cached and hasattr(state, "market") and 0 <= time.time() - cached[1] < 2:
        # Give confirmed WS candles a chance to arrive before REST repair.
        await asyncio.sleep(max(0, cached[1] + 2 - time.time()))
        current = state.candle_cache.get(key)
        if current and current[0] == limit and current[1] > time.time():
            return current[2]
    if hasattr(state, "pacer"):
        state.pacer.candle_rest += 1
    data = await fetch_json(
        f"{CONFIG['bybit_base_url']}/v5/market/kline",
        {"category": "linear", "symbol": symbol, "interval": interval, "limit": limit},
        ep="kline",
    )
    if not data:
        return []
    kl = list(reversed(data["result"]["list"]))
    # The breakout detector needs the current forming bar as a sentinel.
    if (
        not kl
        or not 0 <= time.time() - float(kl[-1][0]) / 1000 < int(interval) * 60
        or any(
            int(a[0]) + int(interval) * 60000 != int(b[0]) for a, b in zip(kl, kl[1:])
        )
    ):
        rest_fail(f"stale candle {symbol} {interval}")
        return []
    if len(kl) >= 50:
        expiry = int(kl[-1][0]) / 1000 + int(interval) * 60
        state.candle_cache[key] = (limit, expiry, kl)
    return kl


def calc_atr(kl, period=14):
    if not kl or len(kl) < period + 1:
        return 0
    tr = []
    for i in range(1, len(kl)):
        h, l, pc = float(kl[i][2]), float(kl[i][3]), float(kl[i - 1][4])
        tr.append(max(h - l, abs(h - pc), abs(l - pc)))
    return sum(tr[-period:]) / period


def ema_trend(closes, period=20, band=0.001):
    if not closes:
        return "UNKNOWN"
    e = closes[0]
    for c in closes[1:]:
        e = (c - e) * (2 / (period + 1)) + e
    return (
        "BULLISH"
        if closes[-1] > e * (1 + band)
        else "BEARISH"
        if closes[-1] < e * (1 - band)
        else "FLAT"
    )


def horizon(fifteen, hour):
    """Use completed candles on the signal timeframe for both entries and exits."""
    channel = None
    if len(hour) >= 25:
        hi = max(float(k[2]) for k in hour[-25:-1])
        lo = min(float(k[3]) for k in hour[-25:-1])
        last = float(hour[-1][4])
        if last > hi:
            channel = ("Buy", hi)
        elif last < lo:
            channel = ("Sell", lo)
    return dict(
        channel=channel,
        atr15=calc_atr(fifteen, CONFIG["atr_period"]),
        atr60=calc_atr(hour, CONFIG["atr_period"]),
    )


def strategy_atr(frame, strategy):
    if strategy in ("TREND", "SWING"):
        return frame["atr60"]
    if strategy in ("BREAKOUT", "PULLBACK", "MEAN_REVERSION"):
        return frame["atr15"]
    return frame["sr"]["atr"]


def publish_frame(symbol, info, bars, now=None):
    if symbol not in CONFIG["symbols"] or not info or not bars.get("1"):
        return
    kl = bars["1"][:-1]
    if len(kl) < max(CONFIG["atr_period"] + 1, CONFIG["ema_period"]):
        return
    closes = [float(k[4]) for k in kl]
    atr = calc_atr(kl, CONFIG["atr_period"])
    atr_pct = atr / closes[-1]
    sr = dict(
        atr=atr,
        atr_pct=atr_pct,
        closes=closes,
        min_atr_pct_abs=get_param(symbol, "min_atr_pct_abs"),
    )
    state.support_resistance[symbol] = sr
    history = state.atr_hist.setdefault(symbol, [])
    if (
        history
        and state.frames.get(symbol, {}).get("minute") == int(kl[-1][0]) // 60000
    ):
        history.pop()
    history.append(atr_pct)
    del history[:-288]
    mtf = {
        tf: ema_trend(
            [float(k[4]) for k in bars.get(tf, [])[:-1]], CONFIG["ema_period"]
        )
        for tf in CONFIG["mtf_timeframes"]
    }
    bo = analyzer.breakout_state(
        bars.get("15"),
        CONFIG["breakout_max_range_pct"],
        CONFIG["breakout_lookback"],
        CONFIG["breakout_volume_mult"],
    )
    reg = analyzer.regime(state, symbol)
    hour = bars.get("60", [])[:-1]
    context = horizon(bars.get("15", [])[:-1], hour)
    reg.update(research.features(bars.get("15", [])[:-1]))
    if hasattr(state, "league"):
        reg["regime"] = state.league.regimes.get(symbol, {}).get("regime", "uncertain")
    reg["channel"] = context["channel"]
    reg["atr15_pct"] = context["atr15"] / closes[-1]
    reg["atr60_pct"] = context["atr60"] / closes[-1]
    if now is None:
        adapter.adapter.evaluate(symbol, reg, bo)
    zone = None
    if len(hour) >= max(CONFIG["atr_period"] + 1, 50):
        zone = (
            min(float(k[3]) for k in hour[-50:]),
            max(float(k[2]) for k in hour[-50:]),
            ema_trend([float(k[4]) for k in hour], CONFIG["ema_period"]),
            calc_atr(hour, CONFIG["atr_period"]),
        )
    state.frames[symbol] = dict(
        **context,
        zone=zone,
        ts=time.time() if now is None else now,
        sr=sr,
        mtf=mtf,
        minute=int(kl[-1][0]) // 60000,
        trends={
            tf: ema_trend(
                [float(k[4]) for k in bars.get(tf, [])[:-1]], CONFIG["ema_period"]
            )
            for tf in ("1", "5", "15", "60", "240")
        },
        bo=bo,
        reg=reg,
        info=info,
        trend=ema_trend(closes, CONFIG["ema_period"]),
        hour=bars.get("60", [])[:-1],
    )


async def refresh_symbol(symbol):
    periods = sorted(set(CONFIG["mtf_timeframes"]) | set(CANDLE_INTERVALS))
    limit = max(
        102,
        CONFIG["breakout_lookback"] + 2,
        CONFIG["atr_period"] + 2,
        CONFIG["ema_period"] + 1,
    )
    info = await get_symbol_info(symbol)
    if not info:
        return
    bars = await asyncio.gather(*(get_klines(symbol, tf, limit) for tf in periods))
    now = time.time()
    if all(
        len(group) >= 50 and now < int(group[-1][0]) / 1000 + int(tf) * 60
        for tf, group in zip(periods, bars)
    ):
        publish_frame(symbol, info, dict(zip(periods, bars)))


async def refresh_frames():
    while True:

        async def refresh(symbol):
            try:
                await refresh_symbol(symbol)
            except Exception:
                logger.exception("REST %s", symbol)

        batch = list(CONFIG["symbols"])
        for i in range(0, len(batch), 4):
            await asyncio.gather(*(refresh(s) for s in batch[i : i + 4]))
        await asyncio.sleep(15)


async def demo_feed():
    """Accelerated synthetic quotes in an isolated account, never a market fallback."""
    step = state.demo_step
    while True:
        state.demo_step = step
        for symbol in CONFIG["symbols"]:
            i = sum(map(ord, symbol)) % 7

            def price(j):
                return (100 + i * 25) * (1 + 0.022 * math.sin(j / 20 + i))

            mid = price(step)
            if step % 5 == 0 or symbol not in state.frames:
                bars = [
                    [
                        j,
                        price(j - 1),
                        price(j) * 1.0012,
                        price(j) * 0.9988,
                        price(j),
                        10,
                    ]
                    for j in range(step - 210, step + 1)
                ]
                frames = {tf: bars for tf in ["1", "15", *CONFIG["mtf_timeframes"]]}
                frames["60"] = [
                    [
                        j,
                        price(j - 3),
                        max(price(j - 3), price(j)) * 1.0003,
                        min(price(j - 3), price(j)) * 0.9997,
                        price(j),
                        30,
                    ]
                    for j in range(step - 630, step + 1, 3)
                ]
                publish_frame(
                    symbol,
                    dict(tick=0.001, qty_step=0.001, min_qty=0.001, min_value=5),
                    frames,
                )
            await process_bybit_message(
                dict(
                    topic="orderbook.50." + symbol,
                    type="snapshot",
                    data={
                        "b": [[round(mid * 0.9999, 3), 20]],
                        "a": [[round(mid * 1.0001, 3), 20]],
                    },
                )
            )
            state.last_prices[symbol] = mid
        step += 1
        await asyncio.sleep(0.5)


class WallTracker:
    def __init__(self):
        self.walls = {s: {} for s in CONFIG["symbols"]}

    def _scan(self, symbol, side, levels, mult):
        if not levels:
            return {}
        base = median(list(levels.values()))
        return {
            f"{side}_{p}": {"side": side, "price": p, "volume": v}
            for p, v in levels.items()
            if base > 0 and v > base * mult
        }

    def update(self, symbol, ob):
        now = time.time()
        mult = get_param(symbol, "wall_volume_multiplier")
        cur = {}
        cur.update(self._scan(symbol, "ask", ob["asks"], mult))
        cur.update(self._scan(symbol, "bid", ob["bids"], mult))
        st = self.walls[symbol]
        for k, w in cur.items():
            if k in st:
                st[k].update(volume=w["volume"], last_seen=now)
                st[k]["age"] = now - st[k]["first_seen"]
                st[k]["persistence"] = st[k].get("persistence", 0) + 1
            else:
                w.update(first_seen=now, last_seen=now, age=0, persistence=1)
                st[k] = w
        for k in list(st):
            if k not in cur and now - st[k]["last_seen"] > 1.0:
                del st[k]

    def valid(self, symbol):
        return [
            w
            for w in self.walls[symbol].values()
            if w["age"] >= get_param(symbol, "wall_min_age_seconds")
            and w.get("persistence", 0) >= get_param(symbol, "wall_persistence_check")
        ]


wall_tracker = WallTracker()


class PendingOrder:
    def __init__(
        self,
        oid,
        symbol,
        side,
        price,
        qty,
        reason,
        margin,
        commission,
        notional,
        sl,
        tp,
        strategy,
        wall=None,
        grid_level=0,
        time_stop=None,
    ):
        self.order_id = oid
        self.symbol = symbol
        self.side = side
        self.price = price
        self.qty = qty
        self.reason = reason
        self.margin = margin
        self.commission = commission
        self.notional = notional
        self.sl = sl
        self.tp = tp
        self.strategy = strategy
        self.wall = wall
        self.grid_level = grid_level
        self.time_stop = time_stop
        self.created_at = time.time()

    def to_dict(self):
        now = time.time()
        quote = None
        if fresh_book(self.symbol, now):
            book = state.orderbooks[self.symbol]
            quote = min(book["asks"]) if self.side == "Buy" else max(book["bids"])
        return {
            "order_id": self.order_id,
            "symbol": self.symbol,
            "side": self.side,
            "price": round_price(self.price),
            "qty": self.qty,
            "reason": self.reason,
            "age_sec": round(now - self.created_at, 1),
            "current_price": quote,
            "margin": round(self.margin, 2),
            "tp_price": round_price(self.tp),
            "sl_price": round_price(self.sl),
            "strategy": self.strategy,
            "grid_level": self.grid_level,
        }


class PaperTradingEngine:
    def __init__(self, b):
        self.balance = b

    def place_limit_order(self, symbol, side, qty, price, leverage=None):
        notional = qty * price
        commission = notional * CONFIG["commission_maker"]
        margin = notional / (leverage or CONFIG["leverage"])
        if self.balance < margin + commission:
            return None
        self.balance -= margin + commission
        return {"notional": notional, "commission": commission, "margin": margin}

    def place_market_order(self, symbol, side, qty, price, leverage=None):
        notional = qty * price
        commission = notional * CONFIG["commission_taker"]
        margin = notional / (leverage or CONFIG["leverage"])
        if self.balance < margin + commission:
            return None
        self.balance -= margin + commission
        return {"notional": notional, "commission": commission, "margin": margin}

    def cancel_order(self, margin, commission):
        self.balance += margin + commission

    def close_position(
        self, side, entry, qty, price, margin, entry_commission, is_maker
    ):
        rate = CONFIG["commission_maker"] if is_maker else CONFIG["commission_taker"]
        exit_commission = qty * price * rate
        gross = (price - entry) * qty if side == "Buy" else (entry - price) * qty
        net = gross - entry_commission - exit_commission
        self.balance += margin + gross - exit_commission
        return net, gross, exit_commission


paper_engine = PaperTradingEngine(CONFIG["virtual_balance"])


def compute_size(symbol, entry, sl_distance, rm, account=None):
    """Risk budget includes both fees and adverse execution at the stop."""
    paper_engine = engine_for(account)
    balance = paper_engine.balance
    if min(entry, sl_distance, rm, balance) <= 0:
        return 0.0
    notional = min(
        balance * get_param(symbol, "margin_pct") * rm * CONFIG["leverage"],
        CONFIG["max_notional"],
        CONFIG["max_total_notional"] - total_notional(account=account),
    )
    slip = CONFIG["slippage_bps"] / 10000
    rate = max(CONFIG["commission_taker"], CONFIG["commission_maker"])
    loss = (
        sl_distance + entry * rate + (entry + sl_distance) * (slip + (1 + slip) * rate)
    )
    risk = balance * get_param(symbol, "max_risk_pct") * min(1, rm)
    return max(0, min(notional / entry, risk / loss))


def market_price(price, side):
    return price * (1 + (1 if side == "Buy" else -1) * CONFIG["slippage_bps"] / 10000)


async def public(endpoint, **params):
    data = await fetch_json(
        f"{CONFIG['bybit_base_url']}/v5/market/{endpoint}",
        {"category": "linear", **params},
        ep=endpoint,
    )
    if not data:
        raise OSError(endpoint + " unavailable")
    return data["result"]


async def rotate_pairs(symbols):
    kept = {p["symbol"] for p in state.open_positions.values()}
    for po in list(state.pending_orders):
        if po.symbol not in symbols:
            cancel(po)
    selected = list(symbols) + sorted(kept - set(symbols))
    if selected != CONFIG["symbols"]:
        await apply_symbols({"symbols": selected}, automatic=True)


async def apply_symbols(changes, automatic=False):
    if getattr(state, "auto_pairs", False) and not automatic:
        if set(changes["symbols"]) != set(state.orderbooks):
            raise HTTPException(409, "Включён автоматический отбор пар")
        changes = dict(
            changes, symbols=state.market.universe.get("symbols") or changes["symbols"]
        )
        config_api.commit_config({k: v for k, v in changes.items() if k != "symbols"})
        return
    old = set(state.orderbooks)
    new = set(changes["symbols"])
    if hasattr(state, "league") and automatic:
        new.update(state.league.held())
        changes["symbols"] = list(dict.fromkeys([*changes["symbols"], *sorted(new)]))
    if any(
        has_position_for_symbol(x) or any(p.symbol == x for p in state.pending_orders)
        for x in old - new
    ):
        raise HTTPException(
            409, "Сначала закройте позиции и отмените заявки удаляемой пары"
        )
    if automatic:
        CONFIG.update(changes)
    else:
        config_api.commit_config(changes)
    if old - new and hasattr(state, "grid"):
        state.grid.retire(old - new, time.time())
    if old - new and hasattr(state, "pilot"):
        state.pilot.retire(old - new, time.time())
    if old - new and hasattr(state, "v16"):
        state.v16.retire(old - new, time.time())
    for x in new ^ old:
        state.frames.pop(x, None)
        state.last_book.pop(x, None)
    for x in new - old:
        state.orderbooks[x] = {"bids": {}, "asks": {}}
        state.last_prices[x] = 0.0
        state.last_update_time[x] = 0.0
        state.cooldown_until.setdefault(x, 0.0)
        state.support_resistance.setdefault(x, {})
        state.atr_hist.setdefault(x, [])
        state.tick_total[x] = 0
        state.tick_walls[x] = 0
        wall_tracker.walls.setdefault(x, {})
        logger.info(f"➕ Пара добавлена: {x}")
    for x in old - new:
        for key in list(state.candle_cache):
            if key[0] == x:
                del state.candle_cache[key]
        if hasattr(state, "lab"):
            state.lab.retire(x)
            for cache in [
                state.market.flow,
                state.market.metrics,
                state.market.returns,
                state.market.errors,
            ]:
                cache.pop(x, None)
        for d in (
            state.orderbooks,
            state.last_prices,
            state.last_update_time,
            state.support_resistance,
            state.atr_hist,
            state.tick_total,
            state.tick_walls,
            wall_tracker.walls,
        ):
            d.pop(x, None)
        logger.info(f"➖ Пара удалена: {x}")
    if state.bybit_ws:
        try:
            add = [f"orderbook.50.{x}" for x in new - old] + [
                f"publicTrade.{x}" for x in new - old
            ]
            rem = [f"orderbook.50.{x}" for x in old - new] + [
                f"publicTrade.{x}" for x in old - new
            ]
            if add:
                await state.bybit_ws.send(json.dumps({"op": "subscribe", "args": add}))
            if rem:
                await state.bybit_ws.send(
                    json.dumps({"op": "unsubscribe", "args": rem})
                )
            await candle_topics(state.bybit_ws, "unsubscribe", old - new)
            await candle_topics(state.bybit_ws, "subscribe", new - old)
        except Exception as e:
            logger.error(f"WS resubscribe: {e}")


config_api.symbols_hook = apply_symbols


def daily_trade_limit(account):
    """Control, candidate and training shadows always use the signed ceiling."""
    override = -1
    if account is main_account() and hasattr(account, "league"):
        override = CONFIG["main_daily_trade_limit"]
    elif getattr(account, "research_only", False):
        override = CONFIG["research_daily_trade_limit"]
    return override if override >= 0 else CONFIG["max_daily_trades"]


def settings_changed(previous=None):
    overrides = {"main_daily_trade_limit": "main", "research_daily_trade_limit": "research"}
    if previous:
        for key in previous.keys() & overrides.keys():
            if not hasattr(state, "league"):
                continue
            role = overrides[key]
            account = state if role == "main" else state.league.books[role]
            state.league.event(
                role,
                "policy",
                reason=key,
                body=dict(
                    previous=previous[key],
                    override=CONFIG[key],
                    effective=daily_trade_limit(account),
                    daily_trades=account.daily_trades,
                ),
            )
        if previous.keys() <= overrides.keys():
            # The next tick checks pending orders against the new ceiling.
            return
    if hasattr(state, "lab"):
        signature = validation.signature(CONFIG, not state.auto_pairs)
        if state.lab.signature != signature:
            state.lab.signature = signature
            state.lab.approved.clear()
            state.lab.reports = []
        state.lab.ranks.clear()
        state.lab.last.clear()
    adapter.adapter.invalidate()
    for po in list(state.pending_orders):
        cancel(po)
    for symbol, frame in state.frames.items():
        if symbol in CONFIG["symbols"]:
            frame["reg"]["min_atr_pct_abs"] = CONFIG["min_atr_pct_abs"]
            adapter.adapter.evaluate(symbol, frame["reg"], frame["bo"])


config_api._state["on_change"] = settings_changed


def finalize_close(key, pos, px, reason, is_maker=False, now=None, account=None):
    state = account if account is not None else main_account()
    paper_engine = engine_for(account)
    if now is None:
        now = time.time()
    trigger = px
    px = market_price(px, "Sell" if pos["side"] == "Buy" else "Buy")
    net, gross, exit_comm = paper_engine.close_position(
        pos["side"],
        pos["entry_price"],
        pos["qty"],
        px,
        pos["margin_used"],
        pos["entry_commission"],
        is_maker,
    )
    meta = pos.get("meta", {})
    funding = meta.get("funding", 0)
    net -= funding
    paper_engine.balance -= funding
    meta["net_r"] = net / meta["risk"] if meta.get("risk") else None
    if reason in ("STOP_LOSS", "TRAILING_STOP", "BREAKEVEN_STOP"):
        meta["stop_execution"] = dict(
            ts=now,
            trigger=trigger,
            stop=pos["sl"],
            fill=px,
            rule=meta.get("stop_rule", reason),
        )
    if hasattr(state, "study") and getattr(state, "shadow", False):
        state.study.capture(
            "closed",
            pos,
            now,
            net,
            commission=exit_comm,
            px=px,
            reason=reason,
            valid=not state.invalid,
        )
    state.stats["total_pnl"] += net
    state.stats["daily_pnl"] += net
    state.stats["total_trades"] += 1
    state.daily_trades += 1
    state.daily_commission += exit_comm
    if gross > 0 and net <= 0:
        state.breakeven_trades += 1
    if net > 0:
        state.stats["winning_trades"] += 1
    else:
        state.stats["losing_trades"] += 1
        state.cooldown_until[pos["symbol"]] = now + get_param(
            pos["symbol"], "loss_cooldown_seconds"
        )
    if pos["strategy"] == "TREND":
        state.cooldown_until[pos["symbol"]] = max(
            state.cooldown_until.get(pos["symbol"], 0), (int(now // 3600) + 1) * 3600
        )
    if pos["strategy"] == "BREAKOUT":
        state.cooldown_until[pos["symbol"]] = max(
            state.cooldown_until.get(pos["symbol"], 0),
            now + get_param(pos["symbol"], "breakout_cooldown_seconds"),
        )
    state.sync_balance()
    if hasattr(state, "league"):
        # Freeze the v15.0 shadow stop label consumed by CatBoost. The exit
        # study and new trade cards record the precise rule independently.
        label = reason
        if getattr(state, "shadow", False) and "stop_execution" in meta:
            favorable = (trigger - pos["entry_price"]) * (
                1 if pos["side"] == "Buy" else -1
            ) > 0
            label = "TRAILING_STOP" if favorable else "STOP_LOSS"
        state.league.settle(state, pos, net, px, exit_comm, label, now)
    if hasattr(state, "book_id"):
        del state.open_positions[key]
        return
    state.db_cursor.execute(
        """INSERT INTO trades(timestamp,symbol,side,entry_price,exit_price,qty,pnl,exit_reason,
        entry_trend,status,exit_timestamp,initial_tp,initial_sl,margin_used,gross_pnl,wall_price,strategy,
        spread_pct,atr_pct,imbalance,wall_age,mtf5,mtf15,mfe,mae,meta) VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
        (
            pos["timestamp"],
            pos["symbol"],
            pos["side"],
            pos["entry_price"],
            px,
            pos["qty"],
            net,
            reason,
            pos.get("entry_trend", ""),
            "closed",
            now,
            pos["tp"],
            pos.get("initial_sl", pos["sl"]),
            pos["margin_used"],
            gross,
            pos.get("wall_price", 0),
            pos["strategy"],
            pos.get("spread_pct", 0),
            pos.get("atr_pct", 0),
            pos.get("imbalance", 0),
            pos.get("wall_age", 0),
            pos.get("mtf5", ""),
            pos.get("mtf15", ""),
            pos.get("mfe", 0),
            pos.get("mae", 0),
            json.dumps(meta),
        ),
    )
    del state.open_positions[key]
    state.save_stats()
    logger.info(
        f"📈 #{state.stats['total_trades']} {pos['symbol']} {pos['strategy']} {reason} Net ${net:+.2f} | Баланс ${paper_engine.balance:.2f}"
    )


def save_open_positions():
    """Write all positions in the transaction containing balance and trades."""
    if not state.db_conn:
        return
    cur = state.db_conn.cursor()
    cur.execute("DELETE FROM open_positions")
    for key, pos in state.open_positions.items():
        cur.execute(
            """INSERT INTO open_positions(key, symbol, side, entry_price, qty,
            timestamp, atr, sl, tp, strategy, margin_used, notional, entry_commission,
            wall_price, wall_age, entry_trend, time_stop, highest, mfe, mae,
            spread_pct, atr_pct, imbalance, mtf5, mtf15, initial_sl, meta)
            VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)""",
            (
                key,
                pos["symbol"],
                pos["side"],
                pos["entry_price"],
                pos["qty"],
                pos["timestamp"],
                pos["atr"],
                pos["sl"],
                pos["tp"],
                pos["strategy"],
                pos["margin_used"],
                pos["notional"],
                pos.get("entry_commission", 0),
                pos.get("wall_price", 0),
                pos.get("wall_age", 0),
                pos.get("entry_trend", ""),
                pos.get("time_stop", 0),
                pos.get("highest", 0),
                pos.get("mfe", 0),
                pos.get("mae", 0),
                pos.get("spread_pct", 0),
                pos.get("atr_pct", 0),
                pos.get("imbalance", 0),
                pos.get("mtf5", ""),
                pos.get("mtf15", ""),
                pos.get("initial_sl", pos["sl"]),
                json.dumps(pos.get("meta", {})),
            ),
        )


def restore_open_positions():
    """Restore after loading stats, which initializes the positions dictionary."""
    if not state.db_conn:
        return
    cur = state.db_conn.cursor()
    cur.execute("SELECT * FROM open_positions")
    for row in cur.fetchall():
        key = row[0]
        state.open_positions[key] = {
            "symbol": row[1],
            "side": row[2],
            "entry_price": row[3],
            "qty": row[4],
            "timestamp": row[5],
            "atr": row[6],
            "sl": row[7],
            "tp": row[8],
            "strategy": row[9],
            "margin_used": row[10],
            "notional": row[11],
            "entry_commission": row[12],
            "wall_price": row[13],
            "wall_age": row[14],
            "entry_trend": row[15],
            "time_stop": row[16],
            "highest": row[17],
            "mfe": row[18],
            "mae": row[19],
            "spread_pct": row[20],
            "atr_pct": row[21],
            "imbalance": row[22],
            "mtf5": row[23],
            "mtf15": row[24],
            "initial_sl": row[25] or row[7],
            "meta": json.loads(row[26] or "{}"),
        }
    logger.info(f"✅ Восстановлено {len(state.open_positions)} позиций")


def restore_account():
    state.load_stats()
    paper_engine.balance = state.stats["virtual_balance"]
    restore_open_positions()
    row = state.db_cursor.execute("SELECT meta FROM runtime WHERE id=1").fetchone()
    if row:
        meta = json.loads(row[0])
        state.guard = meta.get("guard", {})
        state.demo_step = meta.get("demo_step", 0)
        state.session_paused = meta["paused"]
        state.cooldown_until.update(meta["cooldown"])
        if meta["day"] == str(state.current_trading_day):
            state.daily_trades = meta["trades"]
            state.daily_commission = meta["commission"]
        else:
            state.stats["daily_pnl"] = 0
            state.guard.pop("day_open", None)
            state.guard.pop("daily", None)
    state.is_trading = CONFIG["autostart"] and not state.session_paused


def credential(root):
    path = root / ".panel-password"
    if not path.exists():
        with os.fdopen(
            os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w"
        ) as f:
            f.write(secrets.token_urlsafe(24) + "\n")
    secret = path.read_text().strip()
    if not secret:
        raise RuntimeError("Empty panel password")
    return "Basic " + base64.b64encode(("admin:" + secret).encode()).decode()


def authorized(headers):
    return secrets.compare_digest(
        headers.get("authorization", "").encode(), state.auth.encode()
    )


@asynccontextmanager
async def lifespan(app):
    global state
    state = BotState()
    state.db_conn, state.db_cursor = init_db()
    state.store = storage.Store(DATA)
    state.auth = credential(DATA)
    state.start_time = time.time()
    restore_account()
    adapter.adapter.start(state, CONFIG, get_param, config_api)
    if FEED == "bybit":
        await init_http_session()
        state.auto_pairs = os.getenv("BOT_UNIVERSE", "auto") == "auto"
        state.market = market.Market(DATA, state.store)
        state.lab = research.Lab(state.db_conn, state.market)
        state.lab.signature = validation.signature(CONFIG, not state.auto_pairs)
        if not state.auto_pairs:
            state.market.manual = True
        await rotate_pairs(CONFIG["symbols"])
        state.league = adaptive.League(sys.modules[__name__], state, time.time())
        state.capital_only = True
        state.study = exit_study.Observer(state.league)
        state.grid = grid_study.Observer(state.league)
        state.pilot = pilot.Observer(state.league)
        state.v16 = study16.Observer(state.league)
        feeds = [
            bybit_ws_handler(),
            refresh_frames(),
            state.market.poll(public, lambda: CONFIG["symbols"]),
            state.market.writer(),
            learning.run(state.lab),
            fast_learning.run(state.pilot),
            horizons16.run(state.v16),
            validation.run(state.lab, CONFIG),
        ]
        if state.auto_pairs:
            feeds.append(state.market.schedule(public, rotate_pairs))
    else:
        feeds = [demo_feed()]
    tasks = [
        asyncio.create_task(task)
        for task in [analysis_loop(), state.store.run(), *feeds]
    ]
    state.tasks = tasks
    try:
        yield
    finally:
        for task in tasks:
            task.cancel()
        await asyncio.gather(*tasks, return_exceptions=True)
        # Main pending orders are never restored. Record their terminal event
        # while the old journal and reserved paper balance are still available.
        for po in list(state.pending_orders):
            po.meta["cancel_reason"] = "перезапуск"
            cancel(po)
        state.save_stats()
        if hasattr(state, "league"):
            state.league.close()
            if hasattr(state, "study"):
                state.study.close()
            if hasattr(state, "grid"):
                state.grid.close()
            if hasattr(state, "pilot"):
                state.pilot.close()
            if hasattr(state, "v16"):
                state.v16.close()
        await close_http_session()
        state.db_conn.close()


app = FastAPI(title=f"Bybit Scalper {VERSION}", lifespan=lifespan)
app.include_router(config_api.router)


def same_origin(headers):
    origin = headers.get("origin")
    return not origin or urlsplit(origin).netloc == headers.get("host")


@app.middleware("http")
async def protect_controls(request: Request, call_next):
    if request.url.path != "/healthz" and not authorized(request.headers):
        return JSONResponse(
            {"detail": "Войдите в панель"},
            status_code=401,
            headers={"WWW-Authenticate": 'Basic realm="Paper Trader"'},
        )
    if request.method != "GET" and not same_origin(request.headers):
        return JSONResponse({"detail": "Origin rejected"}, status_code=403)
    response = await call_next(request)
    response.headers["X-Frame-Options"] = "DENY"
    response.headers["Cache-Control"] = "no-store"
    return response


@app.get("/healthz")
async def health():
    if (
        any(t.done() for t in state.tasks)
        or time.time() - (state.last_tick or state.start_time) > 10
    ):
        raise HTTPException(503, "engine stopped")
    return {"ok": True, "feed": FEED, "paper": True}


@app.get("/", response_class=HTMLResponse)
async def web_ui_route():
    return WEB_PAGE


@app.post("/api/trading/start")
async def api_start():
    if getattr(state, "restoring", False) or (DATA / "restore.json").exists():
        raise HTTPException(409, "Нужен перезапуск")
    if state.guard.get("halted"):
        raise HTTPException(409, "Нужно подтвердить сброс стопа просадки")
    state.session_paused = False
    state.is_trading = True
    state.save_stats()
    return {"ok": True}


def cancel(po, account=None):
    state = account if account is not None else main_account()
    paper_engine = engine_for(account)
    if hasattr(state, "league"):
        state.league.order(state, po, "cancel")
    paper_engine.cancel_order(po.margin, po.commission)
    state.pending_orders.remove(po)
    state.sync_balance()


@app.post("/api/trading/stop")
async def api_stop():
    state.session_paused = True
    state.is_trading = False
    for po in list(state.pending_orders):
        cancel(po)
    state.save_stats()
    return {"ok": True}


@app.post("/api/close/{key}")
async def api_close(key: str):
    pos = state.open_positions.get(key)
    if not pos:
        return {"ok": False, "error": "no position"}
    ob = state.orderbooks.get(pos["symbol"], {})
    if not fresh_book(pos["symbol"], time.time()):
        return {"ok": False, "error": "нет свежих котировок"}
    px = max(ob["bids"]) if pos["side"] == "Buy" else min(ob["asks"])
    finalize_close(key, pos, px, "MANUAL_CLOSE")
    return {"ok": True}


@app.post("/api/close_all")
async def api_close_all():
    n = 0
    for key in list(state.open_positions.keys()):
        r = await api_close(key)
        if r["ok"]:
            n += 1
    return {
        "ok": not state.open_positions,
        "closed": n,
        "remaining": len(state.open_positions),
    }


@app.post("/api/cancel_pending/{oid}")
async def api_cancel(oid: int):
    for po in list(state.pending_orders):
        if po.order_id == oid:
            cancel(po)
            return {"ok": True}
    return {"ok": False}


@app.post("/api/reset")
async def api_reset():
    if state.guard.get("halted"):
        raise HTTPException(409, "Сначала подтвердите возобновление после просадки")
    if state.open_positions:
        raise HTTPException(409, "Закройте позиции")
    if getattr(state, "restoring", False):
        raise HTTPException(409, "Нужен перезапуск")
    await api_stop()
    storage.archive(state.db_conn, time.time() + 1)
    with state.db_conn:
        for t in ["market_snapshots", "open_positions", "runtime"]:
            state.db_cursor.execute(f"DELETE FROM {t}")
        state.db_cursor.execute(
            """UPDATE session_stats SET initial_balance=?,current_balance=?,total_trades=0,winning_trades=0,
            losing_trades=0,total_pnl=0,daily_pnl=0,start_time=?""",
            (CONFIG["virtual_balance"], CONFIG["virtual_balance"], time.time()),
        )
        state.load_stats()
        paper_engine.balance = state.stats["virtual_balance"]
        state.guard = {}
        state.daily_commission = state.daily_trades = 0
        state.cooldown_until.clear()
        state.saved = None
        state.save_stats()
    adapter.adapter.invalidate()
    return {"ok": True}


@app.get("/api/pairs")
async def api_pairs():
    out = {}
    for s in CONFIG["symbols"]:
        sr = state.support_resistance.get(s, {})
        reg = analyzer.regime(state, s)
        rec, reason = analyzer.recommend(reg)
        if hasattr(state, "lab"):
            d = adapter.adapter.last_decision.get(s, {})
            rec, reason = d.get("strategy", "OFF"), d.get("reason", "сбор наблюдений")
            reg = state.frames.get(s, {}).get("reg", reg)
        ov = CONFIG.get("pair_overrides", {}).get(s, {})
        eff_rm = eff_risk_mult(s, active_strategy(s))
        # fee_positive: True если ATR > fee_floor (пара может торговаться в плюс)
        fee_floor = CONFIG.get("min_atr_pct_abs", 0.0016)
        atr_pct = sr.get("atr_pct", 0)
        fee_positive = atr_pct >= fee_floor
        out[s] = {
            "set": get_param(s, "strategy") or "AUTO",
            "active": active_strategy(s),
            "rec": rec,
            "rec_reason": reason,
            "regime": reg,
            "overrides": ov,
            "eff_risk": eff_rm,
            "fee_positive": fee_positive,
            "atr": sr.get("atr", 0),
            "atr_pct": atr_pct,
        }
    return out


@app.post("/api/pairs/{symbol}")
async def api_pair_set(symbol: str, payload: dict):
    if symbol not in CONFIG["symbols"]:
        raise HTTPException(404, "Unknown symbol")
    pairs = CONFIG["pair_overrides"]
    ov = {**pairs.get(symbol, {}), **config_api.validate(payload, pair=True)}
    config_api.commit_config({"pair_overrides": {**pairs, symbol: ov}})
    adapter.adapter.record_settings(f"Пара {symbol}")
    return {"ok": True}


@app.post("/api/adapter/mode/{symbol}/{mode}")
@app.post("/api/adapter/mode/{symbol}")
async def api_adapter_mode(symbol: str, mode: str):
    return await api_pair_set(symbol, {"adapter_mode": mode})


@app.post("/api/config_rollback/{version}")
async def rollback(version: int):
    row = adapter.adapter.kn_conn.execute(
        "SELECT overrides FROM config_versions WHERE version=?", (version,)
    ).fetchone()
    if not row:
        raise HTTPException(404, "Версия не найдена")
    config_api.commit_config(
        {"pair_overrides": config_api.validated_pairs(json.loads(row[0]))}
    )
    adapter.adapter.record_settings(f"Откат пар к v{version}")
    return {"ok": True}


@app.get("/api/adapter")
async def api_adapter():
    return adapter.adapter.public_state()


@app.get("/api/diag")
async def api_diag():
    """Авто-диагностика: причина простоя для каждой пары."""
    return {
        "diag": [
            dict(
                symbol=s,
                strategy=active_strategy(s),
                risk_mult=eff_risk_mult(s, active_strategy(s)),
                reason=state.last_book.get(s, {}).get("status", "нет котировок"),
            )
            for s in CONFIG["symbols"]
        ]
    }


@app.get("/api/analytics")
async def api_analytics():
    pairs = {}
    for s in CONFIG["symbols"]:
        rows = analyzer.get_rows(state.db_conn, s, 72)
        m = analyzer.trade_metrics(rows)
        perf = analyzer.perf_by_strategy(rows)
        scores = analyzer.strategy_scores(rows)
        hours = analyzer.hour_stats(rows)
        reg = analyzer.regime(state, s)
        rec, reason = analyzer.recommend(reg)
        if hasattr(state, "lab"):
            d = adapter.adapter.last_decision.get(s, {})
            rec, reason = d.get("strategy", "OFF"), d.get("reason", "сбор наблюдений")
            reg = state.frames.get(s, {}).get("reg", reg)
        bo = state.frames.get(s, {}).get("bo", {"active": False})
        qs = analyzer.quality_score(rows) if len(rows) >= 5 else 0.0
        pairs[s] = {
            "metrics": m,
            "perf": perf,
            "scores": scores,
            "quality_score": qs,
            "hours": hours,
            "regime": reg,
            "recommendation": rec,
            "rec_reason": reason,
            "breakout": bo,
            "progress": min(
                100, int(100 * m.get("n", 0) / max(1, get_param(s, "min_sample")))
            ),
            "set": get_param(s, "strategy") or "AUTO",
            "active_strat": active_strategy(s),
        }
    cur = state.db_cursor
    cur.execute(
        "SELECT day,sum(net) FROM (SELECT date(exit_timestamp,'unixepoch') day,pnl net FROM trades UNION ALL SELECT day,net FROM daily_archive) GROUP BY day ORDER BY day DESC LIMIT 14"
    )
    daily = [{"date": r[0], "net": round(r[1], 2)} for r in cur.fetchall()]
    return {
        "account": {
            "balance": round(state.stats["virtual_balance"], 2),
            "total_pnl": round(state.stats["total_pnl"], 2),
            "breakeven": state.breakeven_trades,
            "version": adapter.adapter.version,
        },
        "pairs": pairs,
        "daily": daily,
    }


async def bybit_ws_handler():
    while True:
        try:
            async with websockets.connect(
                "wss://stream.bybit.com/v5/public/linear",
                ping_interval=CONFIG["ws_ping_interval"],
                ping_timeout=CONFIG["ws_ping_timeout"],
            ) as ws:
                state.bybit_ws = ws
                await ws.send(
                    json.dumps(
                        {
                            "op": "subscribe",
                            "args": [f"orderbook.50.{s}" for s in CONFIG["symbols"]]
                            + [f"publicTrade.{s}" for s in CONFIG["symbols"]],
                        }
                    )
                )
                await candle_topics(ws, "subscribe", CONFIG["symbols"])
                logger.info(f"WS запрос подписки: {', '.join(CONFIG['symbols'])}")
                async for message in ws:
                    try:
                        await process_bybit_message(json.loads(message))
                    except json.JSONDecodeError:
                        pass
        except Exception as e:
            log_warn_throttle("WS", "connection", f"Bybit WS: {type(e).__name__}")
        finally:
            state.ws_connected = False
            state.bybit_ws = None
            for symbol in state.orderbooks:
                state.orderbooks[symbol] = {"bids": {}, "asks": {}}
                state.last_update_time[symbol] = 0
                wall_tracker.walls[symbol] = {}
        await asyncio.sleep(5)


async def process_bybit_message(message):
    if message.get("success") is False:
        logger.warning("Bybit subscription rejected: %s", message.get("ret_msg"))
        return
    if "topic" not in message:
        return
    topic, data, msg_type = (
        message["topic"],
        message.get("data", {}),
        message.get("type", "delta"),
    )
    if topic.startswith("kline."):
        if isinstance(data, list):
            for candle in data:
                confirmed_candle(topic, candle, time.time())
    elif "orderbook" in topic:
        symbol = topic.split(".")[-1]
        if symbol not in state.orderbooks:
            return
        ob = state.orderbooks[symbol]
        if msg_type != "snapshot" and not state.last_update_time.get(symbol):
            return
        if msg_type == "snapshot":
            ob["bids"] = {
                float(p): float(v) for p, v in data.get("b", []) if float(v) > 0
            }
            ob["asks"] = {
                float(p): float(v) for p, v in data.get("a", []) if float(v) > 0
            }
        else:
            for p, v in data.get("b", []):
                pr, vo = float(p), float(v)
                if vo == 0:
                    ob["bids"].pop(pr, None)
                else:
                    ob["bids"][pr] = vo
            for p, v in data.get("a", []):
                pr, vo = float(p), float(v)
                if vo == 0:
                    ob["asks"].pop(pr, None)
                else:
                    ob["asks"][pr] = vo
        stamp = time.time()
        state.last_update_time[symbol] = min(
            stamp, float(message.get("ts", stamp * 1000)) / 1000
        )
        state.ws_connected = True
        if hasattr(state, "market"):
            state.market.record(
                symbol,
                "orderbook",
                stamp,
                lambda: [
                    sorted(ob["bids"].items(), reverse=True)[:10],
                    sorted(ob["asks"].items())[:10],
                ],
                5,
            )
    elif "publicTrade" in topic and data:
        symbol = topic.split(".")[-1]
        if symbol not in state.orderbooks:
            return
        if hasattr(state, "market"):
            state.market.trade(symbol, data, time.time())
        state.last_prices[symbol] = float(data[-1].get("p", 0))


def active_strategy(symbol, account=None):
    state = account if account is not None else main_account()
    if hasattr(state, "book_id"):
        return state.picks.get(symbol, {}).get("strategy", "OFF")
    manual = get_param(symbol, "strategy")
    if manual != "AUTO":
        return manual
    return adapter.adapter.last_decision.get(symbol, {}).get("strategy", "OFF")


def fresh_book(symbol, now):
    ob = state.orderbooks.get(symbol, {})
    return bool(
        state.ws_connected
        and ob.get("bids")
        and ob.get("asks")
        and 0 < max(ob["bids"]) < min(ob["asks"])
        and now - state.last_update_time.get(symbol, 0)
        <= CONFIG["data_stale_threshold"]
    )


def roll_day(now, account=None):
    state = account if account is not None else main_account()
    today = datetime.fromtimestamp(now, timezone.utc).date()
    if today != state.current_trading_day:
        state.current_trading_day = today
        state.stats["daily_pnl"] = 0.0
        state.daily_trades = state.daily_commission = 0
        state.guard.pop("day_open", None)
        state.guard.pop("daily", None)


AWAITING_VALIDATION = "нет допуска по независимым данным"
AWAITING_PRACTICE = "ожидание подходящего учебного сигнала"


def block_reason(symbol, now, spread, frame, active, fee=0, account=None):
    state = account if account is not None else main_account()
    if (
        hasattr(state, "lab")
        and get_param(symbol, "strategy") == "AUTO"
        and not CONFIG["adaptive_enabled"]
    ):
        return "автоматический выбор выключен"
    if hasattr(state, "league") and state.league.fault:
        return "запись журнала остановлена"
    if (
        hasattr(state, "league")
        and frame
        and frame["reg"].get("regime", "uncertain") in research.UNSAFE
    ):
        return "опасный или неподтверждённый режим"
    if hasattr(state, "league") and (
        now - state.market.metrics.get(symbol, {}).get("ts", 0) >= 180
        or now - state.league.lab.last.get(symbol, 0) > 10
    ):
        return "устарели признаки рынка"
    if state.guard.get("stale"):
        return "нет оценки открытой позиции"
    if state.guard.get("halted") or state.guard.get("daily"):
        return "стоп по просадке или дневному убытку"
    if getattr(state, "store", None) and state.store.level >= 90:
        return "недостаточно места"
    if hasattr(state, "lab") and not state.store.heavy:
        return "временная пауза проверки данных"
    if getattr(state, "auto_pairs", False):
        universe = state.market.universe
        if (
            not universe.get("verified")
            or universe["day"] != int(now // 86400) * 86400
            or symbol not in universe["symbols"]
        ):
            return "нет подтверждённого состава рынка"
    if not state.is_trading:
        return "входы выключены"
    if not frame or now - frame["ts"] > 60:
        return "нет свежих свечей или параметров контракта"
    if state is main_account() and getattr(state, "capital_only", False):
        if not capital_approved(state.lab.winner(symbol, now)):
            return AWAITING_VALIDATION
    if (
        hasattr(state, "lab")
        and state.lab.winner(symbol, now).get("strategy") != active
    ):
        if CONFIG["paper_exploration"] and get_param(symbol, "strategy") != "OFF":
            return AWAITING_PRACTICE
        return AWAITING_VALIDATION
    if active == "OFF" or eff_risk_mult(symbol, active, account=account) <= 0:
        return (
            adapter.adapter.last_decision.get(symbol, {}).get(
                "reason", "стратегия выключена"
            )
            if get_param(symbol, "strategy") == "AUTO"
            else "входы запрещены настройками"
        )
    if now < state.cooldown_until.get(symbol, 0):
        return "пауза после выхода"
    if spread > CONFIG["max_spread_pct"]:
        return "широкий спред"
    if datetime.fromtimestamp(now, timezone.utc).hour in get_param(
        symbol, "trading_hours_blacklist"
    ):
        return "запрещённый час UTC"
    if len(state.open_positions) >= CONFIG["max_open_positions"]:
        return "лимит позиций"
    max_trades = daily_trade_limit(state)
    if max_trades and state.daily_trades + len(state.open_positions) >= max_trades:
        return "лимит сделок"
    if (
        CONFIG["max_daily_commission"]
        and state.daily_commission + fee >= CONFIG["max_daily_commission"]
    ):
        return "лимит комиссий"
    if CONFIG["daily_loss_halt_pct"]:
        unsettled = sum(
            min(0, p["current_pnl"] or 0) for p in quote_positions(now, account=account)
        )
        floor = -state.stats["initial_balance"] * CONFIG["daily_loss_halt_pct"]
        if state.stats["daily_pnl"] + unsettled <= floor:
            return "дневной стоп"
    if active in ("TREND", "BREAKOUT"):
        metric = frame["reg"].get("atr60_pct" if active == "TREND" else "atr15_pct", 0)
        if metric < get_param(symbol, "min_atr_pct_abs"):
            return "недостаточный ATR сигнала"
    if active == "WALL":
        if frame["sr"]["atr_pct"] < get_param(symbol, "min_atr_pct_abs"):
            return "недостаточный ATR"
        if (
            not CONFIG["min_atr_rel"]
            <= frame["reg"]["vol_rel"]
            <= CONFIG["max_atr_rel"]
        ):
            return "волатильность вне диапазона"
    return None


def limit_fill(po, book, info, account=None):
    """Allocate visible volume once per tick and release any unfilled reserve."""
    paper_engine = engine_for(account)
    buy = po.side == "Buy"
    levels = book["asks" if buy else "bids"]
    prices = [
        px
        for px in sorted(levels, reverse=not buy)
        if (px <= po.price if buy else px >= po.price)
    ]
    available = sum(levels[price] for price in prices)
    if available < po.qty:
        qty = round_qty(available, info)
        if (
            qty <= 0
            or qty < info["min_qty"]
            or qty * po.price < info.get("min_value", 0)
        ):
            return False
        fraction = qty / po.qty
        paper_engine.cancel_order(
            po.margin * (1 - fraction), po.commission * (1 - fraction)
        )
        po.meta["requested_qty"] = po.qty
        po.meta["risk"] *= fraction
        po.qty = qty
        po.margin *= fraction
        po.commission *= fraction
        po.notional *= fraction
    remaining = po.qty
    for px in prices:
        take = min(remaining, levels[px])
        levels[px] -= take
        remaining -= take
        if remaining <= 0:
            break
    return True


def fill(po, now, frame, account=None):
    state = account if account is not None else main_account()
    key = po.symbol if not po.grid_level else f"{po.symbol}#G{po.grid_level}"
    if key in state.open_positions:
        raise RuntimeError("duplicate position")
    if hasattr(state, "league"):
        state.league.order(state, po, "fill", now)
    state.daily_commission += po.commission
    state.open_positions[key] = dict(
        symbol=po.symbol,
        meta=getattr(po, "meta", {}),
        side=po.side,
        entry_price=po.price,
        qty=po.qty,
        timestamp=now,
        atr=strategy_atr(frame, po.strategy),
        sl=po.sl,
        initial_sl=po.sl,
        tp=po.tp,
        strategy=po.strategy,
        margin_used=po.margin,
        notional=po.notional,
        entry_commission=po.commission,
        wall_price=po.wall["price"] if po.wall else 0,
        wall_age=po.wall.get("age", 0) if po.wall else 0,
        entry_trend=frame["trend"],
        time_stop=po.time_stop,
        highest=0.0,
        mfe=0.0,
        mae=0.0,
        spread_pct=po.spread_pct,
        atr_pct=frame["sr"]["atr_pct"],
        imbalance=po.imbalance,
        mtf5=frame["mtf"].get("5", ""),
        mtf15=frame["mtf"].get("15", ""),
    )
    pos = state.open_positions[key]
    pos["meta"].update(stop_rule="STOP_LOSS", stop_changed_at=now, stop_price=po.sl)
    if hasattr(state, "study") and getattr(state, "shadow", False):
        state.study.capture("opened", pos, now, frame["info"])
    state.sync_balance()
    state.save_stats()


def capital_approved(pick):
    return bool(pick.get("lane") == "validated" and pick.get("eligible")
                and pick.get("reason") == "допуск" and (pick.get("lower") or 0)>0)


def submit(symbol, active, sig, now, frame, spread, imbalance, bid, ask, account=None):
    state = account if account is not None else main_account()
    paper_engine = engine_for(account)
    pick = state.lab.winner(symbol, now) if hasattr(state, "lab") else {}
    if state is main_account() and getattr(state, "capital_only", False) and not capital_approved(pick):
        return AWAITING_VALIDATION
    if hasattr(state, "lab") and pick.get("side") != sig.side:
        return "направление не подтверждено"
    practice = pick.get("lane") == "practice"
    if practice and not CONFIG["paper_exploration"]:
        return AWAITING_VALIDATION
    if hasattr(state, "league") and pick.get("level", sig.level) != sig.level:
        return "другой уровень"
    if practice and not sig.market and not getattr(state, "adaptive_policy", False):
        # Reserve slots for market signals instead of filling the book with one grid.
        if any(po.symbol == symbol for po in state.pending_orders):
            return "учебная заявка уже выставлена"
        if len(state.pending_orders) >= max(1, CONFIG["max_open_positions"] // 2):
            return "резерв мест для рыночных сигналов"
    if get_param(symbol, "allowed_side") not in ("BOTH", sig.side):
        return "сторона запрещена"
    if any(
        p["symbol"] == symbol and p["side"] != sig.side
        for p in state.open_positions.values()
    ) or any(p.symbol == symbol and p.side != sig.side for p in state.pending_orders):
        return "встречная позиция"
    if not sig.market and len(state.pending_orders) >= CONFIG["max_pending_orders"]:
        return "лимит заявок"
    if (
        len(state.pending_orders) + len(state.open_positions)
        >= CONFIG["max_open_positions"]
    ):
        return "нет свободных мест"
    if sig.level and (
        f"{symbol}#G{sig.level}" in state.open_positions
        or any(
            p.symbol == symbol and p.grid_level == sig.level
            for p in state.pending_orders
        )
    ):
        return "уровень занят"
    info = frame["info"]
    entry = (
        market_price(sig.entry, sig.side) if sig.market else round_tick(sig.entry, info)
    )
    if not sig.market and (entry >= ask if sig.side == "Buy" else entry <= bid):
        return "лимит пересекает спред"
    sl = round_tick(sig.sl, info)
    tp = round_tick(sig.tp, info)
    long = sig.side == "Buy"
    if active == "WALL" and CONFIG["tp_round_number_preference"]:
        rounded = round_tick(tp_to_round(tp, sig.side), info)
        if abs(rounded - tp) < abs(tp - entry) * 0.1:
            tp = rounded
    if not (
        0 < sl < bid and entry > sl and tp > entry
        if long
        else 0 < tp < entry < sl and ask < sl
    ):
        return "неверные SL/TP"
    fee_rate = CONFIG["commission_taker" if sig.market else "commission_maker"]
    target = market_price(tp, "Sell" if long else "Buy")
    gain = (
        (target - entry) * (1 if long else -1)
        - entry * fee_rate
        - target * CONFIG["commission_taker"]
    )
    stop_exit = market_price(sl, "Sell" if long else "Buy")
    loss = (
        abs(entry - stop_exit)
        + entry * fee_rate
        + stop_exit * CONFIG["commission_taker"]
    )
    if gain <= 0:
        return "цель не покрывает издержки"
    if (
        active in ("TREND", "BREAKOUT", "WALL", "SWING", "PULLBACK", "MEAN_REVERSION")
        and gain < loss * CONFIG["min_reward_risk"]
    ):
        return "недостаточная цель после издержек"
    rm = eff_risk_mult(symbol, active, account=account)
    if active == "SWING":
        rm *= CONFIG["swing_risk_mult"]
    if hasattr(state, "lab") and get_param(symbol, "adapter_mode") == "tight":
        rm *= 0.5
    qty = compute_size(symbol, entry, abs(entry - sl), rm, account=account)
    if sig.level:
        qty /= CONFIG["grid_levels"]
        qty = min(
            [qty]
            + [p.qty for p in state.pending_orders if p.symbol == symbol]
            + [p["qty"] for p in state.open_positions.values() if p["symbol"] == symbol]
        )
    if sig.market and hasattr(state, "market"):
        levels = state.orderbooks[symbol]["asks" if long else "bids"]
        qty = min(qty, levels[ask if long else bid])
    if "available" in frame:
        qty = min(qty, frame["available"])
    equity = state.guard.get(
        "equity", state.stats["initial_balance"] + state.stats["total_pnl"]
    )
    fraction = risk.budget(
        0.0 if practice else (pick.get("lower", 0.1) or 0.0),
        frame["reg"].get("vol_rel", 1),
        state.guard.get("dd", 0),
    )
    fraction = min(
        fraction,
        risk.adaptive_budget(state.guard.get("dd", 0)),
        get_param(symbol, "max_risk_pct"),
    ) * min(1, rm)
    if hasattr(state, "league"):
        fraction *= state.league.multiplier(state, active, sig.side)
    if sig.level:
        fraction /= CONFIG["grid_levels"]
    plan = risk.plan(
        symbol,
        sig.side,
        entry,
        sl,
        loss,
        qty,
        info["qty_step"],
        equity,
        fraction,
        get_param(symbol, "margin_pct"),
        CONFIG["leverage"],
        exposures(account=account),
        getattr(getattr(state, "market", None), "returns", {}),
        adaptive=True,
    )
    if not plan:
        return "лимит портфеля или изолированной маржи"
    qty = plan.pop("qty")
    if qty <= 0 or qty < info["min_qty"] or qty * entry < info.get("min_value", 0):
        return "ниже минимума контракта"
    blocked = block_reason(
        symbol, now, spread, frame, active, qty * entry * fee_rate, account=account
    )
    if blocked:
        return blocked
    reserve = (
        paper_engine.place_market_order
        if sig.market
        else paper_engine.place_limit_order
    )
    order = reserve(symbol, sig.side, qty, entry, plan["leverage"])
    if not order:
        return "недостаточно средств"
    po = PendingOrder(
        state.pending_id,
        symbol,
        sig.side,
        entry,
        qty,
        sig.reason,
        **order,
        sl=sl,
        tp=tp,
        strategy=active,
        wall=sig.wall,
        grid_level=sig.level,
        time_stop=sig.time_stop,
    )
    po.meta = dict(
        plan,
        lane="practice" if practice else "validated" if pick else "demo",
        version=adapter.adapter.version,
        regime=frame["reg"].get("regime"),
        estimate=pick,
        decision_time=now,
        entry_friction=abs(entry - (bid + ask) / 2) if sig.market else 0,
    )
    if hasattr(state, "league"):
        if state is main_account() or state.research_only:
            po.meta["daily_trade_limit"] = daily_trade_limit(state)
        state.league.link(state, po, pick, now)
    if pick.get("model") and not hasattr(state, "book_id"):
        with state.db_conn:
            state.db_conn.execute(
                "INSERT OR IGNORE INTO models_pinned VALUES(?)", (pick["model"],)
            )
    if adapter.adapter.version and not hasattr(state, "book_id"):
        with state.db_conn:
            state.db_conn.execute(
                "INSERT OR IGNORE INTO versions_pinned VALUES(?)",
                (adapter.adapter.version,),
            )
    po.created_at = now
    po.imbalance = imbalance
    po.spread_pct = spread
    state.pending_id += 1
    if sig.market:
        fill(po, now, frame, account=account)
    else:
        state.pending_orders.append(po)
        state.sync_balance()
    return None


def manage_position(pos, px, atr, now, *, variant=None):
    # The optional override is only passed on private study copies.
    meta = pos.setdefault("meta", {})
    previous = pos["sl"]
    symbol = pos["symbol"]
    side = pos["side"]
    entry = pos["entry_price"]
    qty = pos["qty"]
    strat = pos["strategy"]
    prof = (px - entry) / entry if side == "Buy" else (entry - px) / entry
    if prof > pos.get("highest", 0):
        pos["highest"] = prof
    if prof > pos.get("mfe", 0):
        pos["mfe"] = prof
    if prof < pos.get("mae", 0):
        pos["mae"] = prof
    if strat == "TREND":
        be = 2 * atr / entry
        tact = max(0.01, be)
        tmult = get_param(symbol, "trend_trail_atr_mult")
        tmin = get_param(symbol, "trail_min_pct")
    elif strat == "SWING":
        be = 0.005
        tact = 0.01
        tmult = 2.5
        tmin = 0.01
    elif strat == "GRID":
        be = 0.0
        tact = 999
        tmult = 0
        tmin = 0
    elif strat == "BREAKOUT":
        be = 1.5 * atr / entry
        tact = be
        tmult = get_param(symbol, "breakout_trail_atr_mult")
        tmin = 0.004
    else:
        be = get_param(symbol, "be_threshold_pct")
        tact = get_param(symbol, "trail_activation_pct")
        tmult = get_param(symbol, "trail_atr_mult")
        tmin = get_param(symbol, "trail_min_pct")
    if variant and tact < 100:
        tact *= variant.get("activation", 1)
        tmult *= variant.get("distance", 1)
        tmin *= variant.get("distance", 1)
        if "be_r" in variant:
            unit = meta["risk"] / (qty * entry)
            be = unit * variant["be_r"]
            # A trailing stop must not silently activate the old early lock.
            tact = max(tact, be)
        if variant.get("volatility"):
            tact = max(be, 1.5 * atr / entry)
            tmult, tmin = 2.0, 0.001
        if variant.get("fixed"):
            be, tact = 0, 999
    grace = now - pos["timestamp"] < get_param(symbol, "grace_seconds")
    slip = CONFIG["slippage_bps"] / 10000
    rate = CONFIG["commission_taker"]
    entry_fee = (pos["entry_commission"] + pos.get("meta", {}).get("funding", 0)) / qty
    if side == "Buy":
        bep = (entry + entry_fee) / ((1 - slip) * (1 - rate))
    else:
        bep = (entry - entry_fee) / ((1 + slip) * (1 + rate))
    if not grace and be > 0 and prof >= be and prof > abs(bep - entry) / entry:
        target = bep
        if variant and variant.get("buffer"):
            sign = 1 if side == "Buy" else -1
            adjusted = bep + sign * entry * variant["buffer"]
            if sign * (px - adjusted) > 0:
                target = adjusted
        pos["sl"] = max(pos["sl"], target) if side == "Buy" else min(pos["sl"], target)
        if pos["sl"] != previous:
            meta.update(
                stop_rule="BREAKEVEN_STOP", stop_changed_at=now, stop_price=pos["sl"]
            )
    previous = pos["sl"]
    min_trail_profit = abs(bep - entry) / entry * 1.5
    if (
        not grace
        and tact < 100
        and prof >= tact
        and atr > 0
        and prof >= min_trail_profit
    ):
        td = max(px * tmin, atr * tmult)
        cand = round_price(px - td) if side == "Buy" else round_price(px + td)
        pos["sl"] = (
            max(pos["sl"], cand, bep) if side == "Buy" else min(pos["sl"], cand, bep)
        )
        if pos["sl"] != previous:
            meta.update(
                stop_rule="BREAKEVEN_STOP" if pos["sl"] == bep else "TRAILING_STOP",
                stop_changed_at=now,
                stop_price=pos["sl"],
            )
    if side == "Buy":
        if px <= pos["sl"]:
            return meta.get("stop_rule", "TRAILING_STOP" if prof > 0 else "STOP_LOSS")
        if pos["tp"] > 0 and px >= pos["tp"]:
            return "TAKE_PROFIT"
    else:
        if px >= pos["sl"]:
            return meta.get("stop_rule", "TRAILING_STOP" if prof > 0 else "STOP_LOSS")
        if pos["tp"] > 0 and px <= pos["tp"]:
            return "TAKE_PROFIT"
    ts = pos.get("time_stop") or get_param(symbol, "time_stop_seconds")
    if ts > 0 and now - pos["timestamp"] >= ts:
        return "TIME_STOP"
    return None


def manage_exits(symbol, now, frame, bid, ask, account=None):
    state = account if account is not None else main_account()
    closed = False
    for key, pos in list(state.open_positions.items()):
        if pos["symbol"] != symbol:
            continue
        if frame and now - frame["ts"] <= 60 and strategy_atr(frame, pos["strategy"]):
            pos["atr"] = strategy_atr(frame, pos["strategy"])
        px = bid if pos["side"] == "Buy" else ask
        variant = getattr(account, "exit_variant", None)
        reason = manage_position(pos, px, pos["atr"], now, variant=variant)
        if reason:
            finalize_close(key, pos, px, reason, now=now, account=account)
            closed = True
    return closed


def prepare_signal(symbol, now, book, bid, ask, frame):
    tb = sum(book["bids"][p] for p in sorted(book["bids"], reverse=True)[:5])
    ta = sum(book["asks"][p] for p in sorted(book["asks"])[:5])
    imbalance = (tb - ta) / (tb + ta) if tb + ta > 0 else 0
    wall_tracker.update(symbol, book)
    walls = wall_tracker.valid(symbol)
    state.tick_total[symbol] = state.tick_total.get(symbol, 0) + 1
    state.tick_walls[symbol] = state.tick_walls.get(symbol, 0) + int(bool(walls))
    counter = state.imbalance_counters.get(symbol, 0)
    threshold = CONFIG["imbalance_threshold"]
    counter = (
        max(0, counter) + 1
        if imbalance > threshold
        else min(0, counter) - 1
        if imbalance < -threshold
        else 0
    )
    state.imbalance_counters[symbol] = counter
    if hasattr(state, "lab") and frame:
        state.lab.observe(
            symbol,
            now,
            frame,
            bid,
            ask,
            imbalance,
            counter,
            walls,
            CONFIG,
            manage_position,
            get_param(symbol, "strategy"),
        )
        adapter.adapter.evaluate(symbol, frame["reg"], frame["bo"])
    return imbalance, counter, walls


def process_tick(symbol, now, account=None):
    state = account if account is not None else main_account()
    active = active_strategy(symbol, account=account)
    result = dict(
        price=0,
        signal="HOLD",
        strat_set=get_param(symbol, "strategy"),
        strat_active=active,
        entry_state="blocked",
        status="⏳ нет свежего стакана",
        canary=0,
    )
    if not fresh_book(symbol, now):
        state.imbalance_counters[symbol] = 0
        wall_tracker.walls[symbol] = {}
        for po in list(state.pending_orders):
            if po.symbol == symbol:
                cancel(po, account=account)
        return result
    book = state.orderbooks[symbol]
    bid, ask = max(book["bids"]), min(book["asks"])
    mid = (bid + ask) / 2
    spread = (ask - bid) / mid
    frame = state.frames.get(symbol)
    closed = manage_exits(symbol, now, frame, bid, ask, account=account)
    if hasattr(state, "league"):
        imbalance, counter, walls = state.league.prepared.get(symbol, (0, 0, []))
    else:
        imbalance, counter, walls = prepare_signal(symbol, now, book, bid, ask, frame)
        active = active_strategy(symbol, account=account)
        result["strat_active"] = active
    reason = block_reason(symbol, now, spread, frame, active, account=account)
    remaining = None
    for po in list(state.pending_orders):
        if po.symbol != symbol:
            continue
        timeout = 3600 if po.strategy == "GRID" else CONFIG["order_timeout_seconds"]
        if (
            reason
            or po.strategy != active
            or (
                state is main_account() and getattr(state, "capital_only", False)
                and (po.meta.get("lane")!="validated" or state.lab.winner(symbol, now).get("level")!=po.grid_level)
            )
            or (
                hasattr(state, "lab")
                and state.lab.winner(symbol, now).get("side") != po.side
            )
            or now - po.created_at >= timeout
            or get_param(symbol, "allowed_side") not in ("BOTH", po.side)
            or block_reason(
                symbol, now, spread, frame, active, po.commission, account=account
            )
            or total_notional(account=account) > CONFIG["max_total_notional"]
            or (
                po.strategy == "GRID"
                and (
                    frame["trend"] == ("BEARISH" if po.side == "Buy" else "BULLISH")
                    or frame["bo"]["active"]
                )
            )
        ):
            cancel(po, account=account)
        elif ask <= po.price if po.side == "Buy" else bid >= po.price:
            if hasattr(state, "market"):
                if remaining is None:
                    remaining = {side: dict(levels) for side, levels in book.items()}
                if not limit_fill(po, remaining, frame["info"], account=account):
                    cancel(po, account=account)
                    continue
            state.pending_orders.remove(po)
            fill(po, now, frame, account=account)
            result["signal"] = po.side.upper()
            closed = (
                manage_exits(symbol, now, frame, bid, ask, account=account) or closed
            )
    # Report the actual gate for this tick. A hypothetical order size cannot
    # distinguish a disabled strategy from insufficient funds.
    entry_state = "observing" if reason == AWAITING_VALIDATION else "blocked"
    if reason == AWAITING_PRACTICE:
        entry_state = "waiting"
    if closed:
        entry_state = "managed"
        reason = "выход из позиции"
    if has_position_for_symbol(symbol, account=account) and (
        active != "GRID" or not CONFIG["allow_grid_with_position"]
    ):
        entry_state = "managed"
        reason = "позиция открыта"
    if any(p.symbol == symbol for p in state.pending_orders):
        entry_state = "managed"
        reason = "заявка в стакане"
    if not reason and not getattr(state, "shadow", False):
        entry_state = "waiting"
        reason = "ожидание сигнала"
        for sig in signals(active, CONFIG, bid, ask, frame, imbalance, counter, walls):
            rejection = submit(
                symbol,
                active,
                sig,
                now,
                frame,
                spread,
                imbalance,
                bid,
                ask,
                account=account,
            )
            if rejection:
                if result["signal"] == "HOLD":
                    entry_state = "blocked"
                    reason = rejection
                continue
            result["signal"] = sig.side.upper() if sig.market else "PENDING"
            entry_state = "accepted"
            reason = None
    result.update(
        price=round_price(mid),
        last_price=state.last_prices.get(symbol) or mid,
        spread_pct=spread,
        imbalance=imbalance,
        valid_walls=len(walls),
        walls=walls[:4],
        cooldown=max(0, int(state.cooldown_until.get(symbol, 0) - now)),
        entry_state=entry_state,
        status="⏳ " + reason if reason else "✅ заявка принята",
    )
    if frame:
        info = frame["info"]
        rm = eff_risk_mult(symbol, active, account=account) if active != "OFF" else 0
        calc = round_qty(
            compute_size(symbol, mid, mid * 0.01, rm, account=account), info
        )
        result.update(
            trend=frame["trend"],
            atr_pct=frame["sr"]["atr_pct"],
            breakout=frame["bo"],
            regime=frame["reg"],
            min_qty=info["min_qty"],
            calc_qty=calc,
            canary=rm,
            rec_reason=adapter.adapter.last_decision.get(symbol, {}).get("reason", ""),
        )
    return result


def quote_positions(now, account=None):
    state = account if account is not None else main_account()
    positions = []
    for key, p in state.open_positions.items():
        s = p["symbol"]
        current = net = None
        if fresh_book(s, now):
            long = p["side"] == "Buy"
            ob = state.orderbooks[s]
            current = max(ob["bids"]) if long else min(ob["asks"])
            exit_px = market_price(current, "Sell" if long else "Buy")
            net = (
                (
                    (exit_px - p["entry_price"]) * (1 if long else -1)
                    - exit_px * CONFIG["commission_taker"]
                )
                * p["qty"]
                - p["entry_commission"]
                - p.get("meta", {}).get("funding", 0)
            )
        positions.append(
            dict(
                **p,
                key=key,
                current_price=current,
                current_pnl=net,
                tp_price=p["tp"],
                sl_price=p["sl"],
                entry_time=p["timestamp"],
                hold_time_sec=round(now - p["timestamp"], 1),
            )
        )
    return positions


def market_health(now):
    return dict(
        feed=FEED,
        paper=True,
        eligible=sum(state.lab.approved.values()) if hasattr(state, "lab") else None,
        shadow=len(state.lab.open) if hasattr(state, "lab") else None,
        practice=hasattr(state, "lab") and CONFIG["paper_exploration"] and not getattr(state,"capital_only",False),
        research_practice=hasattr(state,"lab") and CONFIG["paper_exploration"],
        capital_only=getattr(state,"capital_only",False),
        risk_halt=bool(state.guard.get("daily") or state.guard.get("halted")),
        ws_connected=state.ws_connected,
        fresh=sum(fresh_book(s, now) for s in CONFIG["symbols"]),
        symbols=len(CONFIG["symbols"]),
        frames=sum(
            s in state.frames and now - state.frames[s]["ts"] <= 60
            for s in CONFIG["symbols"]
        ),
        last_tick_age=round(now - (state.last_tick or state.start_time), 2),
        uptime_sec=int(now - state.start_time),
        loop_errors=state.loop_errors,
        rest_ok=_rest_state["ok"],
        rest_fails=_rest_state["fails"],
        rest_last_error=_rest_state["last_err"],
        rest_budget=state.pacer.report(),
    )


def heartbeat(now):
    h = market_health(now)
    ready = h["ws_connected"] and h["fresh"] == h["frames"] == h["symbols"]
    if getattr(state, "auto_pairs", False):
        ready = (
            ready
            and state.market.universe.get("verified", False)
            and state.market.universe.get("day") == int(now // 86400) * 86400
        )
    return (int(now // 60) * 60, int(ready), state.loop_errors)


def exposures(account=None):
    state = account if account is not None else main_account()
    return [
        (p["symbol"], p.get("meta", {}).get("risk", p["margin_used"]), p["margin_used"])
        for p in state.open_positions.values()
    ] + [
        (p.symbol, getattr(p, "meta", {}).get("risk", p.margin), p.margin)
        for p in state.pending_orders
    ]


def guard_account(now, account=None):
    state = account if account is not None else main_account()
    if hasattr(state, "market"):
        for p in state.open_positions.values():
            risk.charge(p, state.market.metrics.get(p["symbol"]), now)
    before = state.guard.get("halted") or state.guard.get("daily")
    risk.mark(state.stats, quote_positions(now, account=account), state.guard)
    if hasattr(state, "league") and not getattr(state, "shadow", False):
        state.league.risk_event(state, now)
    if (
        hasattr(state, "lab")
        and not hasattr(state, "book_id")
        and not before
        and (state.guard.get("halted") or state.guard.get("daily"))
    ):
        with state.db_conn:
            state.db_conn.execute(
                "INSERT INTO violations VALUES(?,?)", (now, "drawdown")
            )
    if (
        state.guard.get("halted")
        or state.guard.get("daily")
        or state.guard.get("stale")
    ):
        for po in list(state.pending_orders):
            cancel(po, account=account)


def tick(now):
    state.last_tick = now
    event_offset = len(state.league.events) if hasattr(state, "study") else 0
    roll_day(now)
    guard_account(now)
    symbols = CONFIG["symbols"]
    if hasattr(state, "league"):
        try:
            state.league.step(now, symbols)
        except Exception:
            # Experimental failures must never stop position management.
            if not state.league.fault:
                logger.exception("Ошибка сравнения портфелей")
            state.league.fault = "ошибка сравнения портфелей"
            state.loop_errors += 1
            state.league.prepared = {}
            for po in list(state.pending_orders):
                cancel(po)
    if hasattr(state, "lab"):
        symbols = sorted(
            symbols,
            key=lambda s: state.lab.winner(s, now).get("lower") or 0,
            reverse=True,
        )
    for symbol in symbols:
        try:
            state.last_book[symbol] = process_tick(symbol, now)
            if hasattr(state, "league"):
                state.league.decision(state, symbol, state.last_book[symbol])
        except sqlite3.Error:
            raise
        except Exception:
            state.loop_errors += 1
            state.is_trading = False
            state.session_paused = True
            logger.exception("Ошибка по %s, входы приостановлены", symbol)
            state.last_book.pop(symbol, None)
    state.save_stats()
    if hasattr(state, "league"):
        if hasattr(state, "study"):
            state.study.capture("tick", now, event_offset)
        state.league.checkpoint(now)
        if hasattr(state, "grid"):
            state.grid.tick(now)
        if hasattr(state, "pilot"):
            state.pilot.tick(now)
        if hasattr(state, "v16"):
            state.v16.tick(now)
    if now - state.last_snapshot >= 10:
        rows = [
            (now, s, b["price"], b["imbalance"], b["signal"], b.get("trend", "UNKNOWN"))
            for s, b in state.last_book.items()
            if b.get("price")
        ]
        if hasattr(state, "store"):
            state.store.offer(
                rows,
                (
                    int(now),
                    state.guard.get("equity", state.stats["initial_balance"]),
                    state.guard.get("dd", 0),
                ),
                [
                    (now, s, json.dumps(b, ensure_ascii=False))
                    for s, b in state.last_book.items()
                    if b.get("signal") != "HOLD"
                ],
                heartbeat(now),
            )
        state.last_snapshot = now


async def analysis_loop():
    while True:
        await asyncio.sleep(CONFIG["update_interval"])
        now = time.time()
        tick(now)
        if not state.clients:
            continue
        msg = json.dumps(
            dict(
                type="ticker_update",
                data=state.last_book,
                is_trading=state.is_trading,
                open_positions=quote_positions(now),
                pending_orders=[po.to_dict() for po in state.pending_orders],
                stats=dict(
                    state.stats,
                    breakeven=state.breakeven_trades,
                    daily_trades=state.daily_trades,
                    daily_trade_limit=daily_trade_limit(state),
                ),
                health=market_health(now),
            )
        )
        for queue in list(state.clients):
            if queue.full():
                queue.get_nowait()
            queue.put_nowait(msg)


@app.websocket("/ws")
async def websocket_endpoint(websocket: WebSocket):
    if not authorized(websocket.headers) or not same_origin(websocket.headers):
        await websocket.close(code=1008)
        return
    await websocket.accept()
    queue = asyncio.Queue(1)
    state.clients.add(queue)

    async def send_ticks():
        while True:
            await websocket.send_text(await queue.get())

    await websocket.send_json(
        dict(type="state", is_trading=state.is_trading, stats=state.stats)
    )
    sender = asyncio.create_task(send_ticks())
    try:
        while True:
            cmd = await websocket.receive_json()
            if cmd.get("action") == "start":
                await api_start()
            elif cmd.get("action") == "stop":
                await api_stop()
            await websocket.send_json({"type": "ack", "action": cmd.get("action")})
    except WebSocketDisconnect:
        pass
    finally:
        state.clients.discard(queue)
        sender.cancel()
        await asyncio.gather(sender, return_exceptions=True)


@app.get("/api/status")
async def get_status():
    # SL-бюджет (PR4 2.8)
    now = time.time()
    t0 = now - 72 * 3600
    state.db_cursor.execute(
        "SELECT exit_reason FROM trades WHERE exit_timestamp>=?", (t0,)
    )
    reasons = [r[0] for r in state.db_cursor.fetchall()]
    tp_count = sum(1 for r in reasons if r == "TAKE_PROFIT")
    sl_count = sum(1 for r in reasons if r == "STOP_LOSS")
    sl_budget = int(tp_count * CONFIG["sl_budget_ratio"])

    stats_copy = dict(state.stats)
    stats_copy["sl_budget"] = {"tp": tp_count, "sl": sl_count, "budget": sl_budget}

    stats_copy.update(
        daily_trades=state.daily_trades,
        daily_commission=state.daily_commission,
        daily_trade_limit=daily_trade_limit(state),
    )
    return {
        "is_trading": state.is_trading,
        "symbols": CONFIG["symbols"],
        "ws_connected": state.ws_connected,
        "stats": stats_copy,
        "health": market_health(now),
        "version": VERSION,
        "paper": True,
        "feed": FEED,
    }


@app.get("/api/version")
async def get_version():
    cv = 0
    try:
        adapter.adapter.kn_cur.execute("SELECT MAX(version) FROM config_versions")
        r = adapter.adapter.kn_cur.fetchone()
        cv = r[0] if r and r[0] is not None else 0
    except Exception:
        cv = 0
    return {
        "version": VERSION,
        "config_version": cv,
        "branch": BRANCH,
        "revision": REVISION,
    }


@app.get("/api/trades")
async def get_trades(limit: int = 1000, before: int = 2**63 - 1):
    def read_page():
        from contextlib import closing

        with closing(sqlite3.connect(DATA / "market_data.db")) as db:
            return storage.history(db, min(5000, max(1, limit)), before)

    return await asyncio.to_thread(read_page)


@app.get("/api/storage/status")
async def storage_status():
    usage = psutil.Process()
    return dict(
        **state.store.status(), cpu=psutil.cpu_percent(), ram=usage.memory_info().rss
    )


@app.get("/api/storage/retention")
async def retention():
    return dict(
        days=storage.RETENTION,
        archive_days=90,
        keep_trades=True,
        budget_gb=storage.BUDGET,
    )


@app.get("/api/storage/history")
async def storage_history():
    return state.db_conn.execute(
        "SELECT * FROM maintenance ORDER BY ts DESC LIMIT 2016"
    ).fetchall()


@app.post("/api/storage/cleanup/preview")
async def preview():
    return await asyncio.to_thread(state.store.check, True)


@app.post("/api/storage/cleanup")
async def cleanup():
    return dict(ok=True, status=await asyncio.to_thread(state.store.check, False, True))


@app.get("/api/backups")
async def backups():
    return storage.list_backups(DATA)


@app.post("/api/backups/create")
async def create_backup():
    def run():
        with state.store.lock:
            return state.store.create_backup()

    try:
        return dict(ok=True, name=await asyncio.to_thread(run))
    except (ValueError, OSError) as exc:
        raise HTTPException(409, "Проверьте свободное место и лимит копий") from exc


@app.post("/api/backups/restore/{name}")
async def restore(name: str):
    if name not in storage.list_backups(DATA):
        raise HTTPException(404, "Не найдено")
    if state.is_trading or state.open_positions:
        raise HTTPException(409, "Сначала остановите входы и закройте позиции")

    def stage():
        with state.store.lock:
            storage.verify(DATA / "backups" / name)
            state.store.create_backup()
            storage.atomic(DATA / "restore.json", json.dumps(dict(name=name)).encode())

    if getattr(state, "restoring", False):
        raise HTTPException(409, "Уже запланировано восстановление")
    state.restoring = True
    try:
        await asyncio.to_thread(stage)
    except (ValueError, OSError) as exc:
        state.restoring = False
        raise HTTPException(409, "Не удалось проверить или записать копию") from exc
    return dict(ok=True, restart_required=True)


@app.get("/api/universe")
async def universe_report():
    m = getattr(state, "market", None)
    return dict(
        auto=getattr(state, "auto_pairs", False),
        symbols=CONFIG["symbols"],
        snapshot=m.universe if m else {},
        metrics=m.metrics if m else {},
        errors=m.errors if m else {},
        dropped=m.dropped if m else 0,
    )


@app.get("/api/analyzer")
async def instrument_report():
    return state.lab.ranks if hasattr(state, "lab") else {}


@app.get("/api/risk")
async def risk_report():
    rows = exposures()
    return dict(
        **state.guard,
        open_risk=sum(r for s, r, m in rows),
        margin=sum(m for s, r, m in rows),
        slots=len(rows),
        curve=state.db_conn.execute(
            "SELECT * FROM equity ORDER BY ts DESC LIMIT 300"
        ).fetchall()[::-1],
    )


@app.post("/api/risk/resume")
async def resume_risk():
    if state.open_positions or state.pending_orders or not state.guard.get("halted"):
        raise HTTPException(409, "Сначала закройте позиции и отмените заявки")
    if hasattr(state, "league"):
        state.league.event("main", "policy", reason="manual_resume", body=state.guard)
    state.guard.update(peak=state.guard["equity"], halted=False, dd=0)
    state.save_stats()
    return {"ok": True}


@app.get("/api/models")
async def models_report():
    return state.lab.model_info if hasattr(state, "lab") else {"status": "demo"}


@app.get("/api/research")
async def research_report():
    lab = getattr(state, "lab", None)
    if not lab:
        return dict(shadow=0, groups=[], tests=[], status="demo")
    return dict(
        shadow=len(lab.open),
        progress=lab.progress(time.time()),
        practice=CONFIG["paper_exploration"] and not getattr(state,"capital_only",False),
        research_practice=CONFIG["paper_exploration"],
        rest_budget=state.pacer.report(),
        groups=[
            dict(
                strategy=a,
                side=d,
                regime=r,
                n=len(rows),
                avg=sum(v for _, _, v in rows) / len(rows),
            )
            for (a, d, r), rows in lab.samples.items()
            if rows
        ],
        tests=getattr(lab, "reports", []),
        monitoring=validation.monitoring(state.db_conn, time.time(), 7),
        status="наблюдение" if not any(lab.approved.values()) else "есть допуск",
    )


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="127.0.0.1", port=8765, log_level="info")


@app.get("/api/v16-study")
async def study16_api():
    if not hasattr(state, "v16"):
        return {"error": "Для v16 нужен виртуальный поток Bybit"}
    return dict(state.v16.report(), capital_only=state.capital_only)


@app.get("/api/pilot-study")
async def pilot_study_api():
    if not hasattr(state, "pilot"):
        return {"error": "Для v15.3 нужен виртуальный поток Bybit"}
    return state.pilot.report()


@app.get("/api/grid-study")
async def grid_study_api():
    if not hasattr(state, "grid"):
        return {"error": "Исследование доступно только в режиме Bybit paper"}
    return state.grid.report()


@app.get("/api/exit-study")
async def exit_study_api():
    if not hasattr(state, "study"):
        raise HTTPException(409, "Нужен виртуальный счёт Bybit")
    return state.study.report()


@app.get("/api/intelligence")
@app.get("/api/experiments")
@app.get("/api/learning/status")
@app.get("/api/decisions")
@app.get("/api/performance")
async def intelligence_api(request: Request):
    if not hasattr(state, "league"):
        raise HTTPException(409, "Самообучение доступно на данных Bybit")
    path = request.url.path.removeprefix("/api/")
    if path == "performance" and request.query_params.get("source") == "portfolio":
        path = "executions"
    return state.league.api(path)
