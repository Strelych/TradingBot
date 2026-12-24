#!/usr/bin/env python3
"""Transactional updates of a single TradingBot Compose installation on Debian."""

import argparse
import fcntl
import hashlib
import json
import os
import re
import shutil
import signal
import subprocess as sp
import sys
import tempfile
import time
from pathlib import Path
from urllib.request import ProxyHandler, build_opener

REPO = "https://github.com/Strelych/TradingBot.git"
COMPOSE = ("docker", "compose")
KEEP = 3
RESERVE = 5_000_000_000


def run(*args, **kwargs):
    try:
        return sp.run(args, check=True, **kwargs)
    except sp.CalledProcessError as error:
        # Inline container checks are implementation details, not diagnostics.
        raise RuntimeError(f"{' '.join(args[:2])} exited with {error.returncode}") from error


def output(*args):
    return run(*args, stdout=sp.PIPE, text=True).stdout.strip()


def require(condition, message):
    if not condition:
        raise RuntimeError(message)


def ancestor(a, b):
    result = sp.run(["git", "merge-base", "--is-ancestor", a, b], check=False)
    require(result.returncode in (0, 1), "Cannot verify Git ancestry")
    return result.returncode == 0


def fetch_target(branch, old, minimum):
    """Fetch explicit refs, including from an installer's single-branch clone."""
    run("git", "check-ref-format", "--branch", branch, stdout=sp.DEVNULL)
    names = {"refs/heads/main", f"refs/heads/{branch}"}
    refs = output("git", "ls-remote", "--heads", "origin", *sorted(names))
    heads = {
        ref.removeprefix("refs/heads/"): sha
        for sha, ref in (line.split() for line in refs.splitlines())
    }
    require("main" in heads, "Missing main on origin")
    run(
        "git",
        "fetch",
        "--no-tags",
        "--no-recurse-submodules",
        "origin",
        *(f"refs/heads/{name}" for name in sorted(heads)),
    )
    if branch not in heads or ancestor(heads[branch], heads["main"]):
        branch = "main"
    target = heads[branch]
    require(ancestor(old, target), "Refusing a downgrade or divergent history")
    if minimum:
        require(ancestor(minimum, target), "Requested fixes are absent from this release")
    return branch, target


def inspect(container):
    return json.loads(output("docker", "inspect", container))[0]


def data_volume(info):
    volumes = [v for v in info["Mounts"] if v["Destination"] == "/app/data"]
    require(
        len(volumes) == 1 and volumes[0]["Type"] == "volume",
        "Expected named bot-data volume",
    )
    return volumes[0]["Name"]


def active():
    cid = output(*COMPOSE, "ps", "-q", "bot")
    require(cid and "\n" not in cid, "Expected a single running bot")
    return cid


def verify(cid, image, volume, feed, port):
    info = inspect(cid)
    require(info["Image"] == image and data_volume(info) == volume, "Wrong image or volume")
    require(info["State"]["Health"]["Status"] == "healthy", "Container not healthy")
    local = build_opener(ProxyHandler({}))
    with local.open(f"http://127.0.0.1:{port}/healthz", timeout=5) as response:
        health = json.load(response)
    require(
        health.get("ok") is True and health.get("paper") is True and health.get("feed") == feed,
        "Unexpected panel response",
    )


# Authenticate entirely inside the container. Never print or pass the password via argv.
CHECK_MARKET = """
import base64, json, os, time, urllib.request
from pathlib import Path
feed = os.environ['BOT_FEED']
secret = (Path('/app/data') / feed / '.panel-password').read_text().strip()
auth = base64.b64encode(('admin:' + secret).encode()).decode()
req = urllib.request.Request('http://127.0.0.1:8765/api/status',
                             headers={'Authorization': 'Basic ' + auth})
end = time.monotonic() + 150
while True:
    with urllib.request.urlopen(req, timeout=5) as response:
        status = json.load(response)
    h = status['health']
    if not status['paper'] or status['feed'] != feed or h['loop_errors']:
        raise SystemExit('Paper account or analysis loop check failed')
    if feed == 'demo' or (h['ws_connected'] and h['fresh'] and h['frames']):
        print(status['version'], feed, 'fresh books:', h['fresh'], 'frames:', h['frames'])
        break
    if time.monotonic() >= end:
        raise SystemExit('No fresh Bybit data within 150 seconds')
    time.sleep(3)
"""


def digest(path):
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def reader(volume, image, readonly=True):
    mount = f"type=volume,source={volume},target=/app/data"
    if readonly:
        mount += ",readonly"
    return (
        "docker",
        "run",
        "--rm",
        "-i",
        "--network",
        "none",
        "--read-only",
        "--mount",
        mount,
        image,
    )


def backup(folder, volume, image, feed, old):
    with tempfile.TemporaryDirectory(dir=folder.parent) as tmp:
        checksum = write_snapshot(Path(tmp), volume, image, feed, old)
        Path(tmp).rename(folder)
    print("Verified backup:", folder)
    return checksum


