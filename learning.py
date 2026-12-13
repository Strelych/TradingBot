"""Weekly CPU training in a separate process. Predictions may veto an entry only."""

import asyncio
import json
import logging
import sqlite3
import sys
import time
from pathlib import Path
from contextlib import closing
from research import FIELDS, STRATEGIES
from storage import DAY, atomic

log = logging.getLogger(__name__)


def vector(x):
    return [float(x.get(k, 0)) for k in FIELDS] + [
        float(x["strategy"] == a) for a in STRATEGIES
    ]


def infer(pred):
    r, win, stop, mae = map(float, pred)
    return dict(
        expected=r, win=min(1, max(0, win)), stop=min(1, max(0, stop)), mae=max(0, mae)
    )


def allows(pred):
    return pred["expected"] > 0 and pred["stop"] < 0.5


def load(root, name):
    if name:
        from catboost import CatBoostRegressor

        return CatBoostRegressor(thread_count=2).load_model(str(root / "ml" / name))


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


def train(root, now):
    info = read(root)
    folder = root / "ml"
    folder.mkdir(exist_ok=True)
    split = now - 30 * DAY
    with closing(sqlite3.connect(root / "market_data.db")) as db:
        # Exclude sealed 90-day intervals from training and challenger selection.
        seals = [
            json.loads(r[0])["start"]
            for r in db.execute("SELECT state FROM qualification")
        ]
        records = db.execute(
            """SELECT entry,exit,features,net_r,stop,mae FROM trials
           WHERE valid=1 AND entry>=? AND exit<? AND features IS NOT NULL ORDER BY exit DESC LIMIT 100000""",
            (now - 180 * DAY, now),
        ).fetchall()
        pinned = {r[0] for r in db.execute("SELECT name FROM models_pinned")}
    rows = [
        (t, e, vector(json.loads(x)), [r, float(r > 0), float(stop), abs(mae)])
        for t, e, x, r, stop, mae in reversed(records)
        if not any(t < start + 90 * DAY and e >= start for start in seals)
    ]
    fit = [r for r in rows if r[1] < split]
    test = [r for r in rows if r[0] >= split]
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
            used_ram_limit="3gb",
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
                active=name,
                status="принята как дополнительный фильтр",
            )
        elif incumbent and old["net"] < 0 and old["net"] < baseline["net"]:
            info.update(previous=info["active"], active=None, status="откат к правилам")
        for path in sorted(folder.glob("*.cbm"), reverse=True)[5:]:
            if path.name not in pinned | {info["active"], info["previous"]}:
                path.unlink()
    atomic(folder / "registry.json", json.dumps(info).encode())


async def refresh(lab):
    root = lab.market.root
    info = read(root)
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
                    sys.executable, __file__, str(root)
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
    train(Path(sys.argv[1]), time.time())
