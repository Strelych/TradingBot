import asyncio
import time
from copy import deepcopy

import pytest
from fastapi import HTTPException

import analyzer
import config_api
import server as bot
from signals import Signal, signals


@pytest.fixture
def account(tmp_path, monkeypatch):
    cfg = deepcopy(config_api._state["defaults"])
    cfg["symbols"] = ["BTCUSDT"]
    monkeypatch.setattr(bot, "DATA", tmp_path)
    monkeypatch.setattr(bot, "CONFIG", cfg)
    monkeypatch.setattr(
        config_api, "_state", dict(config_api._state, config=cfg, path=tmp_path / "config.json")
    )
    monkeypatch.setattr(bot, "paper_engine", bot.PaperTradingEngine(500))
    monkeypatch.setattr(bot, "state", bot.BotState())
    monkeypatch.setattr(bot.adapter, "KN", tmp_path / "knowledge.db")
    monkeypatch.setattr(bot.adapter, "adapter", bot.adapter.Adapter())
    bot.adapter.adapter.start(bot.state, cfg, bot.get_param, config_api)
    st = bot.state
    st.db_conn, st.db_cursor = bot.init_db()
    bot.restore_account()
    st.ws_connected = True
    st.last_update_time["BTCUSDT"] = time.time()
    st.orderbooks["BTCUSDT"] = dict(bids={99.99: 1}, asks={100.01: 1})
    st.frames["BTCUSDT"] = dict(
        ts=time.time(),
        sr=dict(atr_pct=0.002, atr=0.2, closes=[100] * 20),
        info=dict(tick=0.01, min_value=5, min_qty=0.001, qty_step=0.001),
        channel=("Buy", 99.5),
        atr15=0.4,
        atr60=0.8,
        reg=dict(atr60_pct=0.008, atr15_pct=0.004, vol_rel=1, atr_pct=0.002, trendiness=0.4),
        bo={"active": False},
        mtf={"5": "BULLISH", "15": "BULLISH"},
        trend="BULLISH",
    )
    yield st
    bot.state.db_conn.close()
    bot.adapter.adapter.kn_conn.close()


def place(signal, strategy="TREND"):
    return bot.submit(
        "BTCUSDT", strategy, signal, time.time(), bot.state.frames["BTCUSDT"], 0.0002, 0, 99.99, 100.01
    )


def restart():
    bot.state.db_conn.close()
    bot.state = bot.BotState()
    bot.state.db_conn, bot.state.db_cursor = bot.init_db()
    bot.restore_account()
    return bot.state


@pytest.mark.parametrize("price,side", [(102, "Buy"), (98, "Sell")])
def test_breakout_excludes_signal_and_forming_candle(price, side):
    bars = [[0, 100, 101, 99, 100, 10]] * 24 + [[1, 100, 103, 97, price, 30], [2, 100, 200, 1, 100, 10000]]
    assert analyzer.breakout_state(bars, 0.05)["side"] == side
    assert not analyzer.breakout_state(bars, 0.05, volume_mult=3.1)["active"]
    assert not analyzer.breakout_state(bars, 0.01)["active"]


def test_strategy_signals(account):
    frame = account.frames["BTCUSDT"]
    frame.update(bo=dict(active=True, side="Buy", high=99, low=96), zone=(99.9, 104, "BULLISH", 1))
    for strategy in ["WALL", "TREND", "SWING", "BREAKOUT", "GRID"]:
        frame["bo"]["active"] = strategy == "BREAKOUT"
        proposals = list(
            signals(strategy, bot.CONFIG, 99.99, 100.01, frame, 0.6, 6, [dict(side="bid", price=99.95)])
        )
        assert proposals
        assert all(p.side == "Buy" and p.sl < p.entry < p.tp for p in proposals)


@pytest.mark.parametrize(
    "side,entry,sl,tp,exit_px", [("Buy", 100.01, 99, 102, 102), ("Sell", 99.99, 101, 98, 98)]
)
def test_restore_and_net(account, side, entry, sl, tp, exit_px):
    assert place(Signal(side, entry, sl, tp, "test", market=True)) is None
    pos = account.open_positions["BTCUSDT"]
    cash = bot.paper_engine.balance
    account.demo_step = 42
    asyncio.run(bot.api_stop())
    st = restart()
    assert not st.is_trading
    assert st.demo_step == 42
    assert st.open_positions["BTCUSDT"] == pos
    assert bot.paper_engine.balance == cash
    bot.finalize_close("BTCUSDT", pos, exit_px, "TAKE_PROFIT")
    net, gross = st.db_conn.execute("SELECT pnl,gross_pnl FROM trades").fetchone()
    assert gross > net > 0
    assert st.daily_commission == pytest.approx(gross - net)
    assert bot.paper_engine.balance == pytest.approx(500 + net)
    st = restart()
    assert st.daily_trades == 1 and not st.open_positions
    assert st.daily_commission == pytest.approx(gross - net)
    assert bot.paper_engine.balance == pytest.approx(500 + net)


