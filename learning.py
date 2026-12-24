"""Weekly CPU training in a separate process. Predictions may veto an entry only."""

import asyncio
import json
import logging
import sqlite3
import sys
import hashlib
import time
from pathlib import Path
from contextlib import closing
from collections import deque
from research import FIELDS, STRATEGIES
from storage import DAY, atomic

log = logging.getLogger(__name__)


def vector(x):
    return [float(x.get(k, 0)) for k in FIELDS] + [
        float(x["strategy"] == a) for a in STRATEGIES
    ]


def infer(pred):
    r, win, stop, mae, *extra = map(float, pred)
    return dict(
        cost=max(0, extra[0]) if extra else None,
        expected=r,
        win=min(1, max(0, win)),
        stop=min(1, max(0, stop)),
        mae=max(0, mae),
    )


def allows(pred):
    return pred["expected"] > 0 and pred["stop"] < 0.5


def load(root, name):
    if name:
        from catboost import CatBoostRegressor

        return CatBoostRegressor(thread_count=2).load_model(str(root / "ml" / name))


def predict(bundle, x):
    model, fill = bundle
    features = vector(x)
    result = infer(model.predict(features, thread_count=1))
    result["fill"] = (
        1
        if not x.get("limit_order")
        else (
            min(1, max(0, float(fill.predict(features, thread_count=1))))
            if fill
            else None
        )
    )
    return result


def bundle(root, name):
    if not name:
        return None
    other = name + ".fill"
    return load(root, name), load(root, other) if (
        root / "ml" / other
    ).is_file() else None


def read(root):
    path = root / "ml" / "registry.json"
    return (
        json.loads(path.read_text())
        if path.exists()
        else dict(active=None, previous=None, checked=0, status="сбор данных")
    )


