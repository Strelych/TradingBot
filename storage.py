"""One writer for disposable market data. Trading checkpoints stay synchronous."""

import asyncio
import hashlib
import json
import logging
import os
import shutil
import sqlite3
import threading
import time
import zlib
from collections import deque
from contextlib import closing
from datetime import datetime, timezone
from pathlib import Path

DAY = 86400
GB = 10**9
RETENTION = {
    "snapshots": 7,
    "orderbook": 1,
    "ticks": 7,
    "features": 180,
    "research": 365,
    "logs": 14,
    "errors": 30,
    "temp": 1,
    "decisions": 90,
    "market": 731,
    "hourly": 1827,
    "indicators": 731,
    "ml": 365,
}
BUDGET = {
    "account": 5,
    "market": 20,
    "orderbook": 8,
    "ml": 8,
    "research": 5,
    "logs": 1,
    "backups": 8,
    "temp": 5,
}
GROUP = {
    "ticks": "orderbook",
    "features": "market",
    "indicators": "market",
    "hourly": "market",
    "models": "research",
    "errors": "logs",
    "decisions": "research",
}
log = logging.getLogger(__name__)


def atomic(path, data):
    path.parent.mkdir(parents=True, exist_ok=True)
    tmp = path.with_name(path.name + ".part")
    with tmp.open("wb") as file:
        file.write(data)
        file.flush()
        os.fsync(file.fileno())
    tmp.replace(path)


def pressure(percent, free):
    if free < 5 * GB:
        return 95
    return next(t for t in (95, 90, 85, 80, 70, 0) if percent >= t)


def setup(db):
    if not db.execute("SELECT count(*) FROM sqlite_master").fetchone()[0]:
        db.execute("PRAGMA auto_vacuum=INCREMENTAL")
    db.execute("PRAGMA journal_mode=WAL")
    db.execute("PRAGMA busy_timeout=3000")
    db.execute("PRAGMA journal_size_limit=8388608")
    db.execute("PRAGMA wal_autocheckpoint=500")


def schema(db):
    db.executescript("""
    CREATE TABLE IF NOT EXISTS archive(first_id INTEGER PRIMARY KEY,last_id INTEGER,n INTEGER,
        net REAL,be INTEGER,sha TEXT,body BLOB);
    CREATE TABLE IF NOT EXISTS maintenance(ts REAL,used INTEGER,level INTEGER,removed INTEGER,freed INTEGER);
    CREATE TABLE IF NOT EXISTS daily_archive(day TEXT PRIMARY KEY,net REAL,n INTEGER);
    CREATE TABLE IF NOT EXISTS equity(ts INTEGER PRIMARY KEY,value REAL,drawdown REAL);
    CREATE TABLE IF NOT EXISTS decisions(ts REAL,symbol TEXT,body TEXT);
    CREATE INDEX IF NOT EXISTS decision_ts ON decisions(ts);
    CREATE TABLE IF NOT EXISTS versions_pinned(version INTEGER PRIMARY KEY);
    """)


def unpack(digest, body):
    raw = zlib.decompress(body)
    if hashlib.sha256(raw).hexdigest() != digest:
        raise ValueError("archive checksum mismatch")
    return json.loads(raw)


def archive(db, cutoff):
    """Archive and delete in a single transaction. Interrupted batches roll back."""
    count = 0
    while True:
        cur = db.execute(
            "SELECT * FROM trades WHERE exit_timestamp<? ORDER BY id LIMIT 500",
            (cutoff,),
        )
        names = [c[0] for c in cur.description]
        rows = [dict(zip(names, row)) for row in cur]
        if not rows:
            return count
        raw = json.dumps(rows, separators=(",", ":"), allow_nan=False).encode()
        digest = hashlib.sha256(raw).hexdigest()
        body = zlib.compress(raw)
        with db:
            db.execute(
                "INSERT INTO archive VALUES (?,?,?,?,?,?,?)",
                (
                    rows[0]["id"],
                    rows[-1]["id"],
                    len(rows),
                    sum(r["pnl"] for r in rows),
                    sum(r["gross_pnl"] > 0 >= r["pnl"] for r in rows),
                    digest,
                    body,
                ),
            )
            stored = db.execute(
                "SELECT sha,body FROM archive WHERE first_id=?", (rows[0]["id"],)
            ).fetchone()
            if unpack(*stored) != rows:
                raise ValueError("archive readback failed")
            for r in rows:
                day = time.strftime("%Y-%m-%d", time.gmtime(r["exit_timestamp"]))
                db.execute(
                    "INSERT INTO daily_archive VALUES(?,?,1) ON CONFLICT(day) DO UPDATE SET net=net+excluded.net,n=n+1",
                    (day, r["pnl"]),
                )
            deleted = db.executemany(
                "DELETE FROM trades WHERE id=?", [(r["id"],) for r in rows]
            )
            if deleted.rowcount != len(rows):
                raise RuntimeError("concurrent change")
        count += len(rows)
        time.sleep(0.005)


