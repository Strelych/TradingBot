"""Forward-only CatBoost diagnostics. No writes to the official ML registry or League."""

import asyncio
import collections
import hashlib
import json
import logging
import math
import os
import sqlite3
import sys
import time
from contextlib import closing
from pathlib import Path

import learning
from research import FIELDS, STRATEGIES, UNSAFE
from storage import DAY, atomic

VERSION = "pilot-ml-1"
PARAMS = dict(
    iterations=100,
    depth=5,
    learning_rate=0.05,
    random_seed=14,
    thread_count=2,
    used_ram_limit="768mb",
    allow_writing_files=False,
    verbose=False,
    allow_const_label=True,
)
log = logging.getLogger(__name__)


def read_samples(db, sig, now, seals):
    """No overlap within a direction; simultaneous pairs are not independent evidence."""
    rows = db.execute(
        """SELECT entry,exit,features,net_r,stop,mae,cost_r,strategy,side,symbol,regime
           FROM trials WHERE signature=? AND valid=1 AND features IS NOT NULL
           AND entry>=? AND exit<? ORDER BY exit DESC,id DESC LIMIT 50000""",
        (sig, now - 60 * DAY, now),
    ).fetchall()
    fences = {}
    kept = []
    rejected = collections.Counter()
    for t, e, text, net, stop, mae, cost, strategy, side, symbol, regime in reversed(
        rows
    ):
        key = (strategy, side)
        if any(t < s + 120 * DAY and e >= s for s in seals):
            rejected["sealed"] += 1
            continue
        if t < fences.get(key, 0):
            rejected["overlap"] += 1
            continue
        try:
            x = json.loads(text)
            y = [float(net), float(net > 0), float(stop), abs(mae), float(cost)]
            vec = learning.vector(x)
            if (
                not t < e
                or not 0 <= t - x["ts"] <= 180
                or not x["fresh"]
                or strategy not in STRATEGIES
                or strategy != x["strategy"]
                or x["symbol"] != symbol
                or x["regime"] != regime
                or regime in UNSAFE
                or stop not in (0, 1)
                or cost < 0
                or side not in ("Buy", "Sell")
                or x["direction"] != (1 if side == "Buy" else -1)
                or any(k not in x for k in FIELDS)
                or not all(map(math.isfinite, vec + y))
            ):
                raise ValueError
        except (ValueError, KeyError, TypeError, OverflowError):
            rejected["invalid"] += 1
            continue
        fences[key] = e
        kept.append((t, e, vec, y, strategy))
    return kept, dict(rejected)


def partition(rows, cut, end):
    # Purge positions spanning either boundary, even across different strategies.
    return (
        [r for r in rows if r[1] < cut],
        [r for r in rows if r[0] >= cut and r[1] < end],
    )


def weights(rows):
    counts = collections.Counter(r[4] for r in rows)
    return [min(4.0, math.sqrt(max(counts.values()) / counts[r[4]])) for r in rows]


def assess(rows, preds):
    groups = {}
    for row, pred in zip(rows, preds):
        y = row[3]
        for a in ("all", row[4]):
            d = groups.setdefault(a, dict(n=0, baseline=0, kept=0, net=0, stress=0))
            d["n"] += 1
            d["baseline"] += y[0]
            if learning.allows(learning.infer(pred)):
                d["kept"] += 1
                d["net"] += y[0]
                d["stress"] += y[0] - 0.5 * y[4]
    return groups


def train_fill(rows, folder, name):
    from catboost import CatBoostRegressor

    fit = [(x, y) for x, y, early in rows if early]
    test = [(x, y) for x, y, early in rows if not early]
    info = dict(
        training=len(fit),
        validation=len(test),
        positives=sum(y for x, y in fit),
        hits=sum(y for x, y in test),
        passed=False,
    )
    if (
        len(fit) < 500
        or len(test) < 100
        or min(info["positives"], info["hits"]) < 5
        or info["positives"] == len(fit)
        or info["hits"] == len(test)
    ):
        return info
    model = CatBoostRegressor(**PARAMS)
    model.fit([x for x, y in fit], [y for x, y in fit])
    mean = info["positives"] / len(fit)
    preds = model.predict([x for x, y in test], thread_count=2)
    predictions = [max(0.0, min(1.0, float(p))) for p in preds]
    info["brier"] = sum((p - y) ** 2 for p, (_, y) in zip(predictions, test)) / len(
        test
    )
    info["constant"] = sum((mean - y) ** 2 for _, y in test) / len(test)
    # Rare fills: require improvement over prevalence AND useful ranking.
    top = sorted(zip(predictions, range(len(test))), key=lambda z: -z[0])[
        : len(test) // 10
    ]
    info["top_rate"] = sum(test[i][1] for _, i in top) / len(top)
    info["passed"] = info["brier"] < info["constant"] and info["top_rate"] > info[
        "hits"
    ] / len(test)
    if info["passed"]:
        model.save_model(str(folder / (name + ".fill")))
    return info


