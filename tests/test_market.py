import asyncio
import duckdb
import pytest
import market
import history
from download import midnight


def test_universe():
    d = 86400 * 200

    async def get(ep, **params):
        if ep == "instruments-info":
            return {
                "list": [
                    dict(
                        symbol=str(i),
                        launchTime=0 if i < 22 else d * 1000,
                        contractType="LinearPerpetual",
                        status="Trading",
                        settleCoin="USDT",
                    )
                    for i in range(23)
                ]
            }
        i = int(params["symbol"])
        return {
            "list": [
                [(d - j * 86400) * 1000, 0, 0, 0, 0, 0, 100000 if j == 0 else i]
                for j in range(7 if i == 21 else 8)
            ]
        }

    result = asyncio.run(market.scan(get, d + 600))
    assert result["verified"] and result["symbols"] == list(map(str, range(20, 0, -1)))


def test_pack(tmp_path):
    start, end = map(midnight, ("2025-01-01", "2025-01-02"))
    path = tmp_path / "test.csv"
    header = "timestamp,open,high,low,close,volume\n"
    bars = [
        f"{(int(start.timestamp()) + i * 60) * 1000},2,3,1,2,4\n" for i in range(1440)
    ]
    path.write_text(header + "".join(bars))
    history.pack(tmp_path, "BTCUSDT", path, start, end)
    assert len(list(tmp_path.rglob("*.parquet"))) == 6
    from portfolio import packed

    assert len(list(packed(tmp_path / "market" / "BTCUSDT"))) == 1440
    daily = next(tmp_path.glob("hourly/*/1440/*.parquet"))
    assert duckdb.read_parquet(str(daily)).fetchall() == [
        (int(start.timestamp()), 2, 3, 1, 2, 5760)
    ]
    path.write_text(header + "".join(bars[1:]))
    with pytest.raises(ValueError):
        history.pack(tmp_path, "BTCUSDT", path, start, end)


def test_synchronized():
    from portfolio import synchronized

    with pytest.raises(ValueError):
        list(synchronized({"a": [[0], [60]], "b": [[0]]}))
    with pytest.raises(ValueError):
        list(synchronized({"a": [[0]], "b": [[60]]}))


def test_next_day_rescans(tmp_path, monkeypatch):
    from types import SimpleNamespace

    class Done(Exception):
        pass

    today = int(market.time.time() // 86400) * 86400
    m = market.Market(tmp_path, SimpleNamespace(heavy=True))
    m.universe = dict(day=today - 86400, verified=True, symbols=["A"])

    async def scan(get, now):
        return dict(day=today, verified=True, symbols=["B"])

    async def apply(symbols):
        assert symbols == ["B"]

    async def sleep(value):
        raise Done

    monkeypatch.setattr(market, "scan", scan)
    monkeypatch.setattr(asyncio, "sleep", sleep)
    with pytest.raises(Done):
        asyncio.run(m.schedule(None, apply))
    assert m.universe["day"] == today and m.universe["symbols"] == ["B"]


def test_writer_recovers_without_erasing_other_errors_or_drops(tmp_path, monkeypatch):
    m = market.Market(tmp_path, None)
    m.errors["poll"] = "offline"

    async def one_batch(delay):
        if not m.queue:
            raise asyncio.CancelledError

    def fail_write(batch):
        raise OSError("disk full")

    def send_batch():
        m.queue.append(("ticks", [123, "BTCUSDT", []]))
        with pytest.raises(asyncio.CancelledError):
            asyncio.run(m.writer())

    monkeypatch.setattr(asyncio, "sleep", one_batch)
    with monkeypatch.context() as patch:
        patch.setattr(m, "write", fail_write)
        send_batch()
    assert m.errors["write"] == "disk full"
    send_batch()
    assert m.dropped == 1
    assert m.errors == {"poll": "offline"}
    assert (tmp_path / "ticks" / "0.jsonl.gz").is_file()
