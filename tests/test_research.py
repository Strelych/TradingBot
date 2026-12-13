import sqlite3
from types import SimpleNamespace
import research
import market
import server


def test_regimes():
    x = dict(
        spread=0.0002,
        vol_rel=1,
        adx=31,
        percentile=0.4,
        slope=-0.005,
        mtf=-2,
        fresh=True,
    )
    assert research.classify(x, 0.001) == "bear"
    assert research.classify(dict(x, mtf=2, slope=0.002), 0.001) == "bull"
    assert research.classify(dict(x, btc=-0.08), 0.001) == "panic"
    assert research.classify(dict(x, spread=0.005), 0.001) == "illiquid"
    assert research.classify(dict(x, fresh=False), 0.001) == "uncertain"


def test_shrink():
    stats = research.estimate([("BTC", 1, 1)] * 3, "BTC", 1)
    assert 0 < stats["expected"] < 1 and stats["lower"] < 0


def test_shadow_ledger(tmp_path):
    db = sqlite3.connect(":memory:")
    m = market.Market(tmp_path, SimpleNamespace(level=0))
    m.universe = dict(verified=True, day=0, symbols=["A"])
    m.metrics["A"] = dict(ts=500)
    lab = research.Lab(db, m)
    frame = dict(
        ts=500,
        reg=dict(vol_rel=1),
        trend="NEUTRAL",
        mtf={},
        sr=dict(atr=1),
        bo=dict(active=False),
        atr15=1,
    )
    for t, bid in [(500, 100), (501, 99), (502, 95)]:
        lab.observe(
            "A",
            t,
            frame,
            bid,
            bid + 0.01,
            0,
            0,
            [],
            server.CONFIG,
            server.manage_position,
            "AUTO",
        )
    assert not lab.winner("A", 502)
    assert db.execute("SELECT count(*) FROM trials WHERE net_r<0").fetchone()[0] > 0


def test_new_signals_both_sides():
    from signals import signals

    for a in ("PULLBACK", "MEAN_REVERSION", "GRID"):
        for sign in (-1, 1):
            trend = "BULLISH" if sign > 0 else "BEARISH"
            frame = dict(
                trend=trend,
                mtf={"5": trend},
                bo=dict(active=False),
                atr15=1,
                reg=dict(
                    ema=100 + sign * 3 if a == "MEAN_REVERSION" else 100,
                    adx=30 if a == "PULLBACK" else 15,
                    slope=sign,
                ),
                sr=dict(atr=1, closes=[100, 100, 100 + sign]),
            )
            sig = next(signals(a, server.CONFIG, 99.99, 100.01, frame, 0, 0, []))
            assert sig.side == ("Buy" if sign > 0 else "Sell")
            assert sign * (sig.tp - sig.entry) > 0 and sign * (sig.entry - sig.sl) > 0
