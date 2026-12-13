import csv
import io
import json
import subprocess
import sys
from pathlib import Path

import pytest

from backtest import Bars, candles


def test_reject_gap_and_unclosed_bars():
    with pytest.raises(ValueError):
        list(candles(io.StringIO("timestamp,open,high,low,close,volume\n0,2,3,1,2,5\n120,2,3,1,2,5\n")))
    bars = Bars(5)
    for i in range(4):
        bars.add([60 * i, 2, 3, 1, 2, 5])
    assert not bars.closed
    bars.add([240, 2, 4, 1, 3, 6])
    assert list(bars.closed) == [[0, 2, 4, 1, 3, 26]]


@pytest.mark.parametrize("strategy", ["TREND", "BREAKOUT"])
def test_csv_replay(tmp_path, strategy):
    path = tmp_path / "test.csv"
    with path.open("w") as stream:
        writer = csv.writer(stream)
        writer.writerow("timestamp open high low close volume".split())
        for i in range(1800):
            price = 100 if i < 1550 else 100.35 + (i - 1550) * 0.006
            writer.writerow([i * 60, price, price + 0.26, price - 0.26, price, 100 if i == 1550 else 1])
    output = subprocess.check_output(
        [
            sys.executable,
            str(Path(__file__).parents[1] / "backtest.py"),
            str(path),
            "--tick",
            "0.01",
            "--strategy",
            strategy,
        ]
    )
    report = json.loads(output)
    assert report["trades"] > 0
    assert report["fees"] > 0
    assert report["final_balance"] == pytest.approx(500 + report["net"])