def test_losing_exit_during_grace_and_no_stale_fills(account):
    assert not place(Signal("Buy", 100.01, 99, 102, "test", market=True))
    account.orderbooks["BTCUSDT"] = dict(bids={98: 1}, asks={98.01: 1})
    account.last_update_time["BTCUSDT"] = 0
    bot.tick(time.time())
    assert account.open_positions
    account.last_update_time["BTCUSDT"] = time.time()
    bot.tick(time.time())
    assert not account.open_positions
    assert account.stats["total_pnl"] < 0
    assert account.cooldown_until["BTCUSDT"] > time.time()


def test_grid_reservations_cannot_duplicate_or_leak(account):
    bot.CONFIG["strategy"] = "GRID"
    bot.CONFIG["max_open_positions"] = 2
    for _ in range(3):
        bot.tick(time.time())
    assert len(account.pending_orders) == 2
    assert len({p.grid_level for p in account.pending_orders}) == 2
    assert account.daily_commission == 0
    assert bot.paper_engine.balance < 500
    asyncio.run(bot.api_stop())
    assert not account.pending_orders
    assert bot.paper_engine.balance == pytest.approx(500)
    asyncio.run(bot.api_start())
    bot.tick(time.time())
    assert account.pending_orders
    restart()
    assert bot.paper_engine.balance == pytest.approx(500)


def test_fee_and_risk_limits(account):
    assert place(Signal("Buy", 100.01, 99, 100.05, "test", market=True))
    assert not account.open_positions
    bot.CONFIG.update(max_total_notional=120, max_notional=110)
    assert bot.compute_size("BTCUSDT", 100, 0.5, 1) <= 1.1
    assert bot.compute_size("BTCUSDT", 100, 2, 0) == 0
    assert bot.compute_size("BTCUSDT", 100, 2, 1) * 2.22 <= 5
    account.stats["daily_pnl"] = -15
    assert place(Signal("Buy", 100.01, 99, 102, "test", market=True))
    assert bot.paper_engine.balance == 500


def test_auto_single_risk_and_manual_off(account):
    f = account.frames["BTCUSDT"]
    bot.adapter.adapter.evaluate("BTCUSDT", f["reg"], f["bo"])
    assert bot.eff_risk_mult("BTCUSDT", "TREND") == 0.25
    asyncio.run(bot.api_pair_set("BTCUSDT", dict(strategy="OFF", risk_mult=0)))
    bot.adapter.adapter.evaluate("BTCUSDT", f["reg"], {"active": True})
    assert bot.active_strategy("BTCUSDT") == "OFF"
    assert bot.eff_risk_mult("BTCUSDT", "BREAKOUT") == 0
    assert not account.open_positions


def test_config_atomic_reset_and_hot_symbols(account):
    with pytest.raises(HTTPException):
        asyncio.run(config_api.set_config({"leverage": 5, "max_notional": -1}))
    assert bot.CONFIG["leverage"] == 10
    asyncio.run(config_api.set_config({"symbols": ["ETHUSDT"], "trading_hours_blacklist": ["1", "15"]}))
    assert list(account.orderbooks) == ["ETHUSDT"]
    assert bot.CONFIG["trading_hours_blacklist"] == [1, 15]
    asyncio.run(config_api.reset_config())
    assert bot.CONFIG == config_api._state["defaults"]
    assert set(account.orderbooks) == set(bot.CONFIG["symbols"])


def test_auto_breakout_is_opt_in(account):
    adapter = bot.adapter.adapter
    reg = dict(atr_pct=0.0001, atr15_pct=0.006)
    bo = dict(active=True, side="Buy")
    adapter.evaluate("BTCUSDT", reg, bo)
    assert bot.active_strategy("BTCUSDT") == "OFF"
    asyncio.run(config_api.set_config({"auto_breakout": True}))
    adapter.evaluate("BTCUSDT", reg, bo)
    assert bot.active_strategy("BTCUSDT") == "BREAKOUT"
    assert bot.eff_risk_mult("BTCUSDT", "BREAKOUT") == 0.25


def test_trend_needs_completed_channel(account):
    frame = account.frames["BTCUSDT"]
    frame["channel"] = None
    assert not list(signals("TREND", bot.CONFIG, 99.99, 100.01, frame, 0.6, 6, []))
    result = analyzer.halves([(-1, 0, "STOP_LOSS", "Buy", 100, 90, 0, 0, "TREND")] * 12)
    assert all(half["net_per_trade"] == -1 for half in result)


