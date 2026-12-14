import asyncio
import json
import time
from copy import deepcopy
from types import SimpleNamespace

import pytest

import exit_study
import history_worker as worker
import pullback_study as pb
import server
import test_adaptive
import test_engine

account = test_engine.account
S = "BTCUSDT"


@pytest.mark.parametrize("tf", server.CANDLE_INTERVALS)
def test_closed_ws_and_rest_repair(account, monkeypatch, tf):
    width = int(tf) * 60000
    boundary = 200 * width
    stamp = boundary / 1000 + 1
    monkeypatch.setattr(server, "time", SimpleNamespace(time=lambda: stamp))
    monkeypatch.setattr(
        server, "fetch_json", lambda *a, **kw: pytest.fail("unexpected REST")
    )
    key = S, tf
    bars = [[i * width, "2", "3", "1", "2", "50"] for i in range(98, 200)]
    account.candle_cache[key] = (102, boundary / 1000, bars)
    row = dict(
        start=boundary - width,
        end=boundary - 1,
        interval=tf,
        confirm=True,
        open="2",
        high="3",
        low="1",
        close="2.5",
        volume="120",
    )
    topic = f"kline.{tf}.{S}"
    for bad in (
        dict(confirm=False),
        dict(close="nan"),
        dict(high=".5"),
        dict(start=boundary),
        dict(end=boundary + 1),
        dict(interval="D"),
    ):
        server.confirmed_candle(topic, dict(row, **bad), stamp)
    server.confirmed_candle(topic, row, stamp - 2)
    assert account.candle_cache[key][2] is bars
    msg = dict(topic=topic, data=[row])
    asyncio.run(server.process_bybit_message(msg))
    asyncio.run(server.process_bybit_message(msg))
    updated = asyncio.run(server.get_klines(S, tf, 102))
    assert updated[-2][4] == "2.5" and updated[-1] == [boundary]
    assert updated[:-2] == bars[1:-1] and bars[-1][4] == "2"
    assert account.pacer.candle_ws == 1 and not account.pacer.candle_rest
    stamp += 2 * width / 1000
    server.confirmed_candle(
        topic, dict(row, start=boundary + width, end=boundary + 2 * width - 1), stamp
    )
    assert account.pacer.candle_ws == 1

    async def fetch(url, params, ep):
        return {"result": {"list": [[i * width] for i in range(202, 100, -1)]}}

    monkeypatch.setattr(server, "fetch_json", fetch)
    assert asyncio.run(server.get_klines(S, tf, 102))[-1] == [boundary + 2 * width]
    assert account.pacer.candle_rest == 1


def test_batched_topics():
    msgs = []

    async def send(payload):
        msgs.append(json.loads(payload))

    asyncio.run(
        server.candle_topics(SimpleNamespace(send=send), "subscribe", range(20))
    )
    assert len(msgs) == 5
    assert len({topic for msg in msgs for topic in msg["args"]}) == 100


def position(sign=1):
    return dict(
        strategy="PULLBACK",
        symbol=S,
        entry_price=100,
        entry_commission=0.1,
        qty=1,
        notional=100,
        spread_pct=0.0002,
        sl=100 - sign,
        tp=100 + 2 * sign,
        mfe=0,
        timestamp=100,
        side="Buy" if sign == 1 else "Sell",
        meta=dict(
            decision="test",
            risk=1.1,
            entry_friction=0.03,
            decision_time=100,
            observation="obs",
            regime="bull",
            estimate=dict(market_order=True),
            features=dict(trend5=sign, trend15=sign, flow=sign * 0.1),
        ),
    )


@pytest.mark.parametrize("sign", [1, -1])
def test_filter_before_outcome(sign):
    p = position(sign)
    cfg = dict(commission_taker=0.001, slippage_bps=2)
    before = deepcopy(p)
    d = pb.decide(p, cfg, {})
    assert p == before and d["independent"] and all(d["allow"].values())
    active = {"a": dict(pullback=d, results={})}
    p["meta"]["features"]["flow"] *= -1
    next_d = pb.decide(p, cfg, active)
    assert not next_d["independent"] and not next_d["allow"]["quality"]
    assert d["allow"]["quality"]
    active["a"]["results"]["base"] = {}
    cfg["commission_taker"] *= 2
    costly = pb.decide(p, cfg, active)
    assert costly["independent"] and costly["allow"] == dict(
        base=True, cost=False, quality=False, both=False
    )
    stats = pb.new(0)
    for decision, r in ((d, 1), (next_d, -1), (costly, -1)):
        pb.settle(stats, decision, p["side"], dict(net=r, r=r, stress=r - 0.1))
    rows = stats["outcomes"]
    assert rows["base"]["r"] == -1 and rows["base"]["independent"] == 2
    assert rows["cost"]["accepted"] == 2 and rows["both"]["r"] == 1
    assert rows["both"]["stress"] == pytest.approx(0.9)


def test_filter_recovery_invalid_and_old(account):
    now = time.time()
    a = test_adaptive.setup(account, now)
    o = exit_study.Observer(a)
    try:
        p = position()
        p["meta"].update(run=a.version, decision_time=now)
        p["timestamp"] = now
        before = deepcopy(p)
        o.capture("opened", p, now, account.frames[S]["info"])
        assert p == before and o.report()["pullback"]["pending"] == 1
        o.close()
        o = exit_study.Observer(a)
        assert o.report()["pullback"]["pending"] == 1
        o.capture(
            "closed",
            p,
            now + 2,
            -1,
            px=99,
            commission=0.1,
            reason="STOP_LOSS",
            valid=False,
        )
        assert o.report()["pullback"]["excluded"] == 1
        p["meta"]["decision"] = "second"
        o.capture("opened", p, now + 3, account.frames[S]["info"])
        o.capture(
            "closed",
            p,
            now + 4,
            0.3,
            px=100,
            commission=0.1,
            reason="TAKE_PROFIT",
            valid=True,
        )
        stats = o.report()["pullback"]
        assert stats["outcomes"]["base"]["r"] == pytest.approx(0.3 / 1.1)
        assert stats["pending"] == 0
        assert not o.error and not a.trials
    finally:
        o.close()
        a.close()


def test_cached_auto_no_network(tmp_path, monkeypatch):
    monkeypatch.setattr(worker, "ROOT", tmp_path)
    end = 500 * worker.DAY
    (tmp_path / "anchor").write_text(str(end))
    (tmp_path / "contracts").mkdir()
    symbols = worker.CORE + ["SUIUSDT"]
    for s in symbols:
        (tmp_path / "contracts" / f"{s}-{end}.json").write_text(
            json.dumps(
                dict(
                    symbol=s,
                    launchTime="0",
                    priceFilter=dict(tickSize=".01"),
                    lotSizeFilter=dict(qtyStep="1", minOrderQty="1"),
                )
            )
        )
        aux = tmp_path / "aux" / s
        aux.mkdir(parents=True)
        for t in range(end - 365 * worker.DAY, end, 7 * worker.DAY):
            part = aux / f"{t}-{min(end, t + 7 * worker.DAY)}.json.gz"
            part.touch()
    calls = []
    monkeypatch.setattr(worker, "run", lambda *a: calls.append(a))
    monkeypatch.setattr(worker, "get", lambda *a: pytest.fail("unexpected REST"))
    worker.replay_cached()
    assert set(calls[0][0]) == set(symbols) and calls[0][-1] == "auto-liquid"
    part.unlink()
    with pytest.raises(ValueError, match="incomplete"):
        worker.replay_cached()
