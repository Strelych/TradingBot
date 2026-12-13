"""Reproducible retention/backup check in a disposable account."""

import json
import os
import time
import tempfile
from pathlib import Path
import sqlite3


def run(root, count):
    os.environ.update(BOT_FEED="demo", BOT_DATA_DIR=str(root))
    import server, storage

    db, _ = server.init_db()
    data = server.DATA
    with db:
        db.execute(
            """WITH RECURSIVE seq(i) AS (SELECT 1 UNION ALL SELECT i+1 FROM seq WHERE i<?)
            INSERT INTO market_snapshots(timestamp,symbol,price,imbalance,signal,trend)
            SELECT 1,'BTCUSDT',i,0,'HOLD','BULLISH' FROM seq""",
            (count,),
        )
        db.execute("INSERT INTO market_snapshots(timestamp) VALUES(?)", (time.time(),))
        db.executemany(
            "INSERT INTO trades(exit_timestamp,pnl,gross_pnl) VALUES(1,?,?)",
            [(1, 2)] * 2500,
        )
        db.execute("INSERT INTO open_positions(key,symbol) VALUES('BTCUSDT','BTCUSDT')")
    store = storage.Store(data)
    before = store.check(preview=True)
    assert before["rows"] == count and before["archive"] == 2500
    start = time.monotonic()
    report = store.check(force=True)
    assert report["removed"] == count and report["archived"] == 2500
    assert db.execute("SELECT COUNT(*) FROM market_snapshots").fetchone() == (1,)
    assert db.execute("SELECT COUNT(*) FROM open_positions").fetchone() == (1,)
    assert db.execute("SELECT SUM(net) FROM daily_archive").fetchone() == (2500,)
    name = storage.list_backups(data)[0]
    db.close()
    server.adapter.adapter.kn_conn.close()
    storage.atomic(data / "restore.json", json.dumps(dict(name=name)).encode())
    storage.restore_pending(data)
    with sqlite3.connect(data / "market_data.db") as db:
        assert db.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        assert len(storage.history(db, 3000, 3000)) == 2500
    return dict(
        expired=count,
        archived=2500,
        restored=True,
        seconds=round(time.monotonic() - start, 2),
    )


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as tmp:
        print(json.dumps(run(Path(tmp), 1000000)))
