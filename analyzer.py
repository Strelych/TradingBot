# analyzer.py - аналитический движок (v12)
import statistics
import time
from datetime import datetime, timezone


def trendiness(closes):
    if len(closes) < 30:
        return 0.0
    r = [(closes[i] - closes[i - 1]) / closes[i - 1] for i in range(1, len(closes))]
    den = sum(abs(x) for x in r)
    return abs(sum(r)) / den if den > 0 else 0.0


def regime(state, symbol):
    sr = state.support_resistance.get(symbol, {})
    atr_pct = sr.get("atr_pct", 0)
    hist = state.atr_hist.get(symbol, [])
    med = statistics.median(hist) if hist else (atr_pct or 0.001)
    vol_rel = atr_pct / med if med > 0 else 1.0
    tot = state.tick_total.get(symbol, 0)
    wt = state.tick_walls.get(symbol, 0)
    return {
        "min_atr_pct_abs": sr.get("min_atr_pct_abs", FEE_FLOOR_DEFAULT),
        "vol_rel": round(vol_rel, 2),
        "trendiness": round(trendiness(sr.get("closes", [])), 3),
        "wall_share": round(wt / tot, 2) if tot > 0 else 0.0,
        "atr_pct": atr_pct,
    }


# Default fee floor (min_atr_pct_abs). analyzer.recommend uses this to avoid suggesting strategies
# that aren't fee-positive on low-ATR pairs.
FEE_FLOOR_DEFAULT = 0.0016


def recommend(reg):
    """Рекомендация режима с учётом fee-экономики (TASK PR1 4.1).
    Returns (strategy, reason). Possible strategy values: TREND, WALL, SWING, FEE_NEGATIVE.
    - TREND: atr_pct >= fee_floor and trendiness >= 0.15
    - WALL: atr_pct >= fee_floor and wall_share >= 0.5 and trendiness < 0.15
    - SWING: atr_pct >= fee_floor and vol_rel < 0.7
    - FEE_NEGATIVE: atr_pct < fee_floor (avoid trading)
    FLAT без стен не возвращает WALL по умолчанию.
    """
    fee_floor = reg.get("min_atr_pct_abs", FEE_FLOOR_DEFAULT)
    atr_pct = reg.get("atr_pct", 0.0)
    trendiness_v = reg.get("trendiness", 0.0)
    vol_rel = reg.get("vol_rel", 1.0)
    wall_share = reg.get("wall_share", 0.0)

    # Fee-positive pairs
    if atr_pct >= fee_floor:
        if trendiness_v >= 0.15:
            return "TREND", "волатильна, есть трендовость"
        if wall_share >= 0.5 and trendiness_v < 0.15:
            return "WALL", "боковик со стенами"
        if vol_rel < 0.7:
            return "SWING", "низкая волатильность"
        # Otherwise prefer TREND if any mild trend, else SWING as safer default
        if trendiness_v >= 0.10:
            return "TREND", "умеренная трендовость"
        return "SWING", "нейтрально — предпочитаем SWING"
    else:
        # Fee-negative: atr below fee floor — avoid trading
        return "FEE_NEGATIVE", "ATR < fee_floor — избегать торгов"


def breakout_state(kl, max_range_pct, lookback=24, volume_mult=3):
    """Bybit includes the forming candle. Test the previous close against earlier bars only."""
    if not kl or len(kl) < lookback + 2:
        return {"active": False, "side": None, "range_pct": 0, "vol_ratio": 0}
    comp = kl[-lookback - 2 : -2]
    hi = max(float(k[2]) for k in comp)
    lo = min(float(k[3]) for k in comp)
    range_pct = (hi - lo) / lo if lo else 0
    vols = [float(k[5]) for k in comp]
    avgv = sum(vols) / len(vols) if vols else 0
    last = kl[-2]
    vol_ratio = float(last[5]) / avgv if avgv else 0
    close = float(last[4])
    side = None
    if 0 < lo and range_pct <= max_range_pct and vol_ratio >= volume_mult:
        if close > hi:
            side = "Buy"
        elif close < lo:
            side = "Sell"
    return {
        "active": side is not None,
        "side": side,
        "range_pct": round(range_pct, 4),
        "vol_ratio": round(vol_ratio, 2),
        "high": round(hi, 6),
        "low": round(lo, 6),
    }


# rows: 0 pnl,1 gross,2 reason,3 side,4 exit_ts,5 ts,6 mfe,7 mae,8 strategy
def get_rows(db, symbol, hours=72):
    cur = db.cursor()
    t0 = time.time() - hours * 3600
    cur.execute(
        """SELECT pnl,gross_pnl,exit_reason,side,exit_timestamp,timestamp,mfe,mae,strategy
        FROM trades WHERE symbol=? AND exit_timestamp>=? ORDER BY exit_timestamp,id""",
        (symbol, t0),
    )
    return cur.fetchall()


