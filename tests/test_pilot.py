import asyncio
from contextlib import closing
import json
import sqlite3
import time

import pytest

import adaptive
import fast_learning as fast
import learning
import market
import pilot
import research
import server as bot
import storage
import test_adaptive
import test_engine
from signals import Signal

account = test_engine.account
S = "BTCUSDT"


@pytest.fixture
def observer(account):
    a = test_adaptive.setup(account, time.time())
    account.frames[S].update(trend="FLAT")
    account.frames[S]["reg"].update(regime="level", adx=12)
    account.frames[S]["sr"]["atr_pct"] = 0.0007
    a.books["research"].guard["halted"] = True
    asyncio.run(bot.config_api.set_config({"research_daily_trade_limit": 0}))
    account.pilot = pilot.Observer(a)
    assert not account.pilot.error
    try:
        yield account.pilot.study
    finally:
        account.pilot.close()
        a.close()


def step(g, seconds, mid=100):
    st = g.main
    a = g.source
    t = a.now + seconds
    st.frames[S]["ts"] = st.last_update_time[S] = st.lab.last[S] = st.market.metrics[S][
        "ts"
    ] = t
    st.orderbooks[S] = dict(bids={mid - 0.01: 8}, asks={mid + 0.01: 8})
    a.prepared[S] = (0.3, 1, [])
    a.features[S, "GRID", "Buy", 1] = dict(
        strategy="GRID", ts=t, fresh=True, regime="level", imbalance=0.3
    )
    st.lab.ranks[S] = dict(
        ts=t, candidates=[dict(strategy="GRID", level=1, practice=True, side="Buy")]
    )
    g.tick(t)
    return g.report()["books"]


def test_private_probe_resume_and_fill(observer):
    g = observer
    a = g.source
    baseline = json.dumps(a.dump(), sort_keys=True)
    journal = a.events.copy()
    rows = step(g, 0)
    assert rows["grid3"]["pending"] == 1, g.report()["choices"]
    assert rows["pilot"]["pending"] == 0 and rows["grid3"]["daily_trade_limit"] == 0
    assert rows["grid3"]["risk"] > 0
    assert step(g, 5, 99.70)["grid3"]["positions"] == 1
    before = g.report()
    g.main.pilot.close()
    g.main.pilot = pilot.Observer(a)
    h = g.main.pilot.study
    assert h.report() == before
    rows = step(h, 10, 101.2)
    assert rows["grid3"]["trades"] == 1 and rows["grid3"]["net"] > 0
    assert rows["grid3"]["stress"] < rows["grid3"]["net"]
    assert rows["pilot"]["equity"] == 500 and rows["pullback2"]["trades"] == 0
    assert not h.report()["admissible"]
    assert h.data["history"]["GRID:Buy"][0][1] > 0
    assert json.dumps(a.dump(), sort_keys=True) == baseline and journal == a.events
    for table in ("trades", "trials", "fills"):
        assert not a.main.db_conn.execute("SELECT * FROM " + table).fetchall()
    assert a.books["research"].guard["halted"]
    assert (
        bot.daily_trade_limit(a.books["candidate"])
        == bot.daily_trade_limit(a.books["control"])
        == 30
    )


def test_pilot_risk_gap_and_isolation(observer):
    g = observer
    g.data["history"]["GRID:Buy"] = [[i, 1.0] for i in range(14)]
    assert step(g, 0)["pilot"]["pending"] == 1
    g.books["pilot"].guard["halted"] = True
    assert step(g, 2, 99.7)["pilot"]["cancelled"] == 1
    assert not g.books["pilot"].open_positions
    g.data["history"]["GRID:Buy"].extend([[20 + i, -1] for i in range(12)])
    step(g, 70)
    assert g.data["directions"]["GRID:Buy"]["paused"] and g.data["gaps"] == 1
    assert any(v["kind"] == "policy" for v in g.data["recent"])
    assert not g.source.fault and not g.main.guard.get("halted")
    assert not g.source.status
    json.dumps(g.report(), allow_nan=False)


def test_direction_cost_and_recovery():
    rows = [[i, -1] for i in range(12)]
    policy = pilot.protection(rows, {}, 13)
    assert policy["paused"] and not policy["scale"]
    rows += [[14 + i, 0.5] for i in range(12)]
    assert pilot.protection(rows, policy, 30) == policy
    assert pilot.protection(rows + [[30, 0.6]], policy, 31)["scale"] == 0.5
    assert pilot.rating([[i, 0.2] for i in range(15)], {"cost_r": 0.3})["lower"] < 0
    sig = Signal("Sell", 100, 101, 98, "test", market=True)
    x = dict(adx=26, mtf=-1, flow=-0.1, trend5=-1, trend15=-1)
    quote = dict(rr=1.5, cost_r=0.23)
    assert not pilot.quality("PULLBACK", sig, x, quote, {})
    assert pilot.quality("PULLBACK", sig, dict(x, flow=0.01), quote, {})
    assert pilot.quality("PULLBACK", sig, x, dict(quote, cost_r=0.3), {})


