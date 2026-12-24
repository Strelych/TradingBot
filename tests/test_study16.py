import asyncio
from contextlib import closing
import json
import sqlite3
import time

import pytest

import adaptive
import horizons16
import maker16
import research
import server as bot
import storage
import study16
import test_adaptive
import test_engine

account = test_engine.account
S = "BTCUSDT"


@pytest.fixture
def observer(account):
    a = test_adaptive.setup(account, time.time() - 16)
    account.capital_only = True
    asyncio.run(bot.config_api.set_config({"research_daily_trade_limit": 0}))
    account.v16 = study16.Observer(a)
    assert not account.v16.error
    try:
        yield account.v16.study
    finally:
        account.v16.close()
        a.close()


def test_main_only_strict(observer):
    a = observer.source
    st = a.main
    now = a.now
    test_adaptive.trigger(st, now)
    assert not st.open_positions and not st.pending_orders
    assert a.books["control"].open_positions and not a.books["candidate"].open_positions
    assert bot.CONFIG["paper_exploration"]
    assert not st.v16.error and not st.loop_errors
    rank = st.lab.ranks[S]
    row = next(x for x in rank["candidates"] if x["strategy"] == "TREND")
    row.update(reason="допуск", score={"n": 150, "lower": 0.2})
    st.lab.checked = now
    assert not bot.capital_approved(st.lab.winner(S, now + 13))
    row["eligible"] = True
    st.lab.approved["TREND", "Buy"] = True
    assert bot.capital_approved(st.lab.winner(S, now + 13))
    st.lab.checked = now - 7200
    assert not bot.capital_approved(st.lab.winner(S, now + 13))
    st.lab.checked = now
    row["score"]["lower"] = 0
    assert not bot.capital_approved(st.lab.winner(S, now + 13))


def step(g, seconds, mid=100):
    st = g.main
    a = g.source
    t = a.now + seconds
    f = st.frames[S]
    f.update(
        trends={"60": "BULLISH", "240": "BULLISH"},
        minute=103,
        hour=[[40 * 60000]],
        channel=("Buy", 99.9),
        atr60=0.8,
        atr15=0.8,
    )
    f["reg"].update(
        regime="bull", ema=99.92, slope=0.01, adx=35, atr60_pct=0.008, atr15_pct=0.008
    )
    f["sr"]["closes"][-3:] = [100, 99.91, 100]
    f["ts"] = st.last_update_time[S] = st.lab.last[S] = st.market.metrics[S]["ts"] = t
    st.orderbooks[S] = dict(bids={mid - 0.01: 8}, asks={mid + 0.01: 8})
    a.prepared[S] = (0.3, 1, [])
    x = dict(
        f["reg"],
        ts=t,
        fresh=True,
        relative_volume=1.5,
        flow=0.5,
        oi=0.1,
        trend15=1,
        trend5=1,
        mtf=2,
        imbalance=0.3,
    )
    row = dict(
        strategy="TREND",
        level=0,
        practice=True,
        eligible=False,
        side="Buy",
        reason="допуск",
        score={"n": 150, "lower": 0.5},
    )
    st.lab.ranks[S] = dict(ts=t, features=x, candidates=[row] if mid == 100 else [])
    a.features[S, "TREND", "Buy", 0] = dict(x, strategy="TREND", symbol=S, direction=1)
    g.tick(t)
    return g.report()


def test_independent_execution_checkpoint_and_exits(observer):
    g = observer
    a = g.source
    before = json.dumps(a.dump(), sort_keys=True)
    events = a.events.copy()
    report = step(g, 0)
    for k, b in report["books"].items():
        assert b["pending" if k == "maker" else "positions"] == 1, report["choices"]
        assert b["daily_trade_limit"] == 0 and 0 < b["risk"] <= 0.25
    assert report["matched"]["pending"] == 1
    assert not report["admissible"]
    assert report["execution"]["pending"] == 1
    before_restart = step(g, 3, 99.85)
    assert before_restart["books"]["maker"]["positions"] == 1
    g.main.v16.close()
    g.main.v16 = study16.Observer(a)
    h = g.main.v16.study
    assert h.report() == before_restart
    report = step(h, 6, 105)
    assert report["matched"]["finished"] == 1
    for v in report["matched"]["rules"].values():
        assert v["wins"] == 1 and v["stress"] < v["r"]
    for k, r in report["books"].items():
        assert r["trades"] == r["independent"] == 1
        assert r["vip"] > r["net"] > r["stress"] > 0
        assert r["without_best"] == r["without_pair"] == 0
        assert not r["checks"]["days"]
    h.data["minutes"]["last"] = 30
    assert not h.report()["books"]["maker"]["checks"]["days"]
    assert not a.main.open_positions and not a.main.pending_orders
    assert json.dumps(a.dump(), sort_keys=True) == before and a.events == events
    assert not h.data["history"]
    for table in ("trades", "trials", "fills"):
        assert not a.main.db_conn.execute("SELECT * FROM " + table).fetchall()
    json.dumps(report, allow_nan=False)


def test_lost_quotes_and_halt(observer):
    g = observer
    step(g, 0)
    g.books["maker"].guard["halted"] = True
    r = step(g, 2, 99.85)
    assert r["books"]["maker"]["cancelled"] == 1
    assert not r["books"]["maker"]["positions"]
    r = step(g, 50, 105)
    assert (
        r["gaps"] == 1
        and r["matched"]["excluded"] == 1
        and r["execution"]["excluded"] == 1
    )
    assert r["matched"]["finished"] == 0 and not g.source.fault


