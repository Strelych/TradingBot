"""Export closed Bybit linear one-minute klines, UTC [start, end)."""

import argparse
import csv
import json
import sys
import time
from datetime import date, datetime, timezone
from urllib.parse import urlencode
from urllib.request import urlopen


def fetch(symbol, start, end,request=None):
    cursor = int(start.timestamp()) * 1000
    stop = int(end.timestamp()) * 1000
    if not cursor < stop <= int(time.time() // 60) * 60000:
        raise ValueError("Check UTC dates")
    batch = 1000
    while cursor < stop:
        last = min(cursor + 60000 * batch, stop)
        query = urlencode(
            dict(category="linear", symbol=symbol, interval=1, start=cursor, end=last - 1, limit=batch)
        )
        url = "https://api.bybit.com/v5/market/kline?" + query
        for attempt in range(3):
            try:
                if request:
                    payload=request(url)
                else:
                    with urlopen(url, timeout=20) as response:
                        payload = json.load(response)
                break
            except OSError:
                if attempt == 2:
                    raise
                time.sleep(2**attempt)
        if payload["retCode"] != 0:
            if batch > 50 and "Get kline failed" in payload["retMsg"]:
                batch //= 2
                continue
            raise ValueError(payload["retMsg"])
        for bar in reversed(payload["result"]["list"]):
            if int(bar[0]) != cursor:
                raise ValueError(f"Missing candle at {cursor}")
            yield bar[:7] if request else bar[:6]
            cursor += 60000
        if cursor != last:
            raise ValueError(f"Incomplete response at {cursor}")
        time.sleep(0.15)


def midnight(s):
    return datetime.combine(date.fromisoformat(s), datetime.min.time(), timezone.utc)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("symbol")
    parser.add_argument("start", type=midnight)
    parser.add_argument("end", type=midnight)
    args = parser.parse_args()
    writer = csv.writer(sys.stdout)
    writer.writerow(["timestamp", "open", "high", "low", "close", "volume"])
    writer.writerows(fetch(args.symbol, args.start, args.end))
