"""Run in a networkless disposable container, source volume mounted read-only."""

import os
import sqlite3
import time
import shutil
import json
from pathlib import Path
from contextlib import closing

source = Path("/source/bybit")
root = Path("/tmp/upgrade/bybit")
root.mkdir(parents=True)
os.environ.update(BOT_FEED="bybit", BOT_DATA_DIR=str(root.parent))
with (
    closing(sqlite3.connect(f"file:{source}/market_data.db?mode=ro", uri=True)) as src,
    closing(sqlite3.connect(root / "market_data.db")) as db,
):
    src.backup(db)
    assert db.execute("pragma integrity_check").fetchone() == ("ok",)
    old = db.execute(
        "select initial_balance,total_pnl,total_trades from session_stats where id=1"
    ).fetchone()
    positions = db.execute("select count(*) from open_positions").fetchone()[0]
    prior = (
        db.execute("select body from adaptive_state where id=1").fetchone()
        if db.execute(
            "SELECT count(*) FROM sqlite_master WHERE name='adaptive_state'"
        ).fetchone()[0]
        else None
    )
    frozen = json.loads(prior[0]) if prior else None

    def totals(db):
        return [
            db.execute("select count(*) from " + k).fetchone()[0]
            for k in ("trades", "trials", "runs")
        ]

    if frozen:
        baseline = totals(db)
shutil.copyfile(source / "config_override.json", root / "config_override.json")
uncap_research = os.getenv("TEST_RESEARCH_UNCAPPED") == "1"
if uncap_research:
    config = root / "config_override.json"
    saved = json.loads(config.read_text())
    saved["research_daily_trade_limit"] = 0
    config.write_text(json.dumps(saved))
(root / "research").mkdir()
for filename in ("exit_study.db", "grid_study.db", "pilot153.db","study16.db"):
    path = source / "research" / filename
    if path.exists():
        with (
            closing(sqlite3.connect(f"file:{path}?mode=ro", uri=True)) as src,
            closing(sqlite3.connect(root / "research" / filename)) as db,
        ):
            src.backup(db)
            assert db.execute("pragma quick_check").fetchone() == ("ok",)
import server as bot
import research
import market
import validation
import adaptive
import exit_study
import grid_study
import pilot
import fast_learning
import study16
import horizons16
import storage

assert bot.DATA == root
now = time.time()
version = None
for i in range(2):
    st = bot.state = bot.BotState()
    st.db_conn, st.db_cursor = bot.init_db()
    bot.restore_account()
    st.start_time = now
    assert (
        st.stats["initial_balance"],
        st.stats["total_pnl"],
        st.stats["total_trades"],
    ) == old
    assert len(st.open_positions) == positions
    st.store = storage.Store(root)
    st.market = market.Market(root, st.store)
    st.lab = research.Lab(st.db_conn, st.market)
    st.lab.signature = validation.signature(bot.CONFIG)
    st.league = adaptive.League(bot, st, now)
    if frozen:
        restored = st.league.dump()
        for key in (
            "version",
            "tag",
            "start",
            "variants",
            "days",
            "origin",
            "ready",
            "promoted",
            "rejected",
            "model",
            "previous",
            "status",
        ):
            assert restored[key] == frozen[key], key
        for name, book in frozen["books"].items():
            for field in ("stats", "open_positions", "metrics", "guard"):
                assert restored["books"][name][field] == book[field], (name, field)
            assert restored["books"][name]["pending"] == book["pending"]
            assert restored["books"][name]["balance"] == book["balance"]
    st.study = exit_study.Observer(st.league)
    st.grid = grid_study.Observer(st.league)
    st.pilot = pilot.Observer(st.league)
    st.capital_only = True
    st.v16 = study16.Observer(st.league)
    assert not st.v16.error and not st.v16.report()["admissible"]
    if not i and os.getenv("TEST_V16"):
        before = json.dumps(st.league.dump(),sort_keys=True)
        m = horizons16.train(root,st.league.version,now)
        info, models = horizons16.load(root,st.league.version)
        assert info["dataset"] == m["dataset"]
        assert not (root/"ml"/"registry.json").exists()
        assert json.dumps(st.league.dump(), sort_keys=True)==before
        print("v16 forecast", info["counts"],info["models"], flush=True)
        if os.getenv("TEST_V16")=="require":assert len(models)==2
    assert not st.pilot.error
    assert not st.pilot.report()["admissible"]
    if not i and os.getenv("TEST_PILOT"):
        before = json.dumps(st.league.dump(), sort_keys=True)
        ml = fast_learning.train(root, st.league.signature, now)
        info, model = fast_learning.load(root, st.league.signature)
        assert ml["dataset"] == info["dataset"] and not (root/"ml"/"registry.json").exists()
        assert json.dumps(st.league.dump(), sort_keys=True) == before
        print("Pilot model", info["training"], info["validation"], info["excluded"], info["counts"], info.get("fill"), info["status"],flush=True)
    if uncap_research:
        assert bot.daily_trade_limit(st.league.books["research"]) == 0
        assert all(bot.daily_trade_limit(b) == 0 for b in st.grid.study.books.values())
        for role in ("control", "candidate"):
            assert bot.daily_trade_limit(st.league.books[role]) == saved["max_daily_trades"]
    if not i:
        before16=st.v16.report()
        pilot_before = st.pilot.report()
        grid_before = st.grid.report()
        exit_before = st.study.report()
    else:
        assert st.v16.report()==before16
        assert st.pilot.report() == pilot_before
        assert st.grid.report() == grid_before
        assert st.study.report()["pullback"] == exit_before["pullback"]
        assert st.study.report()["complete"] == exit_before["complete"]
    # First round-trip the checkpoint exactly, then simulate a disconnected tick.
    if i or not frozen:
        bot.tick(now)
    assert not st.study.error
    assert not st.v16.error
    assert st.v16.report()["series"].endswith(st.league.version)
    json.dumps(st.v16.report(),allow_nan=False)
    assert not st.grid.error
    assert not st.pilot.error
    assert st.pilot.report()["series"].endswith(st.league.version)
    json.dumps(st.pilot.report(), allow_nan=False)
    assert st.grid.report()["series"].endswith(st.league.version)
    json.dumps(st.grid.report(), allow_nan=False)
    json.dumps(st.study.report(), allow_nan=False)
    if frozen:
        assert st.league.version == frozen["version"]
    for endpoint in (
        "experiments",
        "intelligence",
        "learning/status",
        "performance",
        "decisions",
    ):
        json.dumps(st.league.api(endpoint), allow_nan=False)
    assert not st.loop_errors and not st.league.fault
    if i:
        assert st.league.version == version
    version = st.league.version
    st.league.close()
    st.study.close()
    st.grid.close()
    st.pilot.close()
    st.v16.close()
    assert not st.v16.error
    assert not st.pilot.error
    assert not st.grid.error
    if frozen:
        assert totals(st.db_conn) == baseline
    st.db_conn.close()
print("Rehearsal passed", bot.VERSION, old, positions, version)