def compare(model, rows):
    preds = (
        model.predict([r[2] for r in rows], thread_count=2)
        if model
        else [None] * len(rows)
    )
    daily = {}
    kept = 0
    peak = dd = net = 0
    for (_, end, x, y), pred in zip(rows, preds):
        if pred is not None and not allows(infer(pred)):
            continue
        kept += 1
        net += y[0]
        day = int(end // DAY)
        daily[day] = daily.get(day, 0) + y[0]
        peak = max(peak, net)
        dd = max(dd, peak - net)
    return dict(net=net, dd=dd, kept=kept, days=len(daily))


def progress(db, signature, now):
    split = now - 30 * DAY
    seals = [
        json.loads(r[0]).get("start", -200 * DAY)
        for r in db.execute("SELECT state FROM qualification")
    ]
    early = late = fence = 0
    for t, e in db.execute(
        """SELECT entry,exit FROM (SELECT entry,exit FROM trials WHERE valid=1 AND signature=? AND entry>=?
          AND exit<? AND features IS NOT NULL ORDER BY exit DESC LIMIT 100000) ORDER BY exit""",
        (signature, now - 180 * DAY, now),
    ):
        if (
            t < fence
            or e < t
            or any(t < start + 120 * DAY and e >= start for start in seals)
            or t < split <= e
        ):
            continue
        if e < split:
            early += 1
        else:
            late += 1
        fence = e
    return dict(training=early, validation=late, ts=now)


def split_rows(records, seals, split):
    fence = 0
    fit, test = [], []
    for t, e, x, r, stop, mae, cost in records:
        if (
            t < fence
            or e < t
            or any(t < start + 120 * DAY and e >= start for start in seals)
        ):
            continue
        if t < split <= e:
            continue
        target = fit if e < split else test
        target.append(
            (
                t,
                e,
                vector(json.loads(x)),
                [r, float(r > 0), float(stop), abs(mae), cost],
            )
        )
        fence = e
    return fit, test


def fill_rows(db, signature, start, now, split, seals, cap=30000):
    """Scan all labels in exit order. Bound memory *after* filtering, per partition.

    Sorting scalar rows avoids a multi-GB temporary sort of feature JSON.
    Keep the tail of each partition, so high recent traffic cannot evict training.
    """
    windows = (deque(maxlen=cap), deque(maxlen=cap))
    fence = 0
    counts = dict(raw=0, usable=0, last=None)
    if not db.in_transaction:
        db.execute("BEGIN")
        own = True
    else:
        own = False
    try:
        for key, t, e, label in db.execute(
            """SELECT rowid,entry,exit,filled FROM fills WHERE signature=?
            AND entry>=? AND exit<? ORDER BY exit,rowid""", (signature, start, now)
        ):
            counts["raw"] += 1
            if (e < t or t < fence or label not in (0, 1)
                    or any(t < s + 120 * DAY and e >= s for s in seals)
                    or t < split <= e):
                continue
            windows[int(e >= split)].append((key, label))
            counts["usable"] += 1
            counts["last"] = fence = e
        rows = []
        for part, window in enumerate(windows):
            for key, label in window:
                record = db.execute("SELECT features FROM fills WHERE rowid=?", (key,)).fetchone()
                rows.append((vector(json.loads(record[0])), label, part == 0))
        counts.update(training=len(windows[0]), validation=len(windows[1]),
                      positives=sum(r[1] for r in rows))
        return rows, counts
    finally:
        if own:
            db.rollback()


def train(root, now, signature=""):

    info = read(root)
    if signature and info.get("signature") != signature:
        info = dict(
            signature=signature, active=None, previous=None, checked=0, challenger=None
        )
    folder = root / "ml"
    folder.mkdir(exist_ok=True)
    split = now - 30 * DAY
    with closing(sqlite3.connect(root / "market_data.db")) as db:
        # Exclude sealed 90-day intervals from training and challenger selection.
        seals = [
            json.loads(r[0]).get("start", -200 * DAY)
            for r in db.execute("SELECT state FROM qualification")
        ]
        records = db.execute(
            """SELECT entry,exit,features,net_r,stop,mae,cost_r FROM trials
           WHERE valid=1 AND (?='' OR signature=?) AND entry>=? AND exit<? AND features IS NOT NULL ORDER BY exit DESC LIMIT 100000""",
            (signature, signature, now - 180 * DAY, now),
        ).fetchall()
        pinned = {r[0] for r in db.execute("SELECT name FROM models_pinned")}
        fills, fill_stats = [], {}
        if signature:
            fills, fill_stats = fill_rows(db, signature, now - 180 * DAY, now, split, seals)
    fit, test = split_rows(reversed(records), seals, split)
    info.update(
        split=split,
        window_start=now - 180 * DAY,
        seals=seals,
        dataset=hashlib.sha256(json.dumps([fit, test, fills]).encode()).hexdigest(),
        parameters=dict(iterations=120, depth=5, learning_rate=0.05, random_seed=14),
        fill_examples=len(fills),
        fill_stats=fill_stats,
    )
    info.update(
        checked=now,
        training=len(fit),
        validation=len(test),
        status="недостаточно данных",
    )
    if len(fit) >= 500 and len(test) >= 100:
        from catboost import CatBoostRegressor

        model = CatBoostRegressor(
            loss_function="MultiRMSE",
            allow_const_label=True,
            iterations=120,
            depth=5,
            learning_rate=0.05,
            thread_count=2,
            used_ram_limit="1gb",
            random_seed=14,
            allow_writing_files=False,
            verbose=False,
        )
        model.fit([r[2] for r in fit], [r[3] for r in fit])
        baseline = compare(None, test)
        candidate = compare(model, test)
        incumbent = load(root, info["active"])
        old = compare(incumbent, test) if incumbent else baseline
        info.update(
            candidate=candidate,
            baseline=baseline,
            incumbent=old,
            status="оставлены правила или текущая модель",
        )
        name = f"{int(now)}.cbm"
        info["artifact"] = name
        train_fill = [(x, y) for x, y, early in fills if early]
        test_fill = [(x, y) for x, y, early in fills if not early]
        if (
            len(train_fill) >= 500
            and len(test_fill) >= 100
            and len({y for x, y in train_fill}) > 1
        ):
            fill = CatBoostRegressor(
                iterations=120,
                depth=5,
                learning_rate=0.05,
                thread_count=2,
                used_ram_limit="1gb",
                random_seed=14,
                allow_writing_files=False,
                verbose=False,
            )
            fill.fit([x for x, y in train_fill], [y for x, y in train_fill])
            mean = sum(y for x, y in train_fill) / len(train_fill)
            preds = fill.predict([x for x, y in test_fill], thread_count=2)
            score = sum((y - v) ** 2 for (x, y), v in zip(test_fill, preds)) / len(
                test_fill
            )
            info["fill_mse"] = score
            if score < sum((y - mean) ** 2 for x, y in test_fill) / len(test_fill):
                fill.save_model(str(folder / (name + ".fill")))
        tmp = folder / (name + ".part")
        model.save_model(str(tmp))
        tmp.replace(folder / name)
        if (
            candidate["kept"] >= 100
            and candidate["days"] >= 15
            and candidate["net"] > max(0, baseline["net"], old["net"])
            and candidate["dd"] <= min(baseline["dd"], old["dd"])
        ):
            info.update(
                previous=info["active"],
                active=None if signature else name,
                challenger=name,
                status="кандидат для сравнения"
                if signature
                else "принята как дополнительный фильтр",
            )
        elif incumbent and old["net"] < 0 and old["net"] < baseline["net"]:
            info.update(previous=info["active"], active=None, status="откат к правилам")
        for path in sorted(folder.glob("*.cbm"), reverse=True)[5:]:
            if path.name not in pinned | {
                info["active"],
                info["previous"],
                info.get("challenger"),
            }:
                path.unlink()
                (folder / (path.name + ".fill")).unlink(missing_ok=True)
    atomic(folder / f"report-{int(now)}.json", json.dumps(info).encode())
    atomic(folder / "registry.json", json.dumps(info).encode())


async def refresh(lab):
    root = lab.market.root
    info = read(root)
    if hasattr(lab, "league") and info.get("signature") != lab.signature:
        info = dict(active=None, previous=None, status="сбор данных", checked=0)
    model = await asyncio.to_thread(load, root, info["active"])
    lab.model, lab.model_info = model, info


async def run(lab):
    root = lab.market.root
    while True:
        job = None
        try:
            await refresh(lab)
            if (
                lab.market.store.heavy
                and time.time() - lab.model_info["checked"] >= 7 * DAY
            ):
                job = await asyncio.create_subprocess_exec(
                    sys.executable, __file__, str(root), lab.signature
                )
                if await asyncio.wait_for(job.wait(), timeout=1800):
                    raise RuntimeError("Training failed")
                await refresh(lab)
        except Exception as exc:
            lab.model_info["error"] = str(exc)
            log.exception("training")
        finally:
            if job and job.returncode is None:
                job.terminate()
                await job.wait()
        await asyncio.sleep(3600)


if __name__ == "__main__":
    train(Path(sys.argv[1]), time.time(), sys.argv[2] if len(sys.argv) > 2 else "")
