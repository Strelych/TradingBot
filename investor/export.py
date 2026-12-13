"""Publish a fixed, read-only projection of the local paper account."""

import base64
import json
import os
import time
from pathlib import Path
from urllib.request import HTTPRedirectHandler, ProxyHandler, Request, build_opener

from websockets.sync.client import connect


class NoRedirect(HTTPRedirectHandler):
    def redirect_request(self, *args):
        return None


def select(row, fields):
    return {key: row.get(key) for key in fields.split()}


def snapshot(tick, risk, trades, research):
    health = tick["health"]
    if health["paper"] is not True or health["feed"] != "bybit":
        raise ValueError("Unexpected account")
    stats = tick["stats"]
    positions = tick["open_positions"]
    fresh = health["ws_connected"] and health["last_tick_age"] < 5
    valued = fresh and not risk.get("stale") and all(
        p.get("current_pnl") is not None for p in positions
    )
    return {
        "time": int(time.time()),
        "running": tick["is_trading"] and not health["risk_halt"],
        "fresh": fresh,
        "practice": health["practice"],
        "account": select(stats, "initial_balance total_pnl total_trades winning_trades start_time"),
        "equity": risk["equity"] if valued else None,
        "drawdown": risk["dd"] if valued else None,
        "curve": [[ts, value, dd] for ts, value, dd in risk["curve"]
                  if ts >= stats["start_time"]],
        "positions": [
            select(p, "symbol strategy side qty entry_price current_price current_pnl entry_time")
            for p in positions
        ],
        "orders": [
            select(p, "symbol strategy side price current_price qty age_sec")
            for p in tick["pending_orders"]
        ],
        "trades": [
            select(t, "symbol strategy side entry_price exit_price exit_timestamp pnl")
            for t in trades if t["exit_timestamp"] >= stats["start_time"]
        ],
        "learning": [
            select(row, "strategy side count target total net approved stage")
            for row in research["progress"]
        ],
    }


def main():
    out = Path(os.environ["RUNTIME_DIRECTORY"])
    secret = (Path(os.environ["CREDENTIALS_DIRECTORY"]) / "panel").read_bytes().strip()
    headers = {"Authorization": "Basic " + base64.b64encode(b"admin:" + secret).decode()}
    opener = build_opener(ProxyHandler({}), NoRedirect())

    def get(path):
        request = Request("http://127.0.0.1:8765/api/" + path, headers=headers)
        with opener.open(request, timeout=4) as response:
            return json.load(response)

    previous = None
    refresh = 0
    while True:
        try:
            with connect("ws://127.0.0.1:8765/ws", additional_headers=headers,
                         open_timeout=4, close_timeout=1, proxy=None) as ws:
                tick = json.loads(ws.recv(timeout=4))
                if tick["type"] == "state":
                    tick = json.loads(ws.recv(timeout=4))
                if tick["type"] != "ticker_update":
                    raise ValueError("Unexpected message")
            key = (tick["stats"]["start_time"], tick["stats"]["total_trades"])
            if previous != key or time.monotonic() >= refresh:
                trades = get("trades?limit=100")
                research = get("research")
                previous = key
                refresh = time.monotonic() + 30
            data = snapshot(tick, get("risk"), trades, research)
            tmp = out / "snapshot.tmp"
            tmp.write_text(json.dumps(data, allow_nan=False, separators=(",", ":")))
            tmp.replace(out / "snapshot.json")
        except Exception as error:
            print("Snapshot unavailable:", type(error).__name__, flush=True)
            previous = None
        time.sleep(3)


if __name__ == "__main__":
    main()
