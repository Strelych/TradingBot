# config_api.py - runtime-конфиг (v12)
import json
import logging
import math
import re
from copy import deepcopy
from pathlib import Path
from typing import Any, Dict

from fastapi import APIRouter, HTTPException

logger = logging.getLogger(__name__)
router = APIRouter()
_state = {"config": None, "path": "config_override.json", "on_change": None}
symbols_hook = None

CONFIG_META: Dict[str, Dict[str, Any]] = {
    "limit_order_offset_pct": {
        "group": "WALL",
        "type": "float",
        "min": 0.0,
        "max": 0.01,
        "step": 0.0001,
        "desc": "Смещение лимитного ордера от стены.",
    },
    "order_timeout_seconds": {
        "group": "WALL",
        "type": "int",
        "min": 10,
        "max": 600,
        "step": 10,
        "desc": "Таймаут отмены лимитного ордера.",
    },
    "auto_breakout": {
        "group": "BREAKOUT",
        "type": "bool",
        "desc": "Разрешить пробои в AUTO. По умолчанию выключено по итогам тестов.",
    },
    "breakout_lookback": {
        "group": "BREAKOUT",
        "type": "int",
        "min": 10,
        "max": 100,
        "step": 5,
        "desc": "Свечей для анализа диапазона.",
    },
    "breakout_max_range_pct": {
        "group": "BREAKOUT",
        "type": "float",
        "min": 0.01,
        "max": 0.2,
        "step": 0.01,
        "desc": "Макс. % диапазона пробоя.",
    },
    "breakout_volume_mult": {
        "group": "BREAKOUT",
        "type": "float",
        "min": 1,
        "max": 20,
        "step": 0.5,
        "desc": "Множитель объёма для пробоя.",
    },
    "ema_period": {
        "group": "Фильтры",
        "type": "int",
        "min": 5,
        "max": 100,
        "step": 1,
        "desc": "Период EMA для тренда.",
    },
    "update_interval": {
        "group": "Система",
        "type": "float",
        "min": 0.05,
        "max": 2,
        "step": 0.05,
        "desc": "Интервал цикла анализа (сек).",
    },
    "data_stale_threshold": {
        "group": "Система",
        "type": "int",
        "min": 1,
        "max": 30,
        "step": 1,
        "desc": "Порог устаревания данных (сек).",
    },
    "ws_ping_interval": {
        "group": "Система",
        "type": "int",
        "min": 5,
        "max": 60,
        "step": 5,
        "desc": "Ping WS интервал.",
    },
    "ws_ping_timeout": {
        "group": "Система",
        "type": "int",
        "min": 5,
        "max": 30,
        "step": 1,
        "desc": "Ping WS таймаут.",
    },
    "paper_exploration": {
        "group": "Система",
        "type": "bool",
        "default": False,
        "desc": "Учебные входы на виртуальном счёте Bybit до строгого допуска. Риск до 0,1% на сигнал. Не влияет на независимую проверку.",
    },
    "autostart": {
        "group": "Система",
        "type": "bool",
        "default": True,
        "desc": "Автозапуск торговли при старте сервиса (paper).",
    },
    "virtual_balance": {
        "group": "Система",
        "type": "float",
        "min": 10,
        "max": 100000,
        "step": 10,
        "desc": "Стартовый баланс. Изменение действует после сброса счёта.",
    },
    "leverage": {
        "group": "Риск и сайзинг",
        "type": "int",
        "min": 1,
        "max": 100,
        "step": 1,
        "desc": "Плечо. Нотационная = маржа × плечо.",
    },
    "margin_pct": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 0.01,
        "max": 0.5,
        "step": 0.01,
        "desc": "Маржа = баланс × margin_pct.",
    },
    "max_risk_pct": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 0.001,
        "max": 0.1,
        "step": 0.001,
        "desc": "Гард: убыток на SL ≤ баланс × max_risk_pct.",
    },
    "max_notional": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 10,
        "max": 10000,
        "step": 10,
        "desc": "Потолок нотационной на сделку.",
    },
    "max_total_notional": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 100,
        "max": 10000,
        "step": 100,
        "desc": "Лимит суммарной нотационной.",
    },
    "risk_mult": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 0,
        "max": 2,
        "step": 0.05,
        "desc": "Множитель риска пары (адаптер).",
    },
    "strategy": {
        "group": "Адаптер",
        "type": "str",
        "desc": "Ручная стратегия пары: WALL/TREND/SWING/GRID/BREAKOUT/PULLBACK/MEAN_REVERSION/OFF/AUTO.",
    },
    "allowed_side": {
        "group": "Риск и сайзинг",
        "type": "str",
        "desc": "BOTH / Buy / Sell — разрешённая сторона.",
    },
    "main_daily_trade_limit": {
        "group": "Риск и сайзинг",
        "type": "int",
        "min": -1,
        "max": 500,
        "step": 1,
        "desc": "Основной виртуальный счёт Bybit. 0 отключает лимит числа сделок, −1 наследует общий лимит. Сутки по UTC. Условия сравнения сохраняются.",
    },
    "research_daily_trade_limit": {
        "group": "Риск и сайзинг",
        "type": "int",
        "min": -1,
        "max": 500,
        "step": 1,
        "desc": "Лимит сделок за сутки UTC отдельно для исследовательского портфеля и каждого варианта GRID. 0 отключает лимит, −1 наследует общий. Не влияет на контроль и кандидата.",
    },
    "max_daily_trades": {
        "group": "Риск и сайзинг",
        "type": "int",
        "min": 0,
        "max": 500,
        "step": 5,
        "desc": "Общий лимит за сутки UTC для контроля, кандидата и счетов с наследованием. 0 отключает лимит. Изменение начинает новую серию сравнения.",
    },
    "max_daily_commission": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 0,
        "max": 100,
        "step": 0.5,
        "desc": "0=без лимита комиссий в день.",
    },
    "daily_loss_halt_pct": {
        "group": "Риск и сайзинг",
        "type": "float",
        "min": 0,
        "max": 0.5,
        "step": 0.01,
        "desc": "0=выкл; стоп входов при -X% баланса за день.",
    },
    "wall_volume_multiplier": {
        "group": "WALL",
        "type": "float",
        "min": 2,
        "max": 50,
        "step": 1,
        "desc": "Стена = объём > медиана × N.",
    },
    "wall_min_age_seconds": {
        "group": "WALL",
        "type": "int",
        "min": 5,
        "max": 600,
        "step": 5,
        "desc": "Мин. возраст стены.",
    },
    "sl_behind_wall_pct": {
        "group": "WALL",
        "type": "float",
        "min": 0.0001,
        "max": 0.02,
        "step": 0.0001,
        "desc": "SL за стеной.",
    },
    "min_sl_distance_pct": {
        "group": "WALL",
        "type": "float",
        "min": 0.001,
        "max": 0.05,
        "step": 0.001,
        "desc": "Пол дистанции SL.",
    },
    "be_threshold_pct": {
        "group": "Выходы",
        "type": "float",
        "min": 0,
        "max": 0.05,
        "step": 0.001,
        "desc": "Прибыль для безубытка.",
    },
    "trail_activation_pct": {
        "group": "Выходы",
        "type": "float",
        "min": 0,
        "max": 0.1,
        "step": 0.001,
        "desc": "Прибыль для старта трейлинга.",
    },
    "trail_atr_mult": {
        "group": "Выходы",
        "type": "float",
        "min": 0.5,
        "max": 10,
        "step": 0.5,
        "desc": "Трейлинг = ATR × N.",
    },
    "trail_min_pct": {
        "group": "Выходы",
        "type": "float",
        "min": 0.001,
        "max": 0.05,
        "step": 0.001,
        "desc": "Мин. отступ трейлинга.",
    },
    "tp_atr_mult": {
        "group": "Выходы",
        "type": "float",
        "min": 1,
        "max": 10,
        "step": 0.5,
        "desc": "TP = ATR × N (WALL).",
    },
    "min_tp_pct": {
        "group": "Выходы",
        "type": "float",
        "min": 0.002,
        "max": 0.1,
        "step": 0.001,
        "desc": "Мин. дистанция TP.",
    },
    "tp_round_number_preference": {
        "group": "Выходы",
        "type": "bool",
        "desc": "Снапить TP к круглому числу.",
    },
    "grace_seconds": {
        "group": "Выходы",
        "type": "float",
        "min": 0,
        "max": 30,
        "step": 1,
        "desc": "Задержка переноса стопа, сек. Защитные выходы работают сразу.",
    },
    "time_stop_seconds": {
        "group": "Выходы",
        "type": "int",
        "min": 0,
        "max": 172800,
        "step": 60,
        "desc": "Тайм-стоп «мёртвых» сделок.",
    },
    "trend_sl_atr_mult": {
        "group": "TREND",
        "type": "float",
        "min": 0.5,
        "max": 10,
        "step": 0.5,
        "desc": "SL = ATR × N.",
    },
    "trend_trail_atr_mult": {
        "group": "TREND",
        "type": "float",
        "min": 0.5,
        "max": 10,
        "step": 0.5,
        "desc": "Трейлинг = ATR × N (после +1%).",
    },
    "trend_tp_pct": {
        "group": "TREND",
        "type": "float",
        "min": 0.002,
        "max": 0.05,
        "step": 0.001,
        "desc": "Пол TP для TREND (доля).",
    },
    "trend_tp_atr_mult": {
        "group": "TREND",
        "type": "float",
        "min": 0.5,
        "max": 10,
        "step": 0.5,
        "desc": "TP = ATR × N (если больше пола).",
    },
    "imbalance_threshold": {
        "group": "TREND",
        "type": "float",
        "min": 0.1,
        "max": 0.95,
        "step": 0.05,
        "desc": "Порог дисбаланса стакана.",
    },
    "imbalance_confirmation_ticks": {
        "group": "TREND",
        "type": "int",
        "min": 1,
        "max": 20,
        "step": 1,
        "desc": "Тиков подтверждения дисбаланса.",
    },
    "adapter_hysteresis_count": {
        "group": "Адаптер",
        "type": "int",
        "min": 1,
        "max": 10,
        "step": 1,
        "desc": "Число циклов для гистерезиса смен стратегии.",
    },
    "canary_fraction": {
        "group": "Адаптер",
        "type": "float",
        "min": 0.01,
        "max": 1.0,
        "step": 0.01,
        "desc": "Фракция риска для canary при малом sample (0.25 = 25%).",
    },
    "adapter_mode": {
        "group": "Адаптер",
        "type": "str",
        "desc": "Режим адаптера: aggressive/balanced/tight/manual",
    },
    "swing_sl_atr_mult": {
        "group": "SWING",
        "type": "float",
        "min": 1,
        "max": 10,
        "step": 0.5,
        "desc": "SL = ATR(1h) × N.",
    },
    "swing_tp_atr_mult": {
        "group": "SWING",
        "type": "float",
        "min": 1,
        "max": 15,
        "step": 0.5,
        "desc": "TP = ATR(1h) × N.",
    },
    "swing_time_stop": {
        "group": "SWING",
        "type": "int",
        "min": 3600,
        "max": 604800,
        "step": 3600,
        "desc": "Тайм-стоп свинга.",
    },
    "swing_risk_mult": {
        "group": "SWING",
        "type": "float",
        "min": 0.1,
        "max": 2,
        "step": 0.05,
        "desc": "Множитель риска SWING.",
    },
    "grid_levels": {
        "group": "GRID",
        "type": "int",
        "min": 2,
        "max": 10,
        "step": 1,
        "desc": "Число уровней сетки.",
    },
    "grid_step_pct": {
        "group": "GRID",
        "type": "float",
        "min": 0.001,
        "max": 0.05,
        "step": 0.001,
        "desc": "Шаг сетки.",
    },
    "grid_tp_mult": {
        "group": "GRID",
        "type": "float",
        "min": 0.5,
        "max": 3,
        "step": 0.1,
        "desc": "TP уровня = шаг × N.",
    },
    "grid_time_stop_seconds": {
        "group": "GRID",
        "type": "int",
        "min": 60,
        "max": 604800,
        "step": 60,
        "desc": "Тайм-стоп GRID.",
    },
    "allow_grid_with_position": {"group": "GRID", "type": "bool", "desc": "Разрешить GRID поверх позиции."},
    "breakout_sl_atr_mult": {
        "group": "BREAKOUT",
        "type": "float",
        "min": 0.5,
        "max": 10,
        "step": 0.5,
        "desc": "SL = ATR × N.",
    },
    "breakout_trail_atr_mult": {
        "group": "BREAKOUT",
        "type": "float",
        "min": 1,
        "max": 10,
        "step": 0.5,
        "desc": "Трейлинг = ATR × N.",
    },
    "breakout_cooldown_seconds": {
        "group": "BREAKOUT",
        "type": "int",
        "min": 60,
        "max": 86400,
        "step": 60,
        "desc": "Пауза после BREAKOUT-сделки.",
    },
    "breakout_time_stop": {
        "group": "BREAKOUT",
        "type": "int",
        "min": 60,
        "max": 172800,
        "step": 60,
        "desc": "Тайм-стоп BREAKOUT.",
    },
    "min_atr_pct_abs": {
        "group": "Фильтры",
        "type": "float",
        "min": 0.0,
        "max": 0.01,
        "step": 0.0002,
        "desc": "Fee-floor: мин ATR для TREND/BREAKOUT.",
    },
    "trading_hours_blacklist": {
        "group": "Фильтры",
        "type": "list",
        "desc": "Часы UTC через запятую, вход запрещён.",
    },
    "max_spread_pct": {
        "group": "Фильтры",
        "type": "float",
        "min": 0.0001,
        "max": 0.01,
        "step": 0.0001,
        "desc": "Макс. спред.",
    },
    "atr_period": {
        "group": "Фильтры",
        "type": "int",
        "min": 2,
        "max": 200,
        "step": 1,
        "desc": "Период ATR.",
    },
    "require_trend_alignment": {
        "group": "Фильтры",
        "type": "bool",
        "desc": "Требовать совпадения тренда 1m+MTF.",
    },
    "mtf_timeframes": {"group": "Фильтры", "type": "list", "desc": "Старшие ТФ через запятую."},
    "mtf_min_confirms": {
        "group": "Фильтры",
        "type": "int",
        "min": 0,
        "max": 2,
        "step": 1,
        "desc": "Сколько старших ТФ подтверждают.",
    },
    "loss_cooldown_seconds": {
        "group": "Фильтры",
        "type": "int",
        "min": 0,
        "max": 600,
        "step": 10,
        "desc": "Пауза пары после убытка.",
    },
    "min_atr_rel": {
        "group": "Фильтры",
        "type": "float",
        "min": 0.1,
        "max": 2,
        "step": 0.1,
        "desc": "Мин. ATR относительно скользящей медианы.",
    },
    "max_atr_rel": {
        "group": "Фильтры",
        "type": "float",
        "min": 1,
        "max": 10,
        "step": 0.5,
        "desc": "Макс. ATR относительно скользящей медианы.",
    },
    "adaptive_enabled": {
        "group": "Адаптер",
        "type": "bool",
        "desc": "Выбор стратегии и риска в режиме AUTO.",
    },
    "min_sample": {
        "group": "Адаптер",
        "type": "int",
        "min": 5,
        "max": 200,
        "step": 5,
        "desc": "Мин. сделок за 72ч для решений.",
    },
    "hysteresis": {
        "group": "Адаптер",
        "type": "int",
        "min": 600,
        "max": 86400,
        "step": 600,
        "desc": "Пауза между сменами режимной стратегии.",
    },
    "commission_maker": {
        "group": "Комиссии",
        "type": "float",
        "min": 0,
        "max": 0.01,
        "step": 0.00001,
        "desc": "Maker.",
    },
    "commission_taker": {
        "group": "Комиссии",
        "type": "float",
        "min": 0,
        "max": 0.01,
        "step": 0.00001,
        "desc": "Taker.",
    },
    "symbols": {
        "group": "Система",
        "type": "list",
        "desc": "Пары через запятую. Применяются БЕЗ перезапуска.",
    },
}


