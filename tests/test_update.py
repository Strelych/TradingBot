"""Offline regression checks for the updater. No daemon or real VPS required."""

import hashlib
import io
import subprocess as sp
import tarfile

import pytest

from ops import update


def git(path, *args):
    return sp.run(
        ["git", "-C", str(path), *args], check=True, stdout=sp.PIPE, text=True
    ).stdout.strip()


def test_single_branch_then_merge_and_no_downgrade(tmp_path, monkeypatch):
    repo, app = tmp_path / "source", tmp_path / "app"
    repo.mkdir()
    git(repo, "init", "-q", "-b", "main")
    git(repo, "config", "user.name", "Test")
    git(repo, "config", "user.email", "test@example.com")
    git(repo, "commit", "-qm", "base", "--allow-empty")
    base = git(repo, "rev-parse", "HEAD")
    git(tmp_path, "clone", "-q", "--single-branch", "--branch", "main", str(repo), str(app))
    branch = "fix/paper-panel-diagnostics"
    git(repo, "switch", "-qc", branch)
    git(repo, "commit", "-qm", "fix", "--allow-empty")
    fix = git(repo, "rev-parse", "HEAD")
    monkeypatch.chdir(app)
    assert update.fetch_target(branch, base, fix) == (branch, fix)
    with pytest.raises(RuntimeError, match="downgrade"):
        update.fetch_target("main", fix, None)
    with pytest.raises(RuntimeError, match="absent"):
        update.fetch_target("missing", base, fix)
    git(repo, "switch", "-q", "main")
    git(repo, "merge", "--no-ff", "-qm", "merge", branch)
    merged = git(repo, "rev-parse", "HEAD")
    assert update.fetch_target(branch, fix, fix) == ("main", merged)
    git(repo, "branch", "-d", branch)
    assert update.fetch_target(branch, fix, fix) == ("main", merged)
    assert git(app, "rev-parse", "HEAD") == base
    (app / "local-change").write_text("leave intact")
    with pytest.raises(RuntimeError, match="Local changes"):
        update.clean_checkout()


def test_snapshot_integrity_and_rotation(tmp_path, monkeypatch):
    monkeypatch.chdir(tmp_path)
    (tmp_path / ".env").write_text("BOT_FEED=demo")
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as archive:
        for name in ("market_data.db", "knowledge.db", ".panel-password"):
            data = name.encode()
            entry = tarfile.TarInfo("./demo/" + name)
            entry.size = len(data)
            archive.addfile(entry, io.BytesIO(data))

    def capture(*args, **kwargs):
        if args[0] == "docker":
            kwargs["stdout"].write(buf.getvalue())
            return
        return run(*args, **kwargs)

    run = update.run
    monkeypatch.setattr(update, "run", capture)
    folders = [tmp_path / f"update-20261214T02000{i}Z-0123456789ab" for i in range(4)]
    for folder in folders:
        checksum = update.backup(folder, "test", "old", "demo", "0123456789ab")
        assert checksum == hashlib.sha256(buf.getvalue()).hexdigest()
        assert (folder / "app.env").read_bytes() == (tmp_path / ".env").read_bytes()
        assert not folder.stat().st_mode & 0o077
    untouched = tmp_path / "update-20261212T000000Z-0123456789ab"
    untouched.mkdir()
    update.rotate(tmp_path)
    assert untouched.exists() and not folders[0].exists()
    assert all(p.is_dir() for p in folders[1:])
    (folders[-1] / "data.tar.gz").write_bytes(b"corrupted")
    with pytest.raises(RuntimeError, match="checksum"):
        update.restore(folders[-1], checksum, "test", "old", "demo")
    with pytest.raises(RuntimeError, match="tar"):
        update.backup(tmp_path / "wrong-feed", "test", "old", "bybit", "0123456789ab")
    assert not (tmp_path / "wrong-feed").exists()
