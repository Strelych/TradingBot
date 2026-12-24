"""Directional price forecasts for the research accounts only. No account DB writes."""

import asyncio
from array import array
from bisect import bisect_left, bisect_right
from collections import Counter, defaultdict, deque
from contextlib import closing
import hashlib
import json
import logging
import math
import os
from pathlib import Path
import sqlite3
import sys
import time

from fast_learning import PARAMS
import learning
import research
from storage import DAY, atomic

HORIZONS = (5, 15, 60, 240)
REV = "mid-v16-1"
REGIMES = (
    "bull",
    "bear",
    "range",
    "squeeze",
    "level",
    "breakout",
    "uncertain",
    "panic",
    "high_vol",
    "illiquid",
)
log = logging.getLogger(__name__)


def features(x):
    return learning.vector(x) + [float(x["regime"] == r) for r in REGIMES]


class Quotes:
    """Prices are targets only, never predictors. Every horizon is relative to the observation."""

    def __init__(self):
        self.ts = array("d")
        self.price = array("d")
        self.segment = array("I")

    def add(self, t, p):
        if not (p and math.isfinite(p) and p > 0):
            return
        self.segment.append(
            (self.segment[-1] + int(t - self.ts[-1] > 25)) if self.ts else 0
        )
        self.ts.append(t)
        self.price.append(p)

    def label(self, t, sign):
        points = []
        for h in (0, *HORIZONS):
            target = t + h * 60
            i = bisect_left(self.ts, target)
            if i >= len(self.ts) or self.ts[i] - target > 12:
                return
            if points and self.segment[i] != self.segment[points[0]]:
                return
            points.append(i)
        return self.ts[points[-1]], [
            10000 * sign * (self.price[i] / self.price[points[0]] - 1)
            for i in points[1:]
        ]


