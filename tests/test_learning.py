import sqlite3, json
from storage import DAY
import learning, research


def test_training(tmp_path):
    db = sqlite3.connect(tmp_path / "market_data.db")
    research.schema(db)
    now = 300 * DAY
    learning.train(tmp_path, now)
    assert learning.read(tmp_path)["training"] == 0
    for i in range(900):
        end = now - (905 - i) * DAY / 6
        win = i % 2
        x = dict(strategy="TREND", direction=2 * win - 1)
        db.execute(
            "INSERT INTO trials VALUES(NULL,'BTC','TREND','Buy','bull',?,?,?,?,?,?,?, ?,1,0,'test')",
            (end - 10, end, 2 * win - 1, 0.1, 1 - win, 0.02, -0.01, json.dumps(x)),
        )
    db.commit()
    learning.train(tmp_path, now)
    info = learning.read(tmp_path)
    assert info["training"] >= 500 and info["validation"] >= 100
    assert info["candidate"]["net"] > info["baseline"]["net"]
    name = next((tmp_path / "ml").glob("*.cbm")).name
    m = learning.load(tmp_path, name)
    assert learning.infer(m.predict(learning.vector(x)))["expected"] > 0