def write_snapshot(folder, volume, image, feed, old):
    part = folder / "data.partial"
    with part.open("xb") as f:
        run(
            *reader(volume, image),
            "tar",
            "-C",
            "/app/data",
            # Keep the existing rollback format, but minimize the time for
            # which the simulator has to remain stopped on a large volume.
            "-I",
            "gzip -1",
            "-cf",
            "-",
            ".",
            stdout=f,
            stdin=sp.DEVNULL,
        )
        os.fsync(f.fileno())
    # Read the entire compressed stream once and check the essential files.
    members = set(output("tar", "-tzf", part).splitlines())
    require(
        all(f"./{feed}/{name}" in members for name in
            ("market_data.db", "knowledge.db", ".panel-password")),
        "Incomplete tar snapshot",
    )
    if Path(".env").exists():
        shutil.copyfile(".env", folder / "app.env")
    (folder / "revision").write_text(f"{old}\n{image}\n")
    checksum = digest(part)
    (folder / "SHA256SUMS").write_text(f"{checksum}  data.tar.gz\n")
    part.rename(folder / "data.tar.gz")
    return checksum


# Extract before moving anything. The original Docker volume name never changes.
RESTORE = """
import shutil, sys, tarfile, tempfile
from pathlib import Path
root = Path('/app/data')
work = Path(tempfile.mkdtemp(dir=root, prefix='.recovery-'))
fresh = work / 'snapshot'
previous = work / 'failed'
fresh.mkdir()
previous.mkdir()
with tarfile.open(fileobj=sys.stdin.buffer, mode='r|gz') as archive:
    archive.extractall(fresh, filter='data')
if not (fresh / sys.argv[1] / 'market_data.db').is_file():
    raise SystemExit('Incomplete recovery tree')
moves = []
try:
    for source, target in [(root, previous), (fresh, root)]:
        for path in list(source.iterdir()):
            if path != work:
                dest = target / path.name
                path.rename(dest)
                moves.append((dest, path))
except BaseException:
    for dest, path in reversed(moves):
        dest.rename(path)
    raise
shutil.rmtree(work)
"""


def restore(folder, checksum, volume, image, feed):
    path = folder / "data.tar.gz"
    require(digest(path) == checksum, "Backup checksum mismatch")
    with path.open("rb") as f:
        run(*reader(volume, image, False), "python", "-c", RESTORE, feed, stdin=f)


def rotate(root):
    # Only delete complete snapshots created by this updater.
    entries = sorted(
        p
        for p in root.glob("update-*-*")
        if re.fullmatch(r"update-\d{8}T\d{6}Z-[a-f0-9]{12}", p.name)
        and not p.is_symlink()
        and (p / "data.tar.gz").is_file()
        and (p / "SHA256SUMS").is_file()
        and (p / "revision").is_file()
    )
    for directory in entries[:-KEEP]:
        shutil.rmtree(directory)


def finish_backups(root):
    try:
        rotate(root)
    except OSError as error:
        print("Check backup retention:", error, file=sys.stderr)


def start(recreate=True):
    run(
        *COMPOSE,
        "up",
        "-d",
        "--no-build",
        "--pull",
        "never",
        *(["--force-recreate"] if recreate else []),
        "--wait",
        "--wait-timeout",
        "120",
        "bot",
    )
    return active()


def clean_checkout():
    require(
        not output("git", "status", "--porcelain", "--untracked-files=normal"),
        "Local changes detected. Save them before updating.",
    )


