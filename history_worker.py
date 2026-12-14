"""Public data only. /live is read-only, /history never mounted by the account."""

import csv
import gzip
import json
import logging
import os
import shutil
import tempfile
import time
from datetime import datetime, timezone
from pathlib import Path
from urllib.parse import urlencode
from urllib.request import urlopen
from urllib.error import HTTPError

import download
import history
from storage import DAY, atomic

ROOT = Path("/history")
LIVE = Path("/live/live.json")
CORE = ["BTCUSDT", "ETHUSDT", "SOLUSDT", "XRPUSDT"]
CAP = 20 * 10**9
last_limit = None
cooldown = 0


def budget():
    size = sum(p.stat().st_size for p in ROOT.rglob("*") if p.is_file())
    disk = shutil.disk_usage(ROOT)
    return size < CAP - 100_000_000 and disk.free > max(5 * 10**9, disk.total * 0.16)


def wait():
    global last_limit, cooldown
    while True:
        time.sleep(2)
        try:
            live = json.loads(LIVE.read_bytes())
            rest = live["rest"]
            if last_limit is not None and last_limit != rest["limits"]:
                cooldown = time.time() + 180
            last_limit = rest["limits"]
            if (
                live["healthy"]
                and not rest["wait"]
                and time.time() - live["ts"] < 10
                and time.time() > cooldown
            ):
                return live
        except (OSError, ValueError, KeyError):
            pass


def request(url):
    global cooldown
    while True:
        wait()
        try:
            with urlopen(url, timeout=20) as r:
                body = json.load(r)
                if r.headers.get("X-Bapi-Limit-Status") == "0":
                    cooldown = time.time() + 60
            if body.get("retCode") not in (10006, 429):
                return body
            cooldown = time.time() + 180
        except HTTPError as e:
            if e.code not in (403, 429):
                raise
            cooldown = time.time() + max(600, int(e.headers.get("Retry-After", "0")))
        print("Bybit cooldown", cooldown, flush=True)


def get(endpoint, symbol, **params):
    data = request(
        "https://api.bybit.com/v5/market/"
        + endpoint
        + "?"
        + urlencode(dict(category="linear", symbol=symbol, **params))
    )
    if data["retCode"]:
        raise ValueError(data.get("retMsg"))
    return data["result"]["list"]


def chunk(s, t, end):
    name = f"{t}-{end}"
    dest = ROOT / "aux" / s / (name + ".json.gz")
    if dest.exists():
        return
    if not budget():
        raise RuntimeError("Storage limit")
    start, stop = [datetime.fromtimestamp(ts, timezone.utc) for ts in (t, end)]
    turnover = []
    with tempfile.NamedTemporaryFile(mode="w", dir=ROOT) as f:
        out = csv.writer(f)
        out.writerow(["timestamp", "open", "high", "low", "close", "volume"])
        for row in download.fetch(s, start, stop, request):
            out.writerow(row[:6])
            turnover.append(float(row[6]))
        f.flush()
        history.pack(ROOT, s, f.name, start, stop)
    funding = get(
        "funding/history", s, startTime=t * 1000, endTime=end * 1000 - 1, limit=200
    )
    oi = []
    for hour in range(t, end, 180 * 3600):
        oi.extend(
            get(
                "open-interest",
                s,
                intervalTime="1h",
                startTime=hour * 1000,
                endTime=min(end, hour + 180 * 3600) * 1000 - 1,
                limit=200,
            )
        )
    atomic(
        dest,
        gzip.compress(
            json.dumps(dict(turnover=turnover, funding=funding, oi=oi)).encode()
        ),
    )
    print("packed", s, name, len(turnover), len(funding), len(oi), flush=True)


