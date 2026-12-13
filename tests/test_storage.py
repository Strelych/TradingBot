import sqlite3, time
import pytest
import storage


@pytest.mark.parametrize(
    "percent,expected", [(69, 0), (70, 70), (80, 80), (85, 85), (90, 90), (95, 95)]
)
def test_pressure(percent, expected):
    assert storage.pressure(percent, 10**10) == expected
    assert storage.pressure(percent, 10**9) == 95


def test_archive_interrupt(tmp_path):
    db = sqlite3.connect(tmp_path / "market_data.db")
    storage.schema(db)
    db.execute(
        "CREATE TABLE trades(id INTEGER PRIMARY KEY,pnl,gross_pnl,exit_timestamp)"
    )
    db.executemany(
        "INSERT INTO trades VALUES(?,?,?,1)", [(i, i, i) for i in range(1, 505)]
    )
    db.execute(
        "CREATE TRIGGER blocked BEFORE DELETE ON trades BEGIN SELECT RAISE(ABORT,'stop'); END"
    )
    db.commit()
    with pytest.raises(sqlite3.IntegrityError):
        storage.archive(db, 10)
    assert db.execute("SELECT COUNT(*) FROM archive").fetchone()[0] == 0
    db.execute("DROP TRIGGER blocked")
    assert storage.archive(db, 10) == 504
    assert storage.archive(db, 10) == 0
    assert [r["id"] for r in storage.history(db, 6, 503)] == [
        502,
        501,
        500,
        499,
        498,
        497,
    ]
    db.close()
    sqlite3.connect(tmp_path / "knowledge.db").close()
    name = storage.backup(tmp_path)
    storage.verify(tmp_path / "backups" / name)
    storage.atomic(
        tmp_path / "restore.json", storage.json.dumps(dict(name=name)).encode()
    )
    storage.restore_pending(tmp_path)
    with sqlite3.connect(tmp_path / "market_data.db") as db:
        assert len(storage.history(db, 1000, 505)) == 504


def test_queue(tmp_path):
    svc = storage.Store(tmp_path)
    for i in range(40):
        svc.offer([], (), [])
    assert svc.dropped == 8
    svc.level = 95
    svc.offer([], (), [])
    assert svc.dropped == 8


def test_preserve_old_market_until_aggregated(tmp_path, monkeypatch):
    import os

    svc = storage.Store(tmp_path)
    for category in ("market", "orderbook", "ml", "backups"):
        d = tmp_path / category
        d.mkdir()
        (d / "file.parquet").write_bytes(b"old")
        os.utime(d / "file.parquet", (1, 1))
    (tmp_path / "ml" / "model.cbm").write_bytes(b"protected")
    victims = dict(svc.files(time.time()))
    assert tmp_path / "market" / "file.parquet" not in victims
    assert tmp_path / "backups" / "file.parquet" not in victims
    assert tmp_path / "ml" / "model.cbm" not in victims
    assert tmp_path / "orderbook" / "file.parquet" in victims
    (tmp_path / "market" / "file.aggregated").touch()
    assert tmp_path / "market" / "file.parquet" in dict(svc.files(time.time()))
    monkeypatch.setitem(storage.BUDGET, "orderbook", 1e-9)
    svc.files(time.time())
    svc.measure()
    assert "orderbook" in svc.capped and not svc.heavy