def test_maker_recovery_veto_and_expiry(observer):
    g = observer
    assert maker16.veto(maker16.forecast([None] * 100))
    assert maker16.veto(maker16.forecast([[-4, True, False]] * 20))
    assert not maker16.veto(maker16.forecast([[4, False, True]] * 20))
    step(g, 0)
    step(g, 3, 99.85)
    for i in range(13, 304, 10):
        r = step(g, i, 99.85 if i <= 63 else 101)
    out = r["execution"]
    assert out["fills"] == out["samples"] == 1
    group = next(iter(out["groups"].values()))
    assert group["net"] > 0 and group["adverse"] > 0.5 and group["recovery"] > 0.5
    assert not study16.check_selective(
        {"n": 100, "lower": 0.15, "reason": "допуск"}, 0.20
    )
    assert study16.check_selective({"n": 99, "lower": 0.15, "reason": "допуск"}, 0.20)
    assert study16.check_selective({"n": 100, "lower": 0.1, "reason": "допуск"}, 0.20)


def test_unfilled_and_partial_exit(observer):
    g = observer
    step(g, 0)
    for i in range(10, 181, 10):
        r = step(g, i, 102)
    assert r["execution"]["samples"] == 1 and r["execution"]["fills"] == 0
    assert r["books"]["maker"]["cancelled"] == 1
    out = step(g, 185, 105)
    assert out["matched"]["rules"]["half"]["partial"] == 1
    assert out["books"]["adaptive_exit"]["recipes"]["PULLBACK v3:Buy"]["n"] == 1
    event = next(e[3] for e in g.events if e[2] == "matched")
    assert event["outcomes"]["atr"]["net"] == pytest.approx(
        out["books"]["adaptive_exit"]["net"]
    )


def test_research_backup_and_failed_batch(observer, tmp_path, monkeypatch):
    g = observer
    step(g, 0)
    g.job.result()
    store = g.main.store
    monkeypatch.setattr(store, "measure", lambda: 20)
    store.last["free"] = 40 * storage.GB
    name = store.create_backup(automatic=True)
    folder = bot.DATA / "backups" / name
    assert (folder / "study16.db").is_file()
    storage.verify(folder)
    with closing(sqlite3.connect(folder / "study16.db")) as db:
        assert db.execute("select series from snapshots").fetchone() == (g.key,)
    db = g.main.db_conn
    store.offer([(10, S, 100, 0, "", "")], (10, 500, 0), [])
    with db:
        db.execute(
            "CREATE TRIGGER fail_write BEFORE INSERT ON equity BEGIN SELECT RAISE(FAIL,'blocked'); END"
        )
    with pytest.raises(sqlite3.Error):
        store.flush()
    assert len(store.pending) == 1
    with db:
        db.execute("DROP TRIGGER fail_write")
    store.flush()
    assert not store.pending
    assert db.execute("SELECT COUNT(*) FROM market_snapshots").fetchone()[0] == 1


def test_new_short_and_retest_constraints(observer):
    g = observer
    step(g, 0)
    f = g.main.frames[S]
    x = g.lab.ranks[S]["features"]
    f.update(trends={"60": "BEARISH", "240": "BEARISH"}, channel=("Sell", 100.1))
    f["sr"]["closes"][-3:] = [100, 100.09, 100]
    x.update(flow=-1, slope=-0.005, ema=100.07, trend15=-1)
    assert study16.retest(f, f, x, 99.99, 100.01).side == "Sell"
    assert study16.pullback(f, f, x, 99.99, 100.01).side == "Sell"
    f["minute"] = 101
    assert not study16.retest(f, f, x, 99.99, 100.01)
    x["oi"] = 0
    assert not study16.pullback(f, f, x, 99.99, 100.01)


def test_horizon_targets_purged_and_rejected():
    now = 300 * storage.DAY
    split = now - 1.5 * storage.DAY
    q = horizons16.Quotes()
    q.add(0, 100)
    for t in range(40, 14401, 10):
        q.add(t, 101)
    assert q.label(0, 1) is None
    with closing(sqlite3.connect(":memory:")) as db:
        research.schema(db)
        db.executescript(adaptive.SCHEMA)
        db.execute("CREATE TABLE market_snapshots(timestamp,symbol,price)")
        db.executemany(
            "INSERT INTO market_snapshots VALUES(?,?,?)",
            ((split + i, S, 100 + i * 0.00001) for i in range(-21600, 18001, 10)),
        )

        def event(dt, side, offset=0):
            t = split + dt
            x = dict(
                strategy="TREND",
                symbol=S,
                ts=t + offset,
                direction=1 if side == "Buy" else -1,
                regime="bull",
                fresh=True,
            )
            db.execute(
                "INSERT INTO journal VALUES(NULL,?,'v','signals','observation',?,'TREND',?,'id','reject',?)",
                (t, S, side, json.dumps(dict(features=x))),
            )

        event(-18000, "Buy")
        event(-17999, "Buy")
        event(-1200, "Sell")
        event(0, "Sell")
        event(900, "Buy", 1)
        db.execute(
            "INSERT INTO journal VALUES(NULL,?,'v','market','regime',?,'','','','','{}')",
            (split + 120, S),
        )
        pools, c, cut = horizons16.build(db, "v", now)
        assert c == dict(raw=5, duplicates=1, invalid=1, purged=1)
        fit = pools["Buy", "TREND", True][0]
        test = pools["Sell", "TREND", False][0]
        assert fit[1] < cut == split == test[0] and fit[7] and test[7]
        assert min(fit[4]) > 0 > max(test[4]) and fit[5] and not test[5]
        db.execute(
            "INSERT INTO qualification VALUES('TREND','Buy','v',?)",
            (json.dumps(dict(start=split - 20000)),),
        )
        assert not horizons16.build(db, "v", now)[0]
