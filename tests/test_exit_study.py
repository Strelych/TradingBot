import gzip
import json
import sqlite3
import time
from copy import deepcopy
from contextlib import closing

import pytest
import server as bot
import exit_study as study
import test_adaptive
import test_engine
from signals import Signal

account = test_engine.account
S = "BTCUSDT"


def position(side="Buy"):
    sign = 1 if side == "Buy" else -1
    return dict(
        symbol=S,
        side=side,
        strategy="PULLBACK",
        entry_price=100,
        qty=2,
        notional=200,
        initial_sl=100 - sign,
        sl=100 - sign,
        tp=100 + 5 * sign,
        timestamp=10,
        entry_commission=0.2,
        atr=0.25,
        mfe=0,
        mae=0,
        meta=dict(stop_rule="STOP_LOSS", risk=2),
    )


@pytest.mark.parametrize("side,sign", [("Buy", 1), ("Sell", -1)])
def test_stop_rule_is_last_change(account, side, sign):
    p = position(side)
    assert bot.manage_position(p, 100 + sign * 0.4, 0.25, 20) is None
    assert p["meta"]["stop_rule"] == "BREAKEVEN_STOP"
    assert (
        bot.manage_position(deepcopy(p), 100 - sign * 0.1, 0.25, 21) == "BREAKEVEN_STOP"
    )
    bot.manage_position(p, 100 + sign * 2, 0.25, 22)
    assert p["meta"]["stop_rule"] == "TRAILING_STOP"
    assert bot.manage_position(p, 100 + sign * 0.3, 0.25, 23) == "TRAILING_STOP"
    assert bot.manage_position(position(side), 100 - sign * 2, 0.25, 23) == "STOP_LOSS"


def test_stop_persistence_and_fill(account):
    p = Signal("Buy", 100.01, 99, 104, "test", market=True)
    assert not test_engine.place(p, "PULLBACK")
    live = account.open_positions[S]
    bot.manage_position(live, 100.45, 0.2, live["timestamp"] + 10)
    account.save_stats()
    recovered = test_engine.restart()
    m = recovered.open_positions[S]["meta"]
    assert m["stop_rule"] == "BREAKEVEN_STOP"
    bot.manage_exits(S, time.time() + 20, None, 100.18, 100.20)
    label, meta, execution = recovered.db_conn.execute(
        "SELECT exit_reason,meta,exit_price FROM trades"
    ).fetchone()
    event = json.loads(meta)["stop_execution"]
    assert label == "BREAKEVEN_STOP" and event["stop"] == m["stop_price"]
    assert (
        event["fill"] == execution < event["trigger"]
        and event["ts"] > m["stop_changed_at"]
    )


@pytest.mark.parametrize("side,sign", [("Buy", 1), ("Sell", -1)])
def test_partial_charges_and_funding(account, side, sign):
    p = position(side)
    g = dict(
        qty=2,
        risk=2,
        notional=200,
        visible=10,
        info=dict(min_qty=0.1, min_value=5, qty_step=0.1),
    )
    first = 100 + sign * 1.1
    metric = dict(funding=0.001, mark=100, next_funding=16)
    assert study.advance(bot, g, p, "steps", 15, first, first, 0.25, metric) is None
    assert p["qty"] == 1
    last = 100 - sign * 0.1
    v = study.advance(bot, g, p, "steps", 17, last, last, 0.25, {})
    exit_side = "Sell" if sign > 0 else "Buy"
    fills = bot.market_price(first, exit_side) + bot.market_price(last, exit_side)
    assert v["net"] == pytest.approx(
        sign * (fills - 200) - 0.2 - fills * 0.001 - sign * 0.1
    )
    assert v["partial"] and v["stress"] < v["r"]
    g["visible"] = 0.5
    p = position(side)
    study.partial(bot, g, p, first, first, 15)
    assert p["qty"] == 2
    g["visible"] = 10
    g["info"]["min_qty"] = 2
    study.partial(bot, g, p, first, first, 15)
    assert p["qty"] == 2