CONFIG_META.update(
    {
        "max_open_positions": dict(
            group="Риск и сайзинг", type="int", min=1, max=50, desc="Лимит открытых позиций."
        ),
        "max_pending_orders": dict(group="Риск и сайзинг", type="int", min=1, max=50, desc="Лимит заявок."),
        "min_reward_risk": dict(
            group="Риск и сайзинг",
            type="float",
            min=0,
            max=5,
            step=0.1,
            desc="Минимум чистая цель / риск до стопа, кроме GRID.",
        ),
        "slippage_bps": dict(
            group="Комиссии",
            type="float",
            min=0,
            max=100,
            step=0.1,
            desc="Проскальзывание на рыночном исполнении, базисные пункты.",
        ),
    }
)
CHOICES = {
    "strategy": ["AUTO", "OFF", "WALL", "TREND", "SWING", "GRID", "BREAKOUT", "PULLBACK", "MEAN_REVERSION"],
    "adapter_mode": ["balanced", "tight", "aggressive", "manual"],
    "allowed_side": ["BOTH", "Buy", "Sell"],
}
for key, choices in CHOICES.items():
    CONFIG_META[key]["choices"] = choices


def validate(payload, pair=False):
    updates = {}
    for key, value in payload.items():
        meta = CONFIG_META.get(key)
        if not meta or (
            pair
            and key
            not in {"strategy", "adapter_mode", "allowed_side", "risk_mult", "trading_hours_blacklist"}
        ):
            raise HTTPException(400, f"Недопустимый параметр: {key}")
        kind = meta["type"]
        ok = False
        if key in CHOICES:
            ok = value in CHOICES[key]
        elif kind == "bool":
            ok = type(value) is bool
        elif kind in ("int", "float"):
            ok = (
                type(value) in (float, int)
                and meta["min"] <= value <= meta["max"]
                and math.isfinite(value)
                and (kind != "int" or int(value) == value)
            )
            if ok and kind == "int":
                value = int(value)
        elif kind == "list" and isinstance(value, list):
            if key == "symbols":
                ok = 0 < len(value) <= 20 and all(
                    isinstance(s, str) and re.fullmatch(r"[A-Z0-9]{1,22}USDT", s) for s in value
                )
            elif key == "trading_hours_blacklist":
                ok = all(type(h) in (int, str) and str(h) in map(str, range(24)) for h in value)
                if ok:
                    value = list(map(int, value))
            elif key == "mtf_timeframes":
                ok = bool(value) and all(t in ("3", "5", "15", "30", "60", "120", "240") for t in value)
            if ok:
                value = list(dict.fromkeys(value))
        if not ok:
            raise HTTPException(400, f"Недопустимое значение: {key}")
        updates[key] = value
    return updates


