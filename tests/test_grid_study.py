import asyncio
import json
import time
from copy import deepcopy

import pytest

import grid_study as grid
import server as bot
import test_adaptive
import test_engine

account = test_engine.account
S = "BTCUSDT"


@pytest.fixture
def study(account):
    a = test_adaptive.setup(account, time.time())
    account.frames[S].update(trend="FLAT")
    account.frames[S]["reg"].update(regime="level", adx=12)
    account.frames[S]["sr"]["atr_pct"] = 0.0007
    observer = grid.Observer(a)
    assert not observer.error
    account.grid = observer
    try:
        yield observer.study
    finally:
        account.grid.close()
        a.close()


def step(g, seconds, imb=0.1, mid=100, size=5):
    now = g.source.now + seconds
    st = g.main
    st.frames[S]["ts"] = st.last_update_time[S] = st.lab.last[S] = now
    st.market.metrics[S]["ts"] = now
    st.orderbooks[S] = dict(bids={mid - 0.01: size}, asks={mid + 0.01: size})
    st.lab.ranks[S] = dict(
        ts=now,
        regime="level",
        features=dict(imbalance=imb),
        candidates=[
            dict(
                strategy="GRID",
                level=1,
                practice=True,
                side="Buy" if imb >= 0 else "Sell",
            )
        ],
    )
    g.tick(now)
    return g.report()["variants"]


def test_grid_can_continue_past_daily_trade_limit(study):
    g = study
    for b in g.books.values():
        b.daily_trades = 30
    assert all(not row["placed"] for row in step(g, 0).values())
    asyncio.run(bot.config_api.set_config({"research_daily_trade_limit": 0}))
    rows = step(g, 5)
    assert [rows[k]["pending"] for k in grid.VARIANTS] == [1, 1, 1, 4]
    assert all(row["daily_trade_limit"] == 0 for row in rows.values())
    step(g, 10, mid=99.5)
    rows = step(g, 15, mid=100.3)
    assert all(row["daily_trades"] >= 31 for row in rows.values())
    assert bot.daily_trade_limit(g.source.books["control"]) == 30
    assert bot.daily_trade_limit(g.source.books["candidate"]) == 30


def test_sticky_and_frozen(study):
    g = study
    a = g.source
    before = json.dumps(a.dump(), sort_keys=True)
    journal = list(a.events)
    original = bot.paper_engine.balance
    v = step(g, 0)
    assert [v[k]["pending"] for k in grid.VARIANTS] == [1, 1, 1, 4], v
    for k, b in g.books.items():
        assert sum(p.meta["risk"] for p in b.pending_orders) <= 0.5
        assert b.pending_orders[0].price == (99.6 if k in ("base", "A") else 99.8)
    v = step(g, 5, -0.05)
    assert v["base"]["cancelled"] == 1 and not v["A"]["cancelled"]
    for t in (10, 15, 20, 25):
        v = step(g, t, -0.65)
    assert v["A"]["reasons"] == {"подтверждённый разворот": 1}
    assert g.books["A"].pending_orders[0].side == "Sell"
    g.main.frames[S]["bo"]["active"] = True
    v = step(g, 30)
    assert all(not x["pending"] for x in v.values())
    assert a.events == journal and json.dumps(a.dump(), sort_keys=True) == before
    assert bot.paper_engine.balance == original and not a.main.pending_orders
    assert (
        not a.main.open_positions
        and not a.main.db_conn.execute("SELECT * FROM trials").fetchall()
    )


@pytest.mark.parametrize("sign", [1, -1])
def test_volume_marks_costs(study, sign):
    g = study
    before = list(g.source.events)
    step(g, 0, sign * 0.1)
    b = g.books["C"]
    size = b.pending_orders[0].qty
    v = step(g, 5, sign * 0.1, 100 - sign * 0.5, size)
    assert v["C"]["filled"] == 1 and v["C"]["cancelled"] == 1
    assert v["C"]["reasons"] == {"недостаточно объёма": 1}
    assert v["B"]["filled"] == 1 and v["B"]["trades"] == 0
    assert next(iter(g.main.orderbooks[S]["asks"].values())) == size
    for t in range(10, 70, 5):
        v = step(g, t, sign * 0.1, 100 + sign * 0.2)
    r = v["B"]
    assert r["trades"] == 1 and r["net"] > r["stress"] and r["avg_r"] > 0
    assert r["move30"][1] == r["move60"][1] == 1
    assert r["move30"][0] > 0
    assert r["equity"] == pytest.approx(500 + r["net"])
    assert g.source.events == before and not g.main.open_positions
    assert g.main.db_conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 0


def test_recovery_gap_and_risk(study):
    g = study
    step(g, 0)
    step(g, 5, mid=99.75)
    assert g.books["B"].open_positions
    before = deepcopy(g.report())
    g.main.grid.close()
    g.main.grid = grid.Observer(g.source)
    h = g.main.grid.study
    assert h.report() == before
    assert h.books["B"].open_positions == g.books["B"].open_positions
    h.books["A"].guard["halted"] = True
    v = step(h, 25)
    assert v["A"]["halted"] and not v["A"]["pending"]
    assert v["C"]["reasons"]["разрыв данных"] == 3
    assert h.report()["gaps"] == 1
    json.dumps(h.report(), allow_nan=False)


def test_unsafe_immediate_and_fault_isolation(study, monkeypatch):
    g = study
    step(g, 0)
    g.main.frames[S]["reg"]["regime"] = "illiquid"
    v = step(g, 1, mid=99.5)
    assert all(not x["pending"] and not x["filled"] for x in v.values())

    def broken(now):
        raise ValueError("observer failure")

    monkeypatch.setattr(g, "tick", broken)
    g.main.grid.tick(g.now + 1)
    assert g.main.grid.report()["error"] and not g.source.fault
    assert g.main.is_trading and not g.main.loop_errors


def test_no_repeat_on_same_sample():
    history = []
    for t in [1, 6, 11, 16, 16, 16]:
        grid.sample(history, t, -0.2)
    assert not grid.confirmed(history, "Sell")
    grid.sample(history, 21, -0.2)
    assert grid.confirmed(history, "Sell")
    grid.sample(history, 40, -0.2)
    assert not grid.confirmed(history, "Sell")


def test_partial_and_stop(study):
    g = study
    step(g, 0)
    b = g.books["C"]
    qty = b.pending_orders[0].qty
    v = step(g, 5, mid=99.75, size=qty * 0.8)
    p = next(iter(b.open_positions.values()))
    assert v["C"]["partial"] == 1 and p["qty"] < qty
    assert p["meta"]["risk"] < 0.125
    step(g, 10, mid=98)
    assert b.stats["total_pnl"] < 0 and not b.pending_orders


def test_retirement_does_not_extend_universe(study):
    g = study
    step(g, 0)
    step(g, 5, mid=99.75)
    assert g.books["C"].open_positions
    g.main.grid.retire({S}, g.now)
    assert not g.main.grid.error
    assert not any(b.pending_orders or b.open_positions for b in g.books.values())
    assert g.books["C"].stats["total_trades"] == 1
    assert g.source.held() == set()


def test_hook_and_journal(study):
    g = study
    g.main.frames[S]["reg"].update(slope=0.0001, percentile=0.4)
    test_adaptive.trigger(g.main, g.now)
    assert not g.main.loop_errors and not g.main.grid.error
    assert g.report()["last"] == g.source.now
    assert not any(e[2] in grid.VARIANTS for e in g.source.events)