def test_manual_does_not_bypass_gate(account):
    import market, research
    from types import SimpleNamespace

    account.market = market.Market(bot.DATA, SimpleNamespace(level=0, heavy=True))
    account.lab = research.Lab(account.db_conn, account.market)
    bot.CONFIG["strategy"] = "TREND"
    assert place(Signal("Buy", 100.01, 99, 102, "test", market=True))
    assert not account.open_positions
    assert bot.paper_engine.balance == 500


def practice_setup(account, now):
    import market, research, storage

    s = "BTCUSDT"
    account.start_time = now
    account.store = storage.Store(bot.DATA)
    account.store.heavy = True
    account.store.level = 0
    account.auto_pairs = True
    account.market = market.Market(bot.DATA, account.store)
    account.market.universe = dict(day=int(now // 86400) * 86400, verified=True, symbols=[s])
    account.market.metrics[s] = dict(ts=now)
    account.lab = research.Lab(account.db_conn, account.market)
    account.frames[s]["reg"].update(adx=35, slope=0.01, percentile=0.7)
    bot.CONFIG["paper_exploration"] = True
    return s


def test_practice_market_entry_and_exit_no_qualification(account):
    now = time.time()
    s = practice_setup(account, now)
    bot.tick(now)
    p = account.open_positions[s]
    assert 0 < p["meta"]["risk"] <= 0.001 * 500
    assert p["meta"]["lane"] == "practice"
    assert not account.lab.approved
    assert not account.lab.winner(s, now)["eligible"]
    assert not any(t["candidate"] for t in account.lab.open.values())
    account.orderbooks[s] = dict(bids={95: 1}, asks={95.01: 1})
    bot.tick(now + 1)
    assert not account.open_positions and account.stats["total_trades"] == 1
    assert account.db_conn.execute("SELECT SUM(candidate) FROM trials").fetchone()[0] == 0
    report = asyncio.run(bot.research_report())
    assert len(report["progress"]) == 14 and report["practice"]
    trend = next(x for x in report["progress"] if x["strategy"] == "TREND" and x["side"] == "Buy")
    assert trend["count"] == 1 and trend["net"] < 0 and not trend["approved"]


@pytest.mark.parametrize("block", ["stop", "stale", "unverified", "strict", "manual_off", "pause", "spread"])
def test_practice_obeys_controls(account, block):
    now = time.time()
    s = practice_setup(account, now)
    if block == "stop":
        account.guard["halted"] = True
    elif block == "stale":
        account.market.metrics[s]["ts"] -= 200
    elif block == "unverified":
        account.market.universe["verified"] = False
    elif block == "strict":
        bot.CONFIG["paper_exploration"] = False
    elif block == "manual_off":
        bot.CONFIG["strategy"] = "OFF"
    elif block == "pause":
        account.is_trading = False
    else:
        account.orderbooks[s] = dict(bids={99: 1}, asks={101: 1})
    bot.tick(now)
    assert not account.open_positions and not account.pending_orders
    assert not account.loop_errors


def test_practice_grid_and_strict_switch(account):
    now = time.time()
    s = practice_setup(account, now)
    account.frames[s]["reg"].update(adx=15, slope=0)
    account.frames[s]["channel"] = None
    account.lab.signature = bot.validation.signature(bot.CONFIG)
    old = account.lab.signature
    bot.tick(now)
    assert len(account.pending_orders) == 1
    assert account.pending_orders[0].strategy == "GRID"
    bot.CONFIG["paper_exploration"] = False
    bot.settings_changed()
    assert account.lab.signature == old
    assert not account.pending_orders and not account.lab.winner(s, now)
    assert bot.paper_engine.balance == pytest.approx(500)


def test_panel_distinguishes_research_from_blocked_entry(account):
    import market
    import research
    from types import SimpleNamespace

    now = time.time()
    symbol = "BTCUSDT"
    account.store = SimpleNamespace(level=0, heavy=True)
    account.market = market.Market(bot.DATA, account.store)
    account.lab = research.Lab(account.db_conn, account.market)
    info = bot.process_tick(symbol, now)
    assert info["entry_state"] == "observing"
    assert info["strat_active"] == "OFF" and info["calc_qty"] == 0
    assert bot.AWAITING_VALIDATION in info["status"]
    assert bot.paper_engine.balance == 500

    account.guard["halted"] = True
    info = bot.process_tick(symbol, now + 1)
    assert info["entry_state"] == "blocked" and "стоп по просадке" in info["status"]
    stale = bot.process_tick(symbol, now + 10)
    assert stale["entry_state"] == "blocked" and "стакана" in stale["status"]


def test_panel_reports_actual_contract_minimum(account, monkeypatch):
    bot.CONFIG["strategy"] = "TREND"
    account.frames["BTCUSDT"]["info"]["min_value"] = 1_000_000
    monkeypatch.setattr(bot, "signals", lambda *args: [])
    now = time.time()
    assert bot.process_tick("BTCUSDT", now)["entry_state"] == "waiting"
    sig = Signal("Buy", 100.01, 99, 102, "test", market=True)
    monkeypatch.setattr(bot, "signals", lambda *args: [sig])
    info = bot.process_tick("BTCUSDT", now + 1)
    assert info["entry_state"] == "blocked" and "минимума контракта" in info["status"]
    assert not account.open_positions


def test_drawdown_latch_saved_and_stop_still_works(account):
    assert not place(Signal("Buy", 100.01, 99, 102, "test", market=True))
    account.guard["peak"] = 700
    account.orderbooks["BTCUSDT"] = dict(bids={98: 1}, asks={98.01: 1})
    bot.tick(time.time())
    assert not account.open_positions
    st = restart()
    assert st.guard["halted"]
    with pytest.raises(HTTPException):
        asyncio.run(bot.api_start())


@pytest.mark.parametrize(
    "side,trend,level,regime",
    [("Buy", "BULLISH", 99.5, "bull"), ("Sell", "BEARISH", 100.5, "bear")],
)
def test_admitted_direction_can_trade_and_exit_under_disk_pressure(
    account, side, trend, level, regime
):
    import market, research, storage

    now = time.time()
    s = "BTCUSDT"
    account.start_time = now
    account.store = storage.Store(bot.DATA)
    account.store.heavy = True
    account.store.level = 0
    account.market = market.Market(bot.DATA, account.store)
    account.market.universe = dict(
        day=int(now // 86400) * 86400, verified=True, symbols=[s]
    )
    account.market.metrics[s] = dict(ts=now)
    account.lab = lab = research.Lab(account.db_conn, account.market)
    lab.checked = now
    lab.approved["TREND", side] = True
    lab.samples["TREND", side, regime].extend([(s, 12, 1.0)] * 150)
    frame = account.frames[s]
    frame.update(channel=(side, level), trend=trend, mtf={"5": trend, "15": trend})
    frame["reg"].update(adx=35, slope=0.01 if side == "Buy" else -0.01, percentile=0.7)
    bot.tick(now)
    assert account.open_positions[s]["side"] == side
    assert account.last_book[s]["entry_state"] == "accepted"
    assert account.open_positions[s]["meta"]["risk"] <= 3.75
    account.store.level = 95
    account.store.heavy = False
    px = 95 if side == "Buy" else 105
    account.orderbooks[s] = dict(bids={px: 1}, asks={px + 0.01: 1})
    bot.tick(now + 1)
    assert not account.open_positions
    assert account.last_book[s]["entry_state"] == "managed"
    assert account.stats["total_pnl"] < 0


@pytest.mark.parametrize("side,quote", [("Buy", 100.01), ("Sell", 99.99)])
def test_pending_quote_uses_executable_side_and_expires(account, side, quote):
    po = bot.PendingOrder(1, "BTCUSDT", side, 100, 1, "test", 10, 0, 100, 99, 102, "GRID")
    assert po.to_dict()["current_price"] == quote
    account.orderbooks["BTCUSDT"] = dict(bids={100.99: 1}, asks={101.01: 1})
    assert po.to_dict()["current_price"] == pytest.approx(quote + 1)
    assert po.to_dict()["price"] == 100
    account.last_update_time["BTCUSDT"] = 0
    assert po.to_dict()["current_price"] is None


def test_partial_limit_releases_unused_reserve(account):
    order = bot.paper_engine.place_limit_order("BTCUSDT", "Buy", 1, 100, 2)
    po = bot.PendingOrder(
        1, "BTCUSDT", "Buy", 100, 1, "test", **order, sl=99, tp=102, strategy="SWING"
    )
    po.meta = {"risk": 1.5}
    levels = {"asks": {99.98: 0.25, 99.99: 0.25, 100.01: 10}}
    assert bot.limit_fill(po, levels, account.frames["BTCUSDT"]["info"])
    assert po.qty == 0.5 and po.meta["risk"] == 0.75
    assert bot.paper_engine.balance == pytest.approx(500 - po.margin - po.commission)
    assert not bot.limit_fill(po, levels, account.frames["BTCUSDT"]["info"])
