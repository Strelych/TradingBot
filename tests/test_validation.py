import sqlite3
import research
import validation as v
from storage import DAY


def test_purge_and_cost_stress():
    rows = [(1, 21, 0, 0), (10, 20, 0, 0), (22, 32, 0, 0), (40, 51, 0, 0)]
    assert list(v.independent(rows, 5, 50)) == rows[1:3]
    assert not v.measure([(d * DAY, d * DAY + 1, 0.05, 0.2) for d in range(120)])[
        "passed"
    ]
    assert not v.measure([(1, 2, 10, 0)] * 120)["passed"]


def test_forward_seal():
    db = sqlite3.connect(":memory:")
    research.schema(db)

    def insert(start, end):
        with db:
            db.executemany(
                "INSERT INTO trials(strategy,side,entry,exit,net_r,cost_r,valid,candidate,signature) VALUES('TREND','Sell',?,?,?,.1,1,1,'fixed')",
                [(t, t + 100, 0.5) for t in range(start * DAY, end * DAY, DAY // 2)],
            )

    def report(day, key="fixed"):
        return next(
            r
            for r in v.evaluate(db, day * DAY, key)
            if r["strategy"] == "TREND" and r["side"] == "Sell"
        )

    insert(0, 300)
    assert report(300)["status"] == "контроль 90 дней"
    assert not report(389)["approved"]
    insert(300, 390)
    assert report(390)["holdout"]["passed"]
    db.execute("DELETE FROM trials WHERE entry>=?", (300 * DAY,))
    insert(390, 420)
    import storage

    storage.schema(db)
    assert not report(420)["approved"]
    db.executemany(
        "INSERT INTO heartbeat VALUES(?,1,0)",
        [(i,) for i in range(390 * DAY, 420 * DAY, 60)],
    )
    assert report(420)["approved"]
    assert not report(420, "changed")["approved"]
    db.execute("INSERT INTO violations VALUES(?,?)", (419 * DAY, "test"))
    assert not report(420)["approved"]