def train(root, sig, now):
    from catboost import CatBoostRegressor

    folder = root / "research" / "fast"
    folder.mkdir(parents=True, exist_ok=True)
    name = f"{sig}-{int(now)}.cbm"
    with closing(
        sqlite3.connect(f"file:{root / 'market_data.db'}?mode=ro", uri=True)
    ) as db:
        db.execute("PRAGMA query_only=ON")
        db.execute("BEGIN")
        seals = [
            json.loads(r[0])["start"]
            for r in db.execute("SELECT state FROM qualification")
        ]
        rows, excluded = read_samples(db, sig, now, seals)
        span = min(60 * DAY, now - rows[0][0]) if rows else DAY
        cut = now - max(DAY, min(7 * DAY, span * 0.20))
        fit, test = partition(rows, cut, now)
        fills, counts = learning.fill_rows(db, sig, now - 60 * DAY, now, cut, seals)
    digest = hashlib.sha256()
    for row in (*rows, *fills):
        digest.update(json.dumps(row, separators=(",", ":"), allow_nan=False).encode())
    report = dict(
        version=VERSION,
        signature=sig,
        checked=now,
        split=cut,
        next=now + DAY,
        training=len(fit),
        validation=len(test),
        purged=len(rows) - len(fit) - len(test),
        excluded=excluded,
        counts=counts,
        seals=seals,
        dataset=digest.hexdigest(),
        params=PARAMS,
        by_strategy=collections.Counter(r[4] for r in fit),
        folds=[],
        passed=False,
        status="Недостаточно данных",
    )
    if len(fit) >= 500 and len(test) >= 100:
        # Fixed parameters. Each historical fold trains only on expired positions.
        for left, right in (
            (cut - 2 * (now - cut), cut - (now - cut)),
            (cut - (now - cut), cut),
            (cut, now),
        ):
            early, late = partition(rows, left, right)
            if len(early) < 500 or len(late) < 100:
                continue
            model = CatBoostRegressor(loss_function="MultiRMSE", **PARAMS)
            model.fit(
                [r[2] for r in early],
                [r[3] for r in early],
                sample_weight=weights(early),
            )
            preds = model.predict([r[2] for r in late], thread_count=2)
            result = assess(late, preds)
            report["folds"].append(
                dict(start=left, end=right, training=len(early), **result["all"])
            )
            if right == now:
                report.update(metrics=result, artifact=name)
                model.save_model(str(folder / name))
        report["fill"] = train_fill(fills, folder, name)
        # A passed model can only veto an entry in the private book.
        folds = report["folds"]
        report["passed"] = len(folds) >= 2 and all(
            f["kept"] >= 20 and f["stress"] > 0 and f["net"] > f["baseline"]
            for f in folds
        )
        report["status"] = (
            "Фильтр v15.3"
            if report["passed"]
            else "Только прогнозы · проверка не пройдена"
        )
    payload = json.dumps(report, allow_nan=False).encode()
    atomic(folder / (name + ".json"), payload)
    atomic(folder / "latest.json", payload)
    for older in sorted(folder.glob(sig + "-*.cbm"), reverse=True)[14:]:
        older.unlink(missing_ok=True)
        older.with_suffix(".cbm.fill").unlink(missing_ok=True)
    return report


def load(root, sig):
    folder = root / "research" / "fast"
    p = folder / "latest.json"
    if not p.exists():
        return {}, None
    info = json.loads(p.read_bytes())
    if info.get("signature") != sig or info.get("version") != VERSION:
        return {}, None
    name = info.get("artifact")
    if not name:
        return info, None
    if name != f"{sig}-{int(info['checked'])}.cbm":
        raise ValueError("unexpected pilot model name")
    from catboost import CatBoostRegressor

    def read_model(file):
        return CatBoostRegressor(thread_count=1).load_model(str(folder / file))

    return info, (
        read_model(name),
        read_model(name + ".fill") if info["fill"]["passed"] else None,
    )


async def run(observer):
    """Read only official samples. Publish predictions to the private observer."""
    while True:
        job = None
        try:
            study = observer.study
            if not study or observer.error:
                await asyncio.sleep(60)
                continue
            sig, root = study.source.signature, study.source.root
            if not study.ml:
                study.ml, study.model = await asyncio.to_thread(load, root, sig)
            if (
                time.time() >= study.ml.get("next", 0)
                and study.main.store.heavy
                and study.main.store.level < 80
                and not study.fault
            ):
                job = await asyncio.create_subprocess_exec(
                    sys.executable,
                    __file__,
                    str(root),
                    sig,
                    env=dict(os.environ, OMP_NUM_THREADS="2", OPENBLAS_NUM_THREADS="1"),
                )
                if await asyncio.wait_for(job.wait(), timeout=900):
                    raise RuntimeError("pilot training failed")
                study.ml, study.model = await asyncio.to_thread(load, root, sig)
                study.ml_error = ""
        except Exception:
            if observer.study:
                observer.study.ml_error = "Ошибка исследовательской модели"
            log.exception("pilot training")
        finally:
            if job and job.returncode is None:
                job.terminate()
                await job.wait()
        await asyncio.sleep(60)


if __name__ == "__main__":
    if hasattr(os, "nice"):
        os.nice(10)
    if hasattr(os, "sched_getaffinity"):
        os.sched_setaffinity(0, sorted(os.sched_getaffinity(0))[:2])
    train(Path(sys.argv[1]), sys.argv[2], time.time())