def run(symbols, start, end, contracts, label):
    import portfolio
    import server

    funding = {}
    for s in symbols:
        funding[s] = {}
        for path in (ROOT / "aux" / s).glob("*.json.gz"):
            for r in json.loads(gzip.decompress(path.read_bytes()))["funding"]:
                funding[s][int(r["fundingRateTimestamp"]) // 1000] = float(
                    r["fundingRate"]
                )

    def stream(s):
        expected = start
        for row in portfolio.packed(ROOT / "market" / s):
            if start <= row[0] < end:
                if row[0] != expected:
                    raise ValueError(f"{s}: missing minute at {expected}")
                expected += 60
                yield row
        if expected != end:
            raise ValueError(f"{s}: incomplete history at {expected}")

    def progress(count, ts):
        if not count or count == 4320 or count % 14400 == 0:
            print(
                label,
                "minutes",
                count,
                "of",
                (end - start) // 60,
                "symbols",
                len(symbols),
                flush=True,
            )
        atomic(
            ROOT / (label + ".progress.json"),
            json.dumps(
                dict(
                    ts=time.time(),
                    minute=ts,
                    processed=count,
                    total=(end - start) // 60,
                    symbols=symbols,
                    revision=os.environ.get("BOT_REVISION"),
                )
            ).encode(),
        )

    report = portfolio.replay(
        server,
        {s: stream(s) for s in symbols},
        "AUTO",
        contracts,
        funding,
        progress=progress,
    )
    atomic(
        ROOT / (label + ".json"),
        json.dumps(
            dict(report, start=start, end=end, revision=os.environ.get("BOT_REVISION"))
        ).encode(),
    )
    progress((end - start) // 60, end)
    print(label, report, flush=True)


def main():
    logging.disable(logging.INFO)
    anchor = ROOT / "anchor"
    if not anchor.exists():
        atomic(anchor, str(int(time.time() // DAY) * DAY).encode())
    end = int(anchor.read_text())
    for years in (1, 2):
        start = end - years * 365 * DAY
        target = end - (years - 1) * 365 * DAY
        label = f"auto-{years}y"
        if (ROOT / (label + ".json")).is_file():
            continue
        contracts = {}
        for s in CORE:
            contracts[s] = contract(s, start, end)
        for t in range(start, target, 7 * DAY):
            for s in CORE:
                while not budget():
                    time.sleep(300)
                chunk(s, t, min(target, t + 7 * DAY))
        run(CORE, start, end, contracts, label)
    # Only use a fixed list and complete common periods for cross-symbol AUTO.
    if not (ROOT / "auto-liquid.json").exists():
        extra = [
            s
            for s in wait()["symbols"]
            if s not in CORE and s.isalnum() and s.endswith("USDT")
        ]
        start = end - 365 * DAY
        contracts = {s: contract(s, start, end) for s in CORE}
        for s in extra:
            try:
                info = contract(s, start, end)
                for t in range(start, end, 7 * DAY):
                    while not budget():
                        time.sleep(300)
                    chunk(s, t, min(end, t + 7 * DAY))
                contracts[s] = info
            except (ValueError, OSError) as exc:
                print("skipped", s, str(exc))
        if len(contracts) > len(CORE):
            run(list(contracts), start, end, contracts, "auto-liquid")


def contract(s, start, end):
    rows = get("instruments-info", s)
    if not rows or int(rows[0]["launchTime"]) > start * 1000:
        raise ValueError("Missing or short contract history")
    atomic(ROOT / "contracts" / f"{s}-{end}.json", json.dumps(rows[0]).encode())
    return contract_info(rows[0])


def contract_info(row):
    q = row["lotSizeFilter"]
    return dict(
        tick=float(row["priceFilter"]["tickSize"]),
        min_qty=float(q["minOrderQty"]),
        qty_step=float(q["qtyStep"]),
        min_value=float(q.get("minNotionalValue", 5)),
    )


def replay_cached():
    """Retry the expanded series from its saved contract snapshots without REST."""
    logging.disable(logging.INFO)
    if (ROOT / "auto-liquid.json").exists():
        return
    end = int((ROOT / "anchor").read_text())
    start = end - 365 * DAY
    contracts = {}
    for path in sorted((ROOT / "contracts").glob(f"*-{end}.json")):
        row = json.loads(path.read_text())
        s = row["symbol"]
        if not (
            s.isalnum()
            and s.endswith("USDT")
            and path.name == f"{s}-{end}.json"
            and int(row["launchTime"]) <= start * 1000
        ):
            raise ValueError(f"Invalid cached contract {path.name}")
        for t in range(start, end, 7 * DAY):
            stop = min(end, t + 7 * DAY)
            if not (ROOT / "aux" / s / f"{t}-{stop}.json.gz").is_file():
                raise ValueError(f"{s}: incomplete auxiliary history at {t}")
        contracts[s] = contract_info(row)
    if not set(CORE) < contracts.keys():
        raise ValueError("Missing core or expanded contracts")
    run(list(contracts), start, end, contracts, "auto-liquid")


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        os.environ.update(BOT_FEED="demo", BOT_DATA_DIR=work)
        if os.environ.get("HISTORY_CACHED_ONLY") == "1":
            replay_cached()
        else:
            main()
