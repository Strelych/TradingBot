import time
import json

import pytest

import adaptive
import learning
import risk
import research
import market
import storage
import validation
import server as bot
import test_engine

account = test_engine.account

S = "BTCUSDT"


def setup(st, now):
    st.start_time = now
    st.store = storage.Store(bot.DATA)
    st.store.level = 0
    st.store.heavy = True
    st.market = market.Market(bot.DATA, st.store)
    st.market.manual = True
    st.market.metrics[S] = dict(ts=now)
    st.lab = research.Lab(st.db_conn, st.market)
    bot.CONFIG.update(strategy="AUTO", paper_exploration=True)
    st.lab.signature = validation.signature(bot.CONFIG, True)
    st.league = adaptive.League(bot, st, now)
    st.is_trading = True
    st.frames[S]["reg"].update(adx=35, slope=0.01, percentile=0.7)
    return st.league


def trigger(st, now):
    for i in range(3):
        t = now + i * 6
        st.frames[S].update(ts=t, minute=100 + i)
        st.last_update_time[S] = t
        bot.tick(t)


def test_live_books_and_recovery(account):
    now = time.time() - 15
    a = setup(account, now)
    try:
        trigger(account, now)
        assert not account.loop_errors
        p = account.open_positions[S]
        assert p["meta"]["risk"] <= 0.5
        assert not a.books["candidate"].open_positions
        for b in [a.books["control"], a.shadows["shadow:BTCUSDT:TREND:0"]]:
            q = b.open_positions[S]
            for k in ("qty", "sl", "tp", "entry_price", "entry_commission", "atr"):
                assert p[k] == q[k]
            assert b.engine.balance == bot.paper_engine.balance
        for path in (
            "intelligence",
            "experiments",
            "decisions",
            "performance",
            "learning/status",
        ):
            json.dumps(a.api(path), allow_nan=False)
    finally:
        a.close()
    b = setup(account, now + 13)
    try:
        assert b.version == a.version and b.shadows
        assert b.books["control"].open_positions[S]["qty"] == p["qty"]
        account.last_update_time[S] = now + 14
        account.orderbooks[S] = dict(asks={95.01: 12}, bids={95: 12})
        bot.tick(now + 14)
        assert not account.open_positions and not account.loop_errors
    finally:
        b.close()
    net = account.stats["total_pnl"]
    assert net < 0 and b.books["control"].stats["total_pnl"] == pytest.approx(net)
    row = account.db_conn.execute(
        "SELECT net_r,cost_r,valid FROM trials WHERE strategy='TREND'"
    ).fetchone()
    assert row[2] and row[1] > 0 and row[0] * p["meta"]["risk"] == pytest.approx(net)


def test_roll_back(account):
    now = time.time()
    a = setup(account, now)
    try:
        a.promoted = True
        a.books["candidate"].guard["halted"] = True
        a.review(now)
        assert a.rejected and not a.promoted
    finally:
        a.close()


def test_risk_limits():
    assert [risk.adaptive_budget(d / 100) for d in (0, 2, 3, 4, 5)] == [
        0.001,
        0.00075,
        0.0005,
        0.00025,
        0,
    ]

    def order(exposures):
        return risk.plan(
            "A",
            "Buy",
            100,
            99,
            1,
            100,
            0.001,
            500,
            0.015,
            0.1,
            10,
            exposures,
            {},
            adaptive=True,
        )

    assert order([])["risk"] == 0.5
    assert not order([("B", 1, 5)])
    g = {}
    for loss in (5, 0, 25, 0):
        risk.mark(dict(initial_balance=500, total_pnl=-loss, daily_pnl=-loss), [], g)
        assert g["daily"]
    assert g["halted"]


def test_no_future():
    data = [
        (t, e, json.dumps(dict(strategy="TREND")), 1, 0, 0, 0.1)
        for t, e in [(1, 3), (2, 4), (5, 11), (12, 15), (16, 19)]
    ]
    fit, test = learning.split_rows(data, [16], 10)
    assert [r[:2] for r in fit + test] == [(1, 3), (12, 15)]


def test_regime():
    p = {}
    for t in (10, 10, 11, 11):
        p = adaptive.regime(p, t, "bull")
        assert p["regime"] == "uncertain"
    assert adaptive.regime(p, 12, "bull")["regime"] == "bull"
    for r in ("illiquid", "panic", "high_vol"):
        assert adaptive.regime(p, 11, r)["regime"] == r
    for t in (20, 21, 22):
        p = adaptive.regime(p, t, "range")
    assert p["regime"] == "range"


def test_gate_and_stress():
    a = dict(independent=100, active=20, net=12, profit=22, loss=10, dd=0.02, cost=10)
    report = dict(
        candidate=a,
        control=dict(net=1, dd=0.03),
        ready=0.95,
        days=[dict(candidate=0.4, control=0.03)] * 30,
    )
    assert adaptive.admission(report, 5)["passed"]
    assert not adaptive.admission(dict(report, days=report["days"][:-1]))["passed"]
    for change in (
        dict(net=-1),
        dict(dd=0.05),
        dict(cost=25),
        dict(active=19),
        dict(independent=99),
    ):
        assert not adaptive.admission(dict(report, candidate=dict(a, **change)))[
            "passed"
        ]
    report["days"] = [dict(candidate=(-1) ** i, control=0) for i in range(30)]
    assert not adaptive.admission(report)["passed"]


def test_direction_guard():
    rows = [(i, "A", "bear", -1) for i in range(50)]
    assert adaptive.direction(rows[:20], {}, 20)["scale"] == 0.5
    g = adaptive.direction(rows, {}, 50)
    assert g["paused"]
    assert (
        adaptive.direction(
            rows + [(i, "A", "bull", 1) for i in range(51, 101)], g, 101
        )["scale"]
        == 1
    )


def test_investor_projection():
    from investor.export import snapshot

    d = snapshot(
        dict(
            health=dict(
                paper=True,
                feed="bybit",
                ws_connected=True,
                last_tick_age=0,
                risk_halt=False,
                practice=True,
            ),
            stats=dict(start_time=0, password="secret"),
            is_trading=True,
            open_positions=[dict(current_pnl=1, meta="secret")],
            pending_orders=[],
        ),
        dict(equity=500, dd=0, curve=[], candidate="secret"),
        [],
        dict(progress=[dict(strategy="A", admin="secret")]),
    )
    assert "secret" not in json.dumps(d) and d["equity"] == 500