def test_observer_does_not_change_frozen_experiment(account):
    t = time.time() - 15
    a = test_adaptive.setup(account, t)
    account.study = o = study.Observer(a)
    old = (a.version, a.start, a.signature, a.variants)
    try:
        test_adaptive.trigger(account, t)
        assert not o.error and o.report()["active"]
        assert o.report()["funnel"]
        pos = a.shadows["shadow:BTCUSDT:TREND:0"].open_positions[S]
        uid = pos["meta"]["decision"]
        g = o.study.data["active"][uid]
        before = deepcopy(pos)
        assert g["risk"] == pos["meta"]["risk"]
        for p in g["copies"].values():
            assert p["sl"] == pos["sl"] and p["qty"] == pos["qty"]
            p["meta"]["test"] = True
        assert pos == before
        o.close()
        account.study = o = study.Observer(a)
        assert uid in o.study.data["active"]
        account.last_update_time[S] = t + 14
        account.orderbooks[S] = dict(asks={95.01: 12}, bids={95: 12})
        bot.tick(t + 14)
        assert not o.error
        assert (a.version, a.start, a.signature, a.variants) == old
        assert a.books["candidate"].stats["total_trades"] == 0
        assert a.books["control"].stats["total_trades"] == 1
        assert o.report()["complete"] >= 1
        assert (
            o.report()["variants"]["advisor"]["n"]
            == o.report()["variants"]["base"]["n"]
        )
    finally:
        o.close()
        a.close()
    with closing(sqlite3.connect(o.study.path)) as db:
        results = json.loads(
            gzip.decompress(
                db.execute("SELECT body FROM pairs WHERE uid=?", (uid,)).fetchone()[0]
            )
        )["results"]
        for k in study.RULES:
            assert results[k]["net"] == pytest.approx(results["base"]["net"])
        assert results["vip0"]["net"] > results["base"]["net"]
    assert (
        account.db_conn.execute(
            "SELECT count(*) FROM trials WHERE strategy='TREND'"
        ).fetchone()[0]
        == 1
    )
    assert account.db_conn.execute("SELECT count(*) FROM trades").fetchone()[0] == 1


def test_advisor_uses_completed_groups_only():
    rows = [
        {
            k: dict(r=0.2 if k == "buffer" else -0.2, stress=0.1)
            for k in [*study.RULES, "base"]
        }
        for _ in range(study.TARGET)
    ]
    early = study.advise(rows[:-1])
    assert early["rule"] == "base"
    assert study.advise(rows)["rule"] == "buffer"
    rows[-1]["buffer"]["stress"] = -20
    assert study.advise(rows)["rule"] == "base"


def test_fault_isolated(account, monkeypatch):
    t = time.time() - 15
    a = test_adaptive.setup(account, t)
    account.study = o = study.Observer(a)

    def fail(*args):
        raise ValueError("observer")

    monkeypatch.setattr(o.study, "tick", fail)
    try:
        test_adaptive.trigger(account, t)
        assert o.error and not a.fault and not account.loop_errors
        assert account.open_positions and a.books["control"].open_positions
    finally:
        o.close()
        a.close()


def test_forward_comparison_uses_prior_choice(account):
    now = time.time()
    a = test_adaptive.setup(account, now)
    o = study.Observer(a)
    account.study = o
    try:
        # A direction earns a higher rank only on previously completed samples.
        hist = [
            {
                k: dict(r=0.6 if k == "buffer" else -0.1, stress=0.1)
                for k in [*study.RULES, "base"]
            }
            for _ in range(study.TARGET)
        ]
        o.study.data["history"]["GRID:Buy"] = hist
        rows = [
            dict(
                uid=k,
                strategy=k,
                side="Buy",
                selected=True,
                eligible=False,
                practice=True,
                expected=0,
                market_order=k == "PULLBACK",
            )
            for k in ("PULLBACK", "GRID")
        ]
        a.lab.ranks[S] = dict(ts=now, regime="bull", candidates=rows)
        a.lab.last[S] = now
        before = deepcopy(rows)
        o.study.signals(now)
        assert before == rows and a.lab.winner(S, now)["strategy"] == "PULLBACK"
        assert o.study.data["ranked"][S]["strategy"] == "GRID"
        assert o.study.data["batches"]["PULLBACK"]["rule"] == "buffer"
        assert o.study.data["reasons"]["GRID"]["приоритет рыночной заявки"] == 1
    finally:
        o.close()
        a.close()


def test_gap_excludes_only_research(account):
    now = time.time() - 15
    a = test_adaptive.setup(account, now)
    account.study = o = study.Observer(a)
    try:
        test_adaptive.trigger(account, now)
        assert o.report()["active"]
        o.study.simulate(now + 40)
        assert o.report()["skipped"]["data_gap"]
        assert o.report()["complete"] == 0 and a.shadows
    finally:
        o.close()
        a.close()