def test_catboost_advisory_until_passed(observer):
    g = observer
    pick = dict(
        strategy="TREND",
        side="Buy",
        n=20,
        lower=0.1,
        forecast={"expected": -0.2, "stop": 0.6},
    )
    g.ml = dict(passed=False, next=g.now + 3600, metrics={"TREND": {"n": 25}})
    assert not g.gate(pick)
    g.ml["passed"] = True
    assert "CatBoost" in g.gate(pick)
    assert not g.gate(dict(pick, strategy="PULLBACK"))
    assert g.gate(dict(pick, lower=-0.01, forecast={"expected": 1.1, "stop": 0.1}))
    g.now += 3700
    assert not g.gate(pick)


def test_recent_fills_past_100k():
    with closing(sqlite3.connect(":memory:")) as db:
        db.executescript(adaptive.SCHEMA)
        db.executemany(
            "INSERT INTO fills VALUES('s',?,?,?,?)",
            ((i, i + 0.2, i >= 100000, '{"strategy":"GRID"}') for i in range(100004)),
        )
        db.execute("INSERT INTO fills VALUES('s',100004,100006,1,'bad')")
        rows, counts = learning.fill_rows(db, "s", 0, 100010, 99000, [100005], cap=20)
        assert counts["raw"] == 100005 and counts["last"] == 100003.2
        assert len(rows) == 40 and sum(y for x, y, early in rows if not early) == 4
        assert sum(early for x, y, early in rows) == 20


def test_time_split_and_catboost(tmp_path):
    now = 300 * storage.DAY
    with closing(sqlite3.connect(tmp_path / "market_data.db")) as db:
        research.schema(db)
        db.executescript(adaptive.SCHEMA)

        def record(i, t, delta=0, reg="bull"):
            win = i % 2
            x = dict.fromkeys(research.FIELDS, 0)
            x.update(
                symbol="BTC",
                direction=1,
                strategy="TREND",
                regime=reg,
                fresh=True,
                ts=t + delta,
                imbalance=win - 0.5,
            )
            db.execute(
                "INSERT INTO trials VALUES(NULL,'BTC','TREND','Buy',?,?,?,?,?,?,?,?,?,1,0,'s')",
                (
                    reg,
                    t,
                    t + 20,
                    2 * win - 1,
                    0.10,
                    1 - win,
                    0.02,
                    -0.01,
                    json.dumps(x),
                ),
            )
            db.execute(
                "INSERT INTO fills VALUES('s',?,?,?,?)", (t, t + 10, win, json.dumps(x))
            )

        for i in range(1600):
            record(i, now - (1600 - i) * 1000)
        record(0, now - 500, 1)
        record(1, now - 400, reg="illiquid")
        record(1, now - 1000 + 5)
        record(0, now - 5)
        db.commit()
        rows, rejected = fast.read_samples(db, "s", now, [])
        assert len(rows) == 1600 and rejected == {"invalid": 2, "overlap": 1}
        assert not fast.read_samples(db, "s", now, [now - 30 * storage.DAY])[0]
        fit, test = fast.partition(rows, rows[999][0] + 1, now)
        assert len(fit) == 999 and len(test) == 600
    report = fast.train(tmp_path, "s", now)
    assert len(report["folds"]) == 3 and report["passed"] and report["fill"]["passed"]
    info, model = fast.load(tmp_path, "s")
    assert info["dataset"] == report["dataset"] and not (tmp_path / "ml").exists()
    assert fast.load(tmp_path, "other") == ({}, None)
    assert (
        learning.predict(model, dict(strategy="TREND", imbalance=0.5, direction=1))[
            "expected"
        ]
        > 0
    )
    assert (
        fast.assess(rows, [[0.25, 0.7, 0.1, 0.1, 0.1]] * len(rows))["all"]["stress"] < 0
    )


def test_roll_hour_needs_contiguous_history():
    m = market.Market.__new__(market.Market)
    m.returns = {S: {3600 * i: 0 for i in range(720)}}
    hour = 721 * 3600
    bars = [
        [(hour - d) * 1000, 0, 0, 0, c] for d, c in [(7200, 10), (3600, 11), (0, 20)]
    ]
    assert not m.roll_hour(S, bars, hour + 3600)
    assert m.roll_hour(S, bars, hour)
    assert len(m.returns[S]) == 720 and m.returns[S][hour - 3600] == pytest.approx(0.1)
    assert not m.roll_hour(S, bars, hour)


def test_private_backup_and_legacy_restore(tmp_path, monkeypatch):
    (tmp_path / "research").mkdir()
    for path in (
        tmp_path / "knowledge.db",
        tmp_path / "market_data.db",
        tmp_path / "research" / storage.PRIVATE_DB,
    ):
        with closing(sqlite3.connect(path)) as db:
            db.execute("CREATE TABLE info (x INTEGER)")
    store = storage.Store(tmp_path)
    monkeypatch.setattr(store, "measure", lambda: 20)
    store.last["free"] = 40 * storage.GB
    name = store.create_backup(automatic=True)
    folder = tmp_path / "backups" / name
    assert (folder / storage.PRIVATE_DB).is_file()
    storage.verify(folder)
    path.unlink()
    (tmp_path / "restore.json").write_text(json.dumps({"name": name}))
    storage.restore_pending(tmp_path)
    with closing(sqlite3.connect(path)) as db:
        assert db.execute("SELECT count(*) FROM info").fetchone() == (0,)