def init_config_api(config, path):
    _state.update(config=config, path=Path(path), defaults=deepcopy(config))
    if Path(path).exists():
        data = json.loads(Path(path).read_text(encoding="utf-8"))
        pairs = data.pop("pair_overrides", {})
        config.update(validate(data))
        config["pair_overrides"] = validated_pairs(pairs)
        check_config(config)


def validated_pairs(pairs):
    result = {}
    for symbol, values in pairs.items():
        validate({"symbols": [symbol]})
        result[symbol] = validate(values, pair=True)
    return result


def check_config(cfg):
    if cfg["mtf_min_confirms"] > len(cfg["mtf_timeframes"]) or cfg["min_atr_rel"] > cfg["max_atr_rel"]:
        raise HTTPException(400, "Проверьте диапазон ATR и число подтверждений MTF")


def commit_config(changes):
    cfg = _state["config"]
    previous = {k: cfg.get(k) for k, v in changes.items() if cfg.get(k) != v}
    candidate = {**cfg, **changes}
    check_config(candidate)
    path = _state["path"]
    tmp = path.with_suffix(".tmp")
    data = {k: candidate[k] for k in CONFIG_META}
    data["pair_overrides"] = candidate["pair_overrides"]
    if len(data["symbols"])>20:
        data["symbols"]=data["symbols"][:20]
    tmp.write_text(json.dumps(data, ensure_ascii=False, indent=2, allow_nan=False), encoding="utf-8")
    tmp.replace(path)
    cfg.update(changes)
    if _state["on_change"]:
        _state["on_change"](previous)


@router.get("/api/config")
async def get_config():
    return {k: dict(v, value=_state["config"][k]) for k, v in CONFIG_META.items()}


async def apply_changes(changes):
    if "symbols" in changes and symbols_hook:
        await symbols_hook(changes)
    else:
        commit_config(changes)
    return {"ok": True, "restart_required": []}


@router.post("/api/config")
async def set_config(payload: Dict[str, Any]):
    return await apply_changes(validate(payload))


@router.post("/api/config/reset")
async def reset_config():
    return await apply_changes(deepcopy(_state["defaults"]))
