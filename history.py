"""Resumable UTC OHLCV import and rollups, using closed whole days."""

import argparse
import csv
import os
import re
import tempfile
from datetime import datetime, timedelta, timezone
from pathlib import Path
import duckdb
from download import fetch, midnight
from storage import Store, atomic


def pack(root, symbol, source, start, end):
    if not re.fullmatch("[A-Z0-9]{2,30}USDT", symbol):
        raise ValueError("Invalid USDT symbol")
    n = int((end - start).total_seconds() / 60)
    if n <= 0 or n % 1440 or start.timestamp() % 86400:
        raise ValueError("Whole UTC days required")
    with duckdb.connect(
        config={
            "threads": 2,
            "memory_limit": "512MB",
            "max_temp_directory_size": "1GB",
            "temp_directory": str(root / "temp"),
        }
    ) as db:
        db.execute(
            """CREATE TEMP TABLE bars AS SELECT timestamp::BIGINT//1000 t,open::DOUBLE o,high::DOUBLE h,
            low::DOUBLE l,close::DOUBLE c,volume::DOUBLE v FROM read_csv(?,header=true)""",
            [str(source)],
        )
        valid = db.execute("""SELECT count(distinct t),min(t),max(t),count(*),
            count(*) filter(where t%60=0 and l>0 and l<=least(o,c) and h>=greatest(o,c)
            and v>=0 and isfinite(o+h+l+c+v)) FROM bars""").fetchone()
        if valid != (n, int(start.timestamp()), int(end.timestamp()) - 60, n, n):
            raise ValueError("Gap or invalid OHLCV")
        for minutes in (1, 5, 15, 60, 240, 1440):
            step = minutes * 60
            target = (
                root
                / ("hourly" if minutes >= 60 else "market")
                / symbol
                / str(minutes)
                / f"{start.date()}_{end.date()}.parquet"
            )
            target.parent.mkdir(parents=True, exist_ok=True)
            tmp = target.with_suffix(".part")
            db.execute(
                f"""COPY (SELECT t//{step}*{step} AS ts,arg_min(o,t) AS o,max(h) AS h,
                min(l) AS l,arg_max(c,t) AS c,sum(v) AS v FROM bars GROUP BY 1 ORDER BY 1)
                TO ? (FORMAT PARQUET, COMPRESSION ZSTD)""",
                [str(tmp)],
            )
            tmp.replace(target)
            os.utime(target, (end.timestamp(), end.timestamp()))
        for minutes in (1, 5, 15):
            atomic(
                root
                / "market"
                / symbol
                / str(minutes)
                / target.with_suffix(".aggregated").name,
                b"ok",
            )


def ingest(root, symbol, start, end):
    if not re.fullmatch("[A-Z0-9]{2,30}USDT", symbol) or start >= end:
        raise ValueError("Invalid contract or interval")
    store = Store(root)
    while start < end:
        stop = min(end, start + timedelta(days=7))
        path = (
            root / "market" / symbol / "1" / f"{start.date()}_{stop.date()}.aggregated"
        )
        if not (path.exists() and path.with_suffix(".parquet").exists()):
            store.measure()
            store.files(datetime.now(timezone.utc).timestamp())
            if not store.heavy or store.sizes["market"] >= 20 * 10**9:
                raise RuntimeError("Storage budget reached")
            (root / "temp").mkdir(exist_ok=True)
            with tempfile.NamedTemporaryFile(
                mode="w", dir=root / "temp", suffix=".tmp"
            ) as f:
                out = csv.writer(f)
                out.writerow(("timestamp", "open", "high", "low", "close", "volume"))
                out.writerows(fetch(symbol, start, stop))
                f.flush()
                pack(root, symbol, f.name, start, stop)
        start = stop


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("start", type=midnight)
    parser.add_argument("end", type=midnight)
    args = parser.parse_args()
    base = Path(os.getenv("BOT_DATA_DIR", Path(__file__).parent / "data")) / "bybit"
    base.mkdir(exist_ok=True, parents=True)
    ingest(base, args.symbol, args.start, args.end)
