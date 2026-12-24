"""Public linear perpetual market. Never backfill membership with today's winners."""

import asyncio
import gzip
import json
import logging
import statistics
import time
from collections import deque
from storage import DAY, atomic

log = logging.getLogger(__name__)


class RestPacer:
    """One budget for scans, indicators and candles. Never burst after a stall."""

    def __init__(self):
        self.lock = asyncio.Lock()
        self.next_request = self.blocked_until = 0.0
        self.requests = self.limits = 0
        self.slow_until = 0.0
        self.candle_rest = self.candle_ws = 0
        self.hour_reuse = 0

    async def acquire(self):
        async with self.lock:
            while True:
                delay = max(self.blocked_until, self.next_request) - time.monotonic()
                if delay <= 0:
                    break
                await asyncio.sleep(delay)
            now = time.monotonic()
            self.next_request = now + (0.5 if now < self.slow_until else 0.32)
            self.requests += 1

    def pause(self, headers, minimum):
        delay = minimum
        for key, scale, base in (
            ("Retry-After", 1, 0),
            ("X-Bapi-Limit-Reset-Timestamp", 1000, time.time()),
        ):
            try:
                delay = max(delay, float(headers.get(key, 0)) / scale - base)
            except (TypeError, ValueError):
                pass
        self.blocked_until = max(self.blocked_until, time.monotonic() + delay + 0.1)
        self.slow_until = self.blocked_until + 120

    def report(self):
        return dict(
            requests=self.requests,
            limits=self.limits,
            candles_rest=self.candle_rest,
            candles_ws=self.candle_ws,
            hourly_reused=self.hour_reuse,
            wait=round(max(0, self.blocked_until - time.monotonic()), 1),
        )


