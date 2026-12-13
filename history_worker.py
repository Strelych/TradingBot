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
        for row in portfolio.packed(ROOT / "market" / s):
            if start <= row[0] < end:
                yield row

    report = portfolio.replay(
        server, {s: stream(s) for s in symbols}, "AUTO", contracts, funding
    )
    atomic(
        ROOT / (label + ".json"),
        json.dumps(dict(report, start=start, end=end)).encode(),
    )
    print(label, report, flush=True)


def main():
    logging.disable(logging.INFO)
    anchor = ROOT / "anchor"
    if not anchor.exists():
        atomic(anchor, str(int(time.time() // DAY) * DAY).encode())
    end = int(anchor.read_text())
    contracts = {}
    extra = []
    for years in (1, 2):
        start = end - years * 365 * DAY
        target = end - (years - 1) * 365 * DAY
        for symbols in (CORE, extra):
            if not symbols:
                continue
            for s in symbols:
                rows = get("instruments-info", s)
                if not rows or int(rows[0]["launchTime"]) > start * 1000:
                    continue
                q = rows[0]["lotSizeFilter"]
                contracts[s] = dict(
                    tick=float(rows[0]["priceFilter"]["tickSize"]),
                    min_qty=float(q["minOrderQty"]),
                    qty_step=float(q["qtyStep"]),
                    min_value=float(q.get("minNotionalValue", 5)),
                )
                atomic(
                    ROOT / "contracts" / f"{s}-{end}.json", json.dumps(rows[0]).encode()
                )
            eligible = [s for s in symbols if s in contracts]
            for t in range(start, target, 7 * DAY):
                for s in eligible:
                    while not budget():
                        time.sleep(300)
                    chunk(s, t, min(target, t + 7 * DAY))
            if symbols is CORE:
                if len(eligible) != 4:
                    raise ValueError("Incomplete core")
                run(CORE, start, end, contracts, f"auto-{years}y")
        if years == 1:
            extra = [
                s
                for s in wait()["symbols"]
                if s not in CORE and s.isalnum() and s.endswith("USDT")
            ]
            for s in extra:
                try:
                    rows = get("instruments-info", s)
                    if rows and int(rows[0]["launchTime"]) <= start * 1000:
                        for t in range(start, end, 7 * DAY):
                            chunk(s, t, min(end, t + 7 * DAY))
                except (ValueError, OSError) as exc:
                    print("skipped", s, str(exc))
            extra = []


if __name__ == "__main__":
    with tempfile.TemporaryDirectory() as work:
        os.environ.update(BOT_FEED="demo", BOT_DATA_DIR=work)
        main()