def trade_metrics(rows):
    n = len(rows)
    if n == 0:
        return {"n": 0}
    wins = [r for r in rows if r[0] > 0]
    gross = sum(r[1] for r in rows)
    fees = sum(r[1] - r[0] for r in rows)
    net = sum(r[0] for r in rows)
    losses = [r for r in rows if r[0] <= 0]
    inst = [r for r in losses if (r[4] - r[5]) < 30]
    bg = sum(r[1] for r in rows if r[3] == "Buy")
    sg = sum(r[1] for r in rows if r[3] == "Sell")
    mfe = [r[6] for r in rows if r[6] is not None]
    mae = [r[7] for r in rows if r[7] is not None]
    be = sum(1 for r in rows if r[1] > 0 and r[0] <= 0)
    return {
        "n": n,
        "wr": round(len(wins) / n * 100, 1),
        "gross": round(gross, 3),
        "fees": round(fees, 3),
        "net": round(net, 3),
        "net_per_trade": net / n,
        "inst_stop": round(len(inst) / len(losses), 2) if losses else 0.0,
        "buy_gross": round(bg, 3),
        "sell_gross": round(sg, 3),
        "breakeven": be,
        "avg_mfe": round(sum(mfe) / len(mfe), 4) if mfe else 0.0,
        "avg_mae": round(sum(mae) / len(mae), 4) if mae else 0.0,
    }


def halves(rows):
    if len(rows) < 8:
        return None, None
    rows = sorted(rows, key=lambda r: r[5])
    mid = len(rows) // 2
    return trade_metrics(rows[:mid]), trade_metrics(rows[mid:])


def perf_by_exit(rows):
    groups = {}
    for r in rows:
        groups.setdefault(r[2], []).append(r)
    return {reason: trade_metrics(group) for reason, group in groups.items()}


def perf_by_strategy(rows):
    """Группировка метрик по strategy (колонка 8), НЕ по exit_reason."""
    d = {}
    for r in rows:
        strat = r[8] or "?"  # r[8]=strategy, НЕ r[2]=exit_reason
        d.setdefault(strat, []).append(r)
    return {s: trade_metrics(rs) for s, rs in d.items()}


def strategy_scores(rows, min_n=3):
    out = {}
    VALID = {"WALL", "TREND", "SWING", "GRID", "BREAKOUT", "PULLBACK", "MEAN_REVERSION"}
    for s, pm in perf_by_strategy(rows).items():
        if s not in VALID:
            continue  # whitelist
        if pm["n"] == 0:
            continue
        net_list = [r[0] for r in rows if r[8] == s]
        std = statistics.stdev(net_list) if len(net_list) > 1 else 1.0
        sharpe = statistics.mean(net_list) / std if std > 0 else statistics.mean(net_list)
        out[s] = {
            "n": pm["n"],
            "net": pm["net"],
            "net_per_trade": pm["net_per_trade"],
            "sharpe": round(sharpe, 3),
        }
    return out


def hour_stats(rows, worst=3):
    d = {}
    for r in rows:
        h = datetime.fromtimestamp(r[5], timezone.utc).hour
        a = d.setdefault(h, [0, 0])
        a[0] += r[0]
        a[1] += 1
    lst = [{"h": h, "net": round(v[0], 2), "n": v[1]} for h, v in d.items()]
    lst.sort(key=lambda x: x["net"])
    return lst[:worst]


def quality_score(rows):
    """Оценка качества сделок: комбинация WR, MFE/MAE ratio, commissions/gross."""
    if len(rows) < 5:
        return 0.0

    m = trade_metrics(rows)
    wr = m["wr"] / 100.0  # 0..1
    fees_ratio = m["fees"] / m["gross"] if m["gross"] > 0 else 1.0  # 0..1 (меньше = лучше)

    # Средний MFE/MAE ratio
    mfe_list = [r[6] for r in rows if r[6] is not None and r[6] > 0]
    mae_list = [abs(r[7]) for r in rows if r[7] is not None and r[7] < 0]
    if mfe_list and mae_list:
        avg_mfe = statistics.mean(mfe_list)
        avg_mae = statistics.mean(mae_list)
        capture_ratio = avg_mfe / (avg_mfe + avg_mae) if (avg_mfe + avg_mae) > 0 else 0.5
    else:
        capture_ratio = 0.5

    # Quality Score = WR * (1 - fees_ratio) * capture_ratio
    # Идеал: WR=1.0, fees_ratio=0.0, capture_ratio=1.0 → Score=1.0
    score = wr * (1.0 - min(1.0, fees_ratio)) * capture_ratio
    return round(score, 3)