def turnover(rows, day):
    by_day = {int(r[0]) // 1000: float(r[6]) for r in rows}
    values = [by_day.get(day - i * DAY, 0) for i in range(1, 8)]
    return statistics.median(values) if min(values) > 0 else None


async def scan(get, now):
    day = int(now // DAY) * DAY
    candidates = {}
    cursor = ""
    while True:
        page = await get("instruments-info", limit=1000, cursor=cursor)
        for it in page["list"]:
            if (
                it["status"] == "Trading"
                and it.get("symbolType", "") in ("", "innovation")
                and it["contractType"] == "LinearPerpetual"
                and it["settleCoin"] == "USDT"
                and int(it["launchTime"]) <= (day - 90 * DAY) * 1000
            ):
                candidates[it["symbol"]] = it["launchTime"]
        cursor = page.get("nextPageCursor")
        if not cursor:
            break

    async def rank(symbol):
        for retry in range(2):
            try:
                result = await get(
                    "kline", symbol=symbol, interval="D", limit=8, end=day * 1000 - 1
                )
                return turnover(result["list"], day)
            except (ValueError, KeyError, OSError):
                await asyncio.sleep(0.5)
        return False

    scores, failed = {}, []
    names = sorted(candidates)
    for i in range(0, len(names), 5):
        group = names[i : i + 5]
        for s, score in zip(group, await asyncio.gather(*(rank(s) for s in group))):
            if score is False:
                failed.append(s)
            elif score:
                scores[s] = score
        await asyncio.sleep(0.28)
    top = sorted(scores, key=scores.get, reverse=True)[:20]
    return dict(
        day=day,
        observed=int(now),
        symbols=top,
        turnover=scores,
        failed=failed,
        eligible=len(names),
        verified=not failed and len(top) == 20,
    )


class Market:
    def __init__(self, root, store):
        self.root, self.store = root, store
        self.universe = {}
        self.flow = {}
        self.returns = {}
        self.metrics = {}
        self.sampled = {}
        self.queue = deque(maxlen=4096)
        self.dropped = 0
        self.errors = {}

    def record(self, symbol, kind, now, row, interval):
        if ("orderbook" if kind in ("orderbook", "ticks") else "market") in getattr(
            self.store, "capped", []
        ):
            return
        key = (symbol, kind)
        if self.store.level >= 90 or now - self.sampled.get(key, 0) < interval * (
            6 if self.store.level >= 80 else 1
        ):
            return
        self.sampled[key] = now
        if len(self.queue) == self.queue.maxlen:
            self.dropped += 1
        self.queue.append((kind, [now, symbol, row()]))

    def trade(self, symbol, trades, now):
        flow = self.flow.setdefault(symbol, deque(maxlen=2000))
        volume = sum(float(r["v"]) for r in trades)
        signed = sum(float(r["v"]) * (1 if r["S"] == "Buy" else -1) for r in trades)
        flow.append((now, signed, volume))
        self.record(symbol, "ticks", now, lambda: list(trades[-20:]), 1)

    def imbalance(self, symbol, now):
        rows = [r for r in self.flow.get(symbol, []) if r[0] >= now - 60]
        return sum(r[1] for r in rows) / (sum(r[2] for r in rows) or 1)

    def write(self, batch):
        grouped = {}
        for kind, row in batch:
            grouped.setdefault((kind, int(row[0] // 3600)), []).append(
                json.dumps(row, separators=(",", ":"))
            )
        for (kind, hour), rows in grouped.items():
            path = self.root / kind / f"{hour}.jsonl.gz"
            path.parent.mkdir(parents=True, exist_ok=True)
            with gzip.open(path, "at", compresslevel=2) as f:
                f.write("\n".join(rows) + "\n")

    async def writer(self):
        while True:
            await asyncio.sleep(10)
            batch = list(self.queue)
            self.queue.clear()
            if batch:
                try:
                    await asyncio.to_thread(self.write, batch)
                except OSError as err:
                    self.dropped += len(batch)
                    self.errors["write"] = str(err)
                else:
                    self.errors.pop("write", None)

    async def schedule(self, get, apply):
        while True:
            now = time.time()
            day = int(now // DAY) * DAY
            path = self.root / "universe" / f"{day}.json"
            try:
                if self.universe.get("day") != day or not self.universe.get("verified"):
                    self.universe = (
                        json.loads(path.read_text()) if path.exists() else {}
                    )
                    if not self.universe.get("verified") and self.store.heavy:
                        self.universe = await scan(get, now)
                        atomic(path, json.dumps(self.universe).encode())
                if self.universe.get("symbols"):
                    await apply(self.universe["symbols"])
                self.errors.pop("scan", None)
            except Exception as err:
                self.errors["scan"] = str(err)
                log.warning("Universe %s", err)
            await asyncio.sleep(
                min(
                    60 if self.universe.get("verified") else 900,
                    max(1, day + DAY - time.time()),
                )
            )

    def roll_hour(self, symbol, bars, hour):
        """Append one completed hourly return, retaining the original 720-hour window."""
        old = self.returns.get(symbol, {})
        if len(old) != 720 or len(bars) < 3 or max(old) != hour - 7200:
            return False
        prev, last, sentinel = bars[-3:]
        if [int(bar[0]) for bar in (prev, last, sentinel)] != [
            (hour - offset) * 1000 for offset in (7200, 3600, 0)
        ]:
            return False
        a, b = float(prev[4]), float(last[4])
        if not (0 < a < float("inf") and 0 < b < float("inf")):
            return False
        recent = {t: v for t, v in old.items() if t >= hour - 720 * 3600}
        if len(recent) != 719:
            return False
        recent[hour - 3600] = b / a - 1
        self.returns[symbol] = recent
        return True

    async def poll(self, get, symbols):
        while True:
            try:
                quotes = {r["symbol"]: r for r in (await get("tickers"))["list"]}
                self.errors.pop("poll", None)
                for s in sorted(set(symbols()) | {"ETHUSDT", "BTCUSDT"}):
                    try:
                        q = quotes[s]
                        now = time.time()
                        hour = int(now // 3600) * 3600
                        if max(self.returns.get(s, {}), default=0) < hour - 3600:
                            bars = (
                                await get("kline", symbol=s, interval="60", limit=722)
                            )["list"]
                            closes = {
                                int(k[0]) // 1000: float(k[4])
                                for k in bars
                                if int(k[0]) // 1000 < hour
                            }
                            self.returns[s] = {
                                t: p / closes[t - 3600] - 1
                                for t, p in closes.items()
                                if t - 3600 in closes
                            }
                        oi = (
                            await get(
                                "open-interest", symbol=s, intervalTime="5min", limit=2
                            )
                        )["list"]
                        oi = sorted(oi, key=lambda r: int(r["timestamp"]))
                        if len(oi) < 2 or now - int(oi[-1]["timestamp"]) / 1000 > 900:
                            raise ValueError("stale open interest")
                        change = (
                            float(oi[-1]["openInterest"]) / float(oi[0]["openInterest"])
                            - 1
                        )
                        metric = dict(
                            ts=now,
                            oi=change,
                            funding=float(q["fundingRate"]),
                            next_funding=int(q["nextFundingTime"]) / 1000,
                            mark=float(q["markPrice"]),
                        )
                        self.metrics[s] = metric
                        self.record(s, "indicators", now, lambda: metric, 55)
                        self.errors.pop(s, None)
                    except (
                        OSError,
                        ValueError,
                        KeyError,
                        IndexError,
                        ZeroDivisionError,
                    ) as err:
                        self.errors[s] = str(err)
                    await asyncio.sleep(0.15)
            except Exception as err:
                self.errors["poll"] = str(err)
            await asyncio.sleep(60)