def update(root, branch, minimum):
    clean_checkout()
    old = output("git", "rev-parse", "HEAD")
    previous = output("git", "branch", "--show-current")
    branch, target = fetch_target(branch, old, minimum)
    print(f"Installed {old[:12]}, target {branch} {target[:12]}")
    container = active()
    info = inspect(container)
    image = info["Image"]
    tag = info["Config"]["Image"]
    volume = data_volume(info)
    settings = json.loads(output(*COMPOSE, "config", "--format", "json"))
    project = settings["name"]
    service = settings["services"]["bot"]
    feed = service["environment"]["BOT_FEED"]
    port = service["ports"][0]["published"]
    require(
        feed in ("demo", "bybit")
        and tag.removesuffix(":latest") == f"{project}-bot"
        and settings["volumes"]["bot-data"]["name"] == volume
        and info["Config"]["Labels"]["com.docker.compose.project.working_dir"] == str(Path.cwd()),
        "Not the expected TradingBot Compose installation",
    )
    require(
        info["HostConfig"]["PortBindings"]["8765/tcp"]
        == [{"HostIp": "127.0.0.1", "HostPort": str(port)}],
        "Unexpected panel binding",
    )
    verify(container, image, volume, feed, port)
    if old == target:
        print("Already up to date. No restart needed.")
        return

    # A change in the deployment contract requires a reviewed migration.
    require(
        not output(
            "git",
            "diff",
            "--name-only",
            old,
            target,
            "--",
            "compose*.y*ml",
            "docker-compose*.y*ml",
            ".env",
            ".env.*",
        ),
        "Compose or environment file changed. Manual migration required.",
    )
    print("Building the target while the current bot stays online...")
    candidate = f"{project}-bot:candidate"
    with tempfile.TemporaryDirectory() as work:
        run("git", "clone", "--quiet", "--shared", "--no-checkout", ".", work)
        run("git", "-C", work, "switch", "--quiet", "--detach", target)
        run(
            "docker",
            "build",
            "--build-arg",
            f"BOT_REVISION={target}",
            "--build-arg",
            f"BOT_BRANCH={branch}",
            "-t",
            candidate,
            work,
        )
    new_image = output("docker", "image", "inspect", "-f", "{{.Id}}", candidate)
    size = int(output("docker", "exec", container, "du", "-sb", "/app/data").split()[0])
    available = int(
        output("docker", "exec", container, "df", "-B1", "--output=avail", "/app/data").split()[-1]
    )
    require(
        min(shutil.disk_usage(root).free, available) > 2 * size + RESERVE,
        "Insufficient space for snapshot, recovery and 5 GB reserve",
    )
    clean_checkout()
    require(
        output("git", "rev-parse", "HEAD") == old and active() == container,
        "Deployment changed during build",
    )
    run("docker", "tag", image, f"{project}-bot:rollback")
    folder = root / (time.strftime("update-%Y%m%dT%H%M%SZ-", time.gmtime()) + old[:12])
    switched = launched = False
    try:
        run("docker", "stop", "-t", "45", container)
        require(
            not output("docker", "ps", "-q", "--filter", f"volume={volume}"),
            "Another container is using the data volume",
        )
        checksum = backup(folder, volume, image, feed, old)
        # Keep all local branches intact, including main on the very first update.
        run("git", "switch", "-q", "--no-overwrite-ignore", "--detach", target)
        switched = True
        run("docker", "tag", new_image, tag)
        launched = True
        cid = start()
        verify(cid, new_image, volume, feed, port)
        run("docker", "exec", cid, "python", "-c", CHECK_MARKET, timeout=165)
        verify(cid, new_image, volume, feed, port)
    except BaseException as error:
        print("Update failed. Rolling back:", error, file=sys.stderr)
        try:
            if launched:
                run(*COMPOSE, "stop", "-t", "45", "bot")
                require(
                    not output("docker", "ps", "-q", "--filter", f"volume={volume}"),
                    "Cannot restore a mounted, active volume",
                )
            if switched or output("git", "rev-parse", "HEAD") != old:
                if previous:
                    run("git", "switch", "-q", "--no-overwrite-ignore", previous)
                else:
                    run("git", "switch", "-q", "--no-overwrite-ignore", "--detach", old)
            require(
                output("git", "rev-parse", "HEAD") == old,
                "Unexpected previous revision",
            )
            run("docker", "tag", image, tag)
            if launched:
                restore(folder, checksum, volume, image, feed)
            restored = start(recreate=launched)
            verify(restored, image, volume, feed, port)
        except BaseException as failure:
            raise RuntimeError(
                f"ROLLBACK FAILED. Check {folder} and {image}. {failure}"
            ) from failure
        finish_backups(root)
        raise RuntimeError(f"ROLLBACK OK. Running previous revision {old[:12]}") from error
    print(f"UPDATE OK. Running {target[:12]}. Backup: {folder}")
    finish_backups(root)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--branch", default="main")
    parser.add_argument("--minimum", help="Require a commit in the target history")
    args = parser.parse_args()
    os.umask(0o077)
    os.environ.update(GIT_TERMINAL_PROMPT="0", DOCKER_BUILDKIT="1")
    app = Path.cwd()
    require(
        Path(output("git", "rev-parse", "--show-toplevel")) == app,
        "Run from the root of the TradingBot checkout",
    )
    origin = output("git", "config", "--get", "remote.origin.url")
    require(origin.removesuffix(".git") == REPO.removesuffix(".git"), "Unexpected origin")
    root = app.with_name(app.name + "-backups")
    root.mkdir(mode=0o700, exist_ok=True)
    require(
        not root.is_symlink()
        and root.stat().st_uid == os.geteuid()
        and not root.stat().st_mode & 0o077,
        "Use a private backup directory (0700)",
    )
    with (root / "update.lock").open("a") as lock:
        try:
            fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
        except BlockingIOError:
            raise RuntimeError("Update already running") from None
        update(root, args.branch, args.minimum)


if __name__ == "__main__":
    for sig in (signal.SIGTERM, signal.SIGHUP):
        signal.signal(sig, signal.default_int_handler)
    try:
        main()
    except (OSError, RuntimeError, sp.SubprocessError, KeyboardInterrupt) as exc:
        sys.exit(f"ERROR: {exc}")