def decide_strategy(
    scores, reg, bo, current, stale, m=None, h1=None, h2=None, min_sample=20, min_n=3, off_floor=-0.03
):
    """A strategy can only use volatility from its own timeframe."""
    n = m["n"] if m is not None else sum(v["n"] for v in scores.values())
    eligible = {s: v for s, v in scores.items() if v["n"] >= min_n}
    if n >= min_sample and h1 and h2 and max(h1["net_per_trade"], h2["net_per_trade"]) < off_floor:
        return "OFF", 0.0, "обе половины выборки убыточны"
    floor = reg.get("min_atr_pct_abs", FEE_FLOOR_DEFAULT)
    for strategy, signal, vol in (
        ("BREAKOUT", bo.get("active"), reg.get("atr15_pct", reg.get("atr_pct", 0))),
        ("TREND", reg.get("channel"), reg.get("atr60_pct", 0)),
    ):
        if signal and vol >= floor:
            if strategy in eligible and eligible[strategy]["net_per_trade"] <= 0:
                return "OFF", 0.0, "отрицательный результат сигнала за 72 часа"
            risk = 1 if scores.get(strategy, {}).get("n", 0) >= 10 else 0.5
            return strategy, risk, "подтверждённый выход из диапазона"
    rec, reason = recommend(reg)
    if rec == "FEE_NEGATIVE":
        return "OFF", 0.0, reason
    if n < min_sample:
        if rec in eligible and eligible[rec]["net_per_trade"] <= 0:
            return "OFF", 0.0, "отрицательный результат за 72 часа"
        return rec, 0.5, f"мало данных ({n}/{min_sample}) | {reason}"

    candidates = {s: v for s, v in eligible.items() if v["net_per_trade"] > 0 and s != "BREAKOUT"}
    if candidates:
        strategy = max(candidates, key=lambda s: candidates[s]["net_per_trade"])
        best = candidates[strategy]
        return (
            strategy,
            1.0 if best["n"] >= 10 else 0.5,
            f"средний net {best['net_per_trade']:+.4f} (n={best['n']})",
        )
    if rec not in eligible:
        return rec, 0.25, "мало данных по текущему режиму"
    return "OFF", 0.0, "нет подтверждённого положительного результата после комиссий"


def adaptive_rules(m, h1, h2, get, symbol, perf=None):
    """Адаптивные правила выходов (TASK v13 PR1).

    Правила:
    1) SL никогда не win при >=5 попыток -> расширить стоп TREND
    2) MFE≈0 на убытках + WR<30 -> входы мёртвые: ужесточить подтверждение
    3) gross>0, net<=0 -> комиссии съедают: поднять порог трейлинга
    4) trailing gross>0 net<=0 -> дать прибыли дышать
    5) TIME_STOP в минус -> сократить время мёртвых сделок
    """
    out = []
    n = m.get("n", 0)
    if n < 10:
        return out  # гейт ниже для выходов (было 20)

    perf = perf or {}
    sl = perf.get("STOP_LOSS")
    tr = perf.get("TRAILING_STOP")
    ts = perf.get("TIME_STOP")

    # 1) SL никогда не win при >=5 попыток -> расширить стоп TREND
    if sl and sl["n"] >= 5 and sl["wr"] == 0:
        out.append(
            (
                "trend_sl_atr_mult",
                min(4.0, get(symbol, "trend_sl_atr_mult") * 1.25),
                f"SL 0/{sl['n']} побед — расширить стоп TREND",
            )
        )

    # 2) MFE≈0 на убытках + WR<30 -> входы мёртвые: ужесточить подтверждение
    if m.get("avg_mfe", 0) < 0.003 and m.get("wr", 0) < 30:
        out.append(
            (
                "imbalance_confirmation_ticks",
                min(10, get(symbol, "imbalance_confirmation_ticks") + 2),
                "MFE≈0 на убытках — ужесточить подтверждение входа",
            )
        )

    # 3) gross>0, net<=0 -> комиссии съедают: поднять порог трейлинга
    if m.get("gross", 0) > 0 and m.get("net", 0) <= 0:
        out.append(
            (
                "trail_activation_pct",
                min(0.02, get(symbol, "trail_activation_pct") * 1.3),
                "gross>0 net<=0 — трейлинг отдаёт комиссии",
            )
        )

    # 4) trailing gross>0 net<=0 -> дать прибыли дышать
    if tr and tr["n"] >= 3 and tr["gross"] > 0 and tr["net"] <= 0:
        out.append(
            (
                "trend_trail_atr_mult",
                min(6.0, get(symbol, "trend_trail_atr_mult") * 1.2),
                "trailing gross>0 net<=0 — дать прибыли дышать",
            )
        )

    # 5) TIME_STOP в минус -> сократить время мёртвых сделок
    if ts and ts["n"] >= 2 and ts["net"] < 0:
        out.append(
            (
                "time_stop_seconds",
                max(300, int(get(symbol, "time_stop_seconds") * 0.7)),
                "TIME_STOP в минус — сократить тайм-стоп",
            )
        )

    return out[:2]
