import asyncio
import time
from types import SimpleNamespace

import market
import server


def test_pacing_under_concurrency():
    async def run():
        pacer = market.RestPacer()

        async def hit():
            await pacer.acquire()
            return time.monotonic()

        a, b, c = await asyncio.gather(hit(), hit(), hit())
        assert b - a >= 0.17 and c - b >= 0.17
        assert pacer.requests == 3

    asyncio.run(run())


def test_rate_limit_retries_and_pause(monkeypatch):
    class Response:
        def __init__(self, status, code, headers):
            self.status, self.code, self.headers = status, code, headers

        async def __aenter__(self):
            return self

        async def __aexit__(self, *args):
            pass

        async def json(self):
            return {"retCode": self.code, "result": {"list": [1]}}

    replies = iter(
        [
            Response(200, 10006, {"Retry-After": "5"}),
            Response(
                429,
                None,
                {"X-Bapi-Limit-Reset-Timestamp": str((time.time() + 10) * 1000)},
            ),
            Response(200, 0, {}),
            Response(403, None, {}),
        ]
    )
    pacer = market.RestPacer()
    waits = []

    async def acquire():
        waits.append(pacer.report()["wait"])
        pacer.blocked_until = 0

    async def close():
        session.closed = True

    pacer.acquire = acquire
    session = SimpleNamespace(
        closed=False, get=lambda *a, **k: next(replies), close=close
    )
    monkeypatch.setattr(
        server, "state", SimpleNamespace(pacer=pacer, http_session=session)
    )
    monkeypatch.setattr(server, "_rest_state", dict(server._rest_state))
    assert asyncio.run(server.fetch_json("test"))["result"]["list"] == [1]
    assert waits[1] >= 5 and waits[2] >= 9 and pacer.limits == 2
    assert asyncio.run(server.fetch_json("test")) is None
    assert session.closed and pacer.report()["wait"] >= 600


def test_candles_expire_at_bar_boundary(monkeypatch):
    clock = [100 * 60 + 1]
    calls = []

    async def fetch(url, params, ep):
        calls.append(ep)
        end = int(clock[0] // 60)
        return {"result": {"list": [[(end - i) * 60000] for i in range(60)]}}

    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: clock[0]))
    monkeypatch.setattr(server, "state", SimpleNamespace(candle_cache={}))
    monkeypatch.setattr(server, "fetch_json", fetch)
    for t in (6001, 6059, 6060):
        clock[0] = t
        assert asyncio.run(server.get_klines("A", "1", 60))[-1][0] == t // 60 * 60000
    assert calls == ["kline", "kline"]