def history(db, limit, before):
    cur = db.execute(
        "SELECT * FROM trades WHERE id<? ORDER BY id DESC LIMIT ?", (before, limit)
    )
    keys = [d[0] for d in cur.description]
    rows = [dict(zip(keys, row)) for row in cur]
    for digest, body in db.execute(
        "SELECT sha,body FROM archive WHERE first_id<? ORDER BY last_id DESC", (before,)
    ):
        if len(rows) >= limit:
            break
        rows.extend(r for r in reversed(unpack(digest, body)) if r["id"] < before)
    return rows[:limit]


def purge(db, table, column, cutoff):
    count = 0
    while True:
        with db:
            n = db.execute(
                f"DELETE FROM {table} WHERE rowid IN (SELECT rowid FROM {table} WHERE {column}<? LIMIT 2000)",
                (cutoff,),
            ).rowcount
        count += n
        if n < 2000:
            return count
        time.sleep(0.005)


def snapshot(src, dst):
    with (
        closing(sqlite3.connect(f"{src.as_uri()}?mode=ro", uri=True)) as db,
        closing(sqlite3.connect(dst)) as out,
    ):
        db.backup(out, pages=256)
        if out.execute("PRAGMA quick_check").fetchone() != ("ok",):
            raise ValueError("invalid backup")
        out.execute("PRAGMA journal_mode=DELETE")