def build(db, version, now):
    since = now - 7 * DAY
    split = now - 1.5 * DAY
    prices = defaultdict(Quotes)
    for t, s, price in db.execute(
        "SELECT timestamp,symbol,price FROM market_snapshots WHERE timestamp>=? AND timestamp<? ORDER BY timestamp",
        (since, now),
    ):
        prices[s].add(t, price)
    seals = [
        json.loads(r[0])["start"] for r in db.execute("SELECT state FROM qualification")
    ]
    changes = defaultdict(list)
    for t, s in db.execute(
        "SELECT ts,symbol FROM journal WHERE kind='regime' AND version=? AND ts>=? AND ts<? ORDER BY ts",
        (version, since, now),
    ):
        changes[s].append(t)
    reasons = Counter()
    pools = defaultdict(lambda: deque(maxlen=12000))
    seen = set()
    # Read in decision order. Discard correlated copies of a ladder before
    # decoding the JSON. Outcomes, selection and exit fields cannot enter x.
    for t, s, a, side, why, body in db.execute(
        """SELECT ts,symbol,strategy,side,reason,body FROM journal INDEXED BY journal_kind
        WHERE kind='observation' AND version=? AND ts>=? AND ts<? ORDER BY ts,id""",
        (version, since, now - 14400),
    ):
        reasons["raw"] += 1
        key = (int(t // 300), s, a, side)
        if key in seen:
            reasons["duplicates"] += 1
            continue
        if side not in ("Buy", "Sell") or a not in research.STRATEGIES:
            continue
        sign = 1 if side == "Buy" else -1
        try:
            record = json.loads(body)
            x = record["features"]
            if (
                not x["fresh"]
                or not 0 <= t - x["ts"] < 180
                or x["strategy"] != a
                or x["symbol"] != s
                or x["direction"] != sign
            ):
                raise ValueError
            vec = features(x)
            if not all(map(math.isfinite, vec)):
                raise ValueError
        except (KeyError, ValueError, TypeError, OverflowError):
            reasons["invalid"] += 1
            continue
        seen.add(key)
        result = prices[s].label(t, sign)
        if not result:
            reasons["gaps"] += 1
            continue
        end, ys = result
        if t < split <= end or any(t < k + 120 * DAY and end >= k for k in seals):
            reasons["purged"] += 1
            continue
        # A separate target for the stability of the current regime for 60 min.
        stable = bisect_right(changes[s], t) == bisect_right(changes[s], t + 3600)
        eligible = record.get("rank", {}).get("eligible", False)
        pools[side, a, end < split].append(
            (t, end, s, vec, ys, stable, a, why != "допуск" or not eligible)
        )
    return pools, reasons, split


def score(test, preds):
    out = {}
    for i, h in enumerate(HORIZONS):
        err = sum(abs(r[4][i] - float(p[i])) for r, p in zip(test, preds)) / len(test)
        zero = sum(abs(r[4][i]) for r in test) / len(test)
        out[str(h)] = dict(mae=err, zero=zero, better=bool(err < zero))
    return out


def train(root, version, now):
    from catboost import CatBoostRegressor

    folder = root / "research" / "horizons16"
    folder.mkdir(exist_ok=True, parents=True)
    tag = hashlib.sha256(version.encode()).hexdigest()[:16]
    with closing(
        sqlite3.connect(f"file:{root / 'market_data.db'}?mode=ro", uri=True, timeout=12)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("PRAGMA cache_size=-16000")
        db.execute("BEGIN")
        pools, reasons, split = build(db, version, now)
    info = dict(
        revision=REV,
        series=version,
        checked=now,
        next=now + DAY,
        split=split,
        counts=reasons,
        models={},
        params=PARAMS,
    )
    digest = hashlib.sha256()
    for side in ("Buy", "Sell"):
        fit, test = [
            sorted(
                (
                    r
                    for (d, a, f), rows in pools.items()
                    if d == side and f == part
                    for r in rows
                ),
                key=lambda r: r[0],
            )
            for part in (True, False)
        ]
        for row in fit + test:
            digest.update(json.dumps(row, separators=(",", ":")).encode())
        counts = Counter(r[6] for r in fit)
        m = info["models"][side] = dict(
            training=len(fit),
            validation=len(test),
            rejected=sum(r[7] for r in fit + test),
            by_strategy=counts,
        )
        if len(fit) < 500 or len(test) < 100:
            continue
        assert max(r[1] for r in fit) < split <= min(r[0] for r in test)
        weights = [
            min(8.0, math.sqrt(max(counts.values()) / counts[r[6]])) for r in fit
        ]
        # Fixed units in bps. A fifth regression target (scaled to bps) estimates
        # the probability of retaining the classified state, not the next price.
        model = CatBoostRegressor(loss_function="MultiRMSE", **PARAMS)
        model.fit(
            [r[3] for r in fit],
            [r[4] + [100.0 * r[5]] for r in fit],
            sample_weight=weights,
        )
        preds = model.predict([r[3] for r in test], thread_count=2)
        hit = sum(r[5] for r in fit) / len(fit)
        m["errors"] = score(test, preds)
        m["regime"] = dict(
            brier=sum(
                (min(1, max(0, float(p[4]) * 0.01)) - r[5]) ** 2
                for r, p in zip(test, preds)
            )
            / len(test),
            constant=sum((hit - r[5]) ** 2 for r in test) / len(test),
        )
        name = f"{tag}-{int(now)}-{side}.cbm"
        model.save_model(str(folder / name))
        m["artifact"] = name
    info["dataset"] = digest.hexdigest()
    data = json.dumps(info, allow_nan=False).encode()
    atomic(folder / f"{tag}-{int(now)}.json", data)
    atomic(folder / "latest.json", data)
    for side in ("Buy", "Sell"):
        for p in sorted(folder.glob(f"{tag}-*-{side}.cbm"), reverse=True)[14:]:
            p.unlink(missing_ok=True)
    return info


def load(root, version):
    folder = root / "research" / "horizons16"
    if not (folder / "latest.json").is_file():
        return {}, {}
    info = json.loads((folder / "latest.json").read_bytes())
    if info["series"] != version or info["revision"] != REV:
        return {}, {}
    tag = hashlib.sha256(version.encode()).hexdigest()[:16]
    models = {}
    for d in ("Buy", "Sell"):
        m = info["models"][d]
        if "artifact" not in m:
            continue
        from catboost import CatBoostRegressor

        if m["artifact"] != f"{tag}-{int(info['checked'])}-{d}.cbm":
            raise ValueError("invalid model")
        models[d] = CatBoostRegressor(thread_count=1).load_model(
            str(folder / m["artifact"])
        )
    return info, models


def predict(study, side, x):
    if side not in study.models or study.now >= study.ml.get("next", 0):
        return {}
    pred = study.models[side].predict(features(x), thread_count=1)
    if not all(math.isfinite(v) for v in pred):
        return {}
    return dict(
        bps={str(h): float(v) for h, v in zip(HORIZONS, pred)},
        stable=min(1.0, max(0.0, float(pred[4]) / 100)),
        artifact=study.ml["models"][side]["artifact"],
    )


async def run(observer):
    """Bounded daily process, isolated files and no edits to the learning registry."""
    await asyncio.sleep(45)
    while True:
        job = None
        delay = 60
        try:
            st = observer.study
            if st and not observer.error:
                root, version = st.source.root, st.version
                if not st.ml:
                    st.ml, st.models = await asyncio.to_thread(load, root, version)
                if (
                    time.time() >= st.ml.get("next", 0)
                    and st.main.store.heavy
                    and st.main.store.level < 80
                    and not st.fault
                ):
                    job = await asyncio.create_subprocess_exec(
                        sys.executable,
                        __file__,
                        str(root),
                        version,
                        env=dict(
                            os.environ, OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1"
                        ),
                    )
                    if await asyncio.wait_for(job.wait(), timeout=900):
                        raise RuntimeError("v16 training failed")
                    st.ml, st.models = await asyncio.to_thread(load, root, version)
                    st.ml_error = ""
        except Exception:
            delay = 1800
            log.exception("v16 forecast")
            if observer.study:
                observer.study.ml_error = "Прогноз недоступен"
        finally:
            if job and job.returncode is None:
                job.terminate()
                await job.wait()
        await asyncio.sleep(delay)


if __name__ == "__main__":
    if hasattr(os, "nice"):
        os.nice(10)
    if hasattr(os, "sched_getaffinity"):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    train(Path(sys.argv[1]), sys.argv[2], time.time())
