from __future__ import annotations

import importlib.util
import sqlite3
import tarfile
from datetime import datetime
from pathlib import Path

import pytest

SCRIPT = Path(__file__).parent.parent / "scripts" / "backup.py"
spec = importlib.util.spec_from_file_location("tokenburn_backup", SCRIPT)
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


@pytest.fixture
def home(tmp_path, monkeypatch):
    monkeypatch.delenv("TOKENBURN_DB", raising=False)
    monkeypatch.delenv("TOKENBURN_SUBSCRIPTIONS", raising=False)
    h = tmp_path / "home dir"
    (h / "imports" / "grok").mkdir(parents=True)
    (h / "imports" / "grok" / "a.json").write_text("{}")
    (h / "subscriptions.yaml").write_text("plans: []\n")
    (h / "unrelated.bak").write_text("x")
    _db(h / "tokenburn.sqlite", 3)
    return h


def _db(path: Path, rows: int) -> None:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE usage_events (id TEXT)")
    con.executemany("INSERT INTO usage_events VALUES (?)", [(str(i),) for i in range(rows)])
    con.commit()
    con.close()


def _run(home, dest, keep=4, day=1):
    return mod.backup(home, home / "tokenburn.sqlite", dest, keep, datetime(2026, 1, day))


def test_archive_restores(tmp_path, home):
    dest = tmp_path / "dest"
    dest.mkdir()
    path, events = _run(home, dest)
    assert events == 3
    assert [p.name for p in dest.iterdir()] == ["tokenburn-20260101-000000.tar.gz"]
    with tarfile.open(path) as tar:
        tar.extractall(tmp_path / "out", filter="data")
    root = tmp_path / "out" / "tokenburn"
    assert sorted(p.name for p in root.iterdir()) == ["imports", "subscriptions.yaml", "tokenburn.sqlite"]
    assert (root / "imports" / "grok" / "a.json").exists()
    con = sqlite3.connect(root / "tokenburn.sqlite")
    assert con.execute("SELECT count(*) FROM usage_events").fetchone()[0] == 3
    con.close()


def test_prunes_only_own_archives(tmp_path, home):
    dest = tmp_path / "dest"
    dest.mkdir()
    (dest / "tokenburn-notes.tar.gz").write_text("mine")
    for day in (1, 2, 3):
        _run(home, dest, keep=2, day=day)
    assert sorted(p.name for p in dest.iterdir()) == [
        "tokenburn-20260102-000000.tar.gz",
        "tokenburn-20260103-000000.tar.gz",
        "tokenburn-notes.tar.gz",
    ]


def test_failures_keep_old_backups(tmp_path, home, capsys):
    dest = tmp_path / "dest"
    assert mod.main([str(dest), "--home", str(home), "--db", str(home / "tokenburn.sqlite")]) == 1
    assert "does not exist" in capsys.readouterr().err
    assert not dest.exists()

    dest.mkdir()
    _run(home, dest, keep=1)
    empty = tmp_path / "empty.sqlite"
    _db(empty, 0)
    for db in (empty, tmp_path / "missing.sqlite"):
        assert mod.main([str(dest), "--home", str(home), "--db", str(db), "--keep", "1"]) == 1
    assert not (tmp_path / "missing.sqlite").exists()
    assert [p.name for p in dest.iterdir()] == ["tokenburn-20260101-000000.tar.gz"]


def test_new_archive_survives_later_dated_ones(tmp_path, home):
    for name in ("tokenburn-20990101-000000.tar.gz", "tokenburn-20990102-000000.tar.gz"):
        (tmp_path / "dest").mkdir(exist_ok=True)
        (tmp_path / "dest" / name).write_text("x")
    path, _ = _run(home, tmp_path / "dest", keep=2)
    assert path.exists()
    assert len(list((tmp_path / "dest").iterdir())) == 2


def test_follows_configured_db_and_subscriptions(tmp_path, home, monkeypatch, capsys):
    moved, subs, dest = tmp_path / "moved.sqlite", tmp_path / "mine.json", tmp_path / "dest"
    dest.mkdir()
    _db(moved, 7)
    subs.write_text("{}")
    (home / "config.yaml").write_text(f"version: 1\ndb_path: {moved}  # elsewhere\n")
    (home / "imports" / "gone.json").symlink_to(tmp_path / "missing")
    monkeypatch.setenv("TOKENBURN_SUBSCRIPTIONS", str(subs))
    assert mod.main([str(dest), "--home", str(home)]) == 0
    assert "7 events" in capsys.readouterr().out
    with tarfile.open(next(dest.iterdir())) as tar:
        assert "tokenburn/subscriptions.json" in tar.getnames()


def test_stuck_lock_fails_instead_of_hanging(tmp_path, home, monkeypatch):
    monkeypatch.setattr(mod, "LOCK_WAIT_S", 0)
    monkeypatch.setattr(mod, "BUSY_TIMEOUT_S", 0.1)
    dest = tmp_path / "dest"
    dest.mkdir()
    con = sqlite3.connect(home / "tokenburn.sqlite", isolation_level=None)
    con.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises((mod.BackupError, sqlite3.OperationalError)):
            _run(home, dest)
    finally:
        con.close()
    assert not list(dest.iterdir())