def sha(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def verify(folder):
    manifest = json.loads((folder / "manifest.json").read_text())
    if not {"market_data.db", "knowledge.db"} <= manifest.keys():
        raise ValueError("incomplete")
    for name, digest in manifest.items():
        if (
            name not in ("market_data.db", "knowledge.db", "config_override.json")
            or sha(folder / name) != digest
        ):
            raise ValueError("invalid backup")


def backup(root):
    folder = root / "backups" / datetime.now(timezone.utc).strftime("%Y%m%d-%H%M%S-%f")
    temp = root / "temp" / folder.name
    temp.mkdir(parents=True)
    for name in ("market_data.db", "knowledge.db"):
        snapshot(root / name, temp / name)
    if (root / "config_override.json").exists():
        shutil.copyfile(root / "config_override.json", temp / "config_override.json")
    atomic(
        temp / "manifest.json",
        json.dumps({p.name: sha(p) for p in temp.iterdir()}).encode(),
    )
    verify(temp)
    folder.parent.mkdir(exist_ok=True)
    temp.rename(folder)
    return folder.name


def list_backups(root):
    return sorted(
        [
            p.name
            for p in (root / "backups").glob("????????-??????-??????")
            if (p / "manifest.json").is_file()
        ],
        reverse=True,
    )


def rotate(root):
    days = set()
    weeks = set()
    for name in list_backups(root):
        dt = datetime.strptime(name[:8], "%Y%m%d")
        week = dt.isocalendar()[:2]
        if dt not in days and len(days) < 7:
            days.add(dt)
        elif week not in weeks and len(weeks) < 4:
            weeks.add(week)
        else:
            shutil.rmtree(root / "backups" / name)


def restore_pending(root):
    # Runs before either database is opened. Replaying a partial restore is safe.
    request = root / "restore.json"
    if not request.exists():
        return
    name = json.loads(request.read_text())["name"]
    if name not in list_backups(root):
        raise ValueError("unknown backup")
    src = root / "backups" / name
    verify(src)
    for db in ("market_data.db", "knowledge.db"):
        snapshot(src / db, root / (db + ".restore"))
        for suffix in ("-wal", "-shm"):
            (root / (db + suffix)).unlink(missing_ok=True)
        (root / (db + ".restore")).replace(root / db)
    cfg = src / "config_override.json"
    if cfg.exists():
        atomic(root / cfg.name, cfg.read_bytes())
    else:
        (root / cfg.name).unlink(missing_ok=True)
    request.unlink()


class Store:
    def __init__(self, root):
        self.root = root
        self.lock = threading.Lock()
        self.pending = deque(maxlen=32)
        self.dropped = 0
        self.level = 0
        self.heavy = True
        self.last = {}
        self.sizes = {}
        self.last_cleanup = 0
        self.last_error = ""
        self.measure()

    def measure(self):
        disk = shutil.disk_usage(self.root)
        percent = 100 * disk.used / disk.total
        self.level = pressure(percent, disk.free)
        if self.level >= 85:
            self.heavy = False
        elif self.level < 80:
            self.heavy = True
        self.last.update(
            percent=round(percent, 2), free=disk.free, used=disk.used, total=disk.total
        )
        return self.level

    def status(self):
        return dict(
            **self.last,
            level=self.level,
            heavy=self.heavy,
            sizes=self.sizes,
            budget_gb=BUDGET,
            dropped=self.dropped,
            last_cleanup=self.last_cleanup,
            next_check=self.last.get("checked", 0) + 300,
            error=self.last_error,
        )

    def offer(self, rows, equity, decisions):
        if self.level >= 90:
            return
        if len(self.pending) == self.pending.maxlen:
            self.dropped += 1
        self.pending.append((rows, equity, decisions))

    def flush(self):
        with closing(sqlite3.connect(self.root / "market_data.db")) as db:
            while self.pending:
                rows, equity, decisions = self.pending.popleft()
                with db:
                    db.executemany(
                        "INSERT INTO market_snapshots(timestamp,symbol,price,imbalance,signal,trend) VALUES(?,?,?,?,?,?)",
                        rows,
                    )
                    db.execute("INSERT OR REPLACE INTO equity VALUES(?,?,?)", equity)
                    db.executemany("INSERT INTO decisions VALUES(?,?,?)", decisions)

    def files(self, now):
        sizes = {k: 0 for k in BUDGET}
        victims = []
        for path in self.root.rglob("*"):
            if path.is_symlink() or not path.is_file():
                continue
            category = path.relative_to(self.root).parts[0]
            group = GROUP.get(category, category)
            try:
                info = path.stat()
            except FileNotFoundError:
                continue
            sizes[group if group in BUDGET else "account"] += info.st_size
            days = RETENTION.get(category)
            if not days or path.suffix not in (
                ".parquet",
                ".gz",
                ".log",
                ".tmp",
                ".part",
            ):
                continue
            if self.level >= 80 and category in ("orderbook", "ticks"):
                days = 0.25
            if info.st_mtime < now - days * DAY:
                if (
                    category == "market"
                    and not path.with_suffix(".aggregated").exists()
                ):
                    continue
                victims.append((path, info.st_size))
        self.sizes = sizes
        if sum(sizes.values()) >= 60 * GB:
            self.heavy = False
        return victims

    def check(self, preview=False, force=False):
        with self.lock:
            now = time.time()
            self.measure()
            victims = self.files(now)
            with closing(
                sqlite3.connect(self.root / "market_data.db", timeout=3)
            ) as db:
                tables = [
                    ("market_snapshots", "timestamp", 7),
                    ("decisions", "ts", 90),
                    ("maintenance", "ts", 90),
                    ("equity", "ts", 90),
                ]

                if db.execute(
                    "SELECT 1 FROM sqlite_master WHERE name='trials'"
                ).fetchone():
                    tables.append(("trials", "exit", 365))
                    if not preview and now - self.last_cleanup >= 3600:
                        with db:
                            db.execute(
                                "UPDATE trials SET features=NULL WHERE exit<? AND features IS NOT NULL",
                                (now - 180 * DAY,),
                            )

                def count(table, col, days):
                    return db.execute(
                        f"SELECT count(*) FROM {table} WHERE {col}<?",
                        (now - days * DAY,),
                    ).fetchone()[0]

                if preview:
                    return dict(
                        files=len(victims),
                        bytes=sum(n for _, n in victims),
                        rows=sum(count(*t) for t in tables),
                        archive=count("trades", "exit_timestamp", 90),
                    )
                removed = freed = archived = 0
                if force or self.level >= 70 or now - self.last_cleanup >= 3600:
                    for p, n in victims:
                        p.unlink(missing_ok=True)
                        freed += n
                    for t, col, days in tables:
                        removed += purge(db, t, col, now - days * DAY)
                    if self.level < 90:
                        archived = archive(db, now - 90 * DAY)
                    protected = {
                        r[0] for r in db.execute("SELECT version FROM versions_pinned")
                    }
                    with closing(sqlite3.connect(self.root / "knowledge.db")) as kn:
                        removed += purge(kn, "adaptive_log", "ts", now - 90 * DAY)
                        stale = kn.execute(
                            "SELECT version FROM config_versions ORDER BY version DESC LIMIT -1 OFFSET 100"
                        ).fetchall()
                        with kn:
                            kn.executemany(
                                "DELETE FROM config_versions WHERE version=?",
                                [(v,) for (v,) in stale if v not in protected],
                            )
                    db.execute("PRAGMA wal_checkpoint(PASSIVE)")
                    db.execute("PRAGMA incremental_vacuum(256)")
                    self.last_cleanup = now
                    rotate(self.root)
                self.measure()
                with db:
                    db.execute(
                        "INSERT INTO maintenance VALUES(?,?,?,?,?)",
                        (now, self.last["used"], self.level, removed, freed),
                    )
                self.last.update(
                    checked=now, removed=removed, freed=freed, archived=archived
                )
                if self.heavy and not any(
                    n.startswith(time.strftime("%Y%m%d", time.gmtime()))
                    for n in list_backups(self.root)
                ):
                    self.create_backup()
                self.last_error = ""
                return self.status()

    def create_backup(self):
        if self.measure() >= 85:
            raise ValueError("low space")
        size = sum(p.stat().st_size for p in self.root.glob("*.db*"))
        if (
            self.last["free"] < size + 5 * GB
            or self.sizes.get("backups", 0) + size > 8 * GB
        ):
            raise ValueError("backup budget")
        return backup(self.root)

    async def run(self):
        while True:
            try:
                if self.pending:
                    await asyncio.to_thread(self.flush)
                if time.time() - self.last.get("checked", 0) >= 300:
                    await asyncio.to_thread(self.check)
            except Exception as exc:
                self.last_error = str(exc)
                log.exception("storage")
                await asyncio.sleep(30)
            await asyncio.sleep(2)
