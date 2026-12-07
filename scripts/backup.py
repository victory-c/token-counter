#!/usr/bin/env python3
"""Back up the private TokenCounter data (~/.tokenburn) to a folder you choose.

Stdlib only. Takes a consistent SQLite snapshot (safe while a scan is writing),
checks it, and packs it with your config, prices, subscriptions and manual
imports into tokenburn-<timestamp>.tar.gz. Keeps the newest --keep archives and
never deletes anything else. The archive is NOT encrypted: it holds project
names and billing records, so keep the destination private.

Usage:
    python3 scripts/backup.py "/path/to/synced folder/tokenburn"
    python3 scripts/backup.py DEST --keep 8

The destination must already exist, so an unmounted drive is an error instead
of a backup written to the wrong place. See docs/dashboard.md for scheduling
and restoring.
"""
from __future__ import annotations

import argparse
import os
import re
import shutil
import sqlite3
import sys
import tarfile
import tempfile
import time
from contextlib import closing
from datetime import datetime
from pathlib import Path

EXTRAS = ("config.yaml", "pricing.yaml", "imports")
LOCK_WAIT_S = 120
BUSY_TIMEOUT_S = 10
ARCHIVE = re.compile(r"tokenburn-\d{8}-\d{6}\.tar\.gz")


class BackupError(Exception):
    pass


def default_db(home: Path) -> Path:
    """The database the scanner writes to: TOKENBURN_DB, else db_path in config.yaml."""
    if os.environ.get("TOKENBURN_DB"):
        return Path(os.environ["TOKENBURN_DB"])
    config = home / "config.yaml"
    if config.is_file():
        m = re.search(r"^db_path:[ \t]*(.+?)[ \t]*(?:#.*)?$", config.read_text(), re.M)
        if m:
            return Path(m.group(1).strip("'\""))
    return home / "tokenburn.sqlite"


def snapshot(db: Path, out: Path) -> int:
    """Copy a live database to ``out``, verify the copy, return its event count."""
    if not db.is_file():
        raise BackupError(f"database not found: {db}")
    with (
        closing(sqlite3.connect(f"{db.resolve().as_uri()}?mode=ro", uri=True, timeout=BUSY_TIMEOUT_S)) as src,
        closing(sqlite3.connect(out)) as dst,
    ):
        deadline = time.monotonic() + LOCK_WAIT_S

        def progress(_status, remaining, total):  # backup() itself retries a lock forever
            if (remaining or not total) and time.monotonic() > deadline:
                raise BackupError("database stayed locked; is a scan stuck?")

        src.backup(dst, progress=progress)
        check = dst.execute("PRAGMA integrity_check").fetchone()[0]
        if check != "ok":
            raise BackupError(f"integrity check failed: {check}")
        events = dst.execute("SELECT count(*) FROM usage_events").fetchone()[0]
    if not events:
        raise BackupError("the database has no usage events; not replacing older backups")
    return events


def backup(home: Path, db: Path, dest: Path, keep: int, now: datetime | None = None) -> tuple[Path, int]:
    if keep < 1:
        raise BackupError("--keep must be at least 1")
    if not dest.is_dir():
        raise BackupError(f"destination folder does not exist: {dest}")
    name = f"tokenburn-{(now or datetime.now()):%Y%m%d-%H%M%S}.tar.gz"
    final = dest / name
    partial = dest / f".{name}.partial"
    with tempfile.TemporaryDirectory() as tmp:
        root = Path(tmp) / "tokenburn"
        root.mkdir()
        events = snapshot(db, root / "tokenburn.sqlite")
        for extra in EXTRAS:
            src = home / extra
            if src.is_dir():
                shutil.copytree(src, root / extra, ignore_dangling_symlinks=True)
            elif src.is_file():
                shutil.copy2(src, root / extra)
        subs = Path(os.environ.get("TOKENBURN_SUBSCRIPTIONS") or home / "subscriptions.yaml").expanduser()
        if subs.is_file():
            shutil.copy2(subs, root / f"subscriptions{subs.suffix}")
        local = Path(tmp) / name
        with tarfile.open(local, "w:gz") as tar:
            tar.add(root, arcname="tokenburn")
        # Copy under a temporary name, so a synced folder never shows half a file.
        try:
            shutil.copyfile(local, partial)
            partial.replace(final)
        finally:
            partial.unlink(missing_ok=True)
    # Prune only this script's own archives, and only once the new one is in place.
    others = (p for p in dest.iterdir() if ARCHIVE.fullmatch(p.name) and p.name != name)
    for old in sorted(others, reverse=True)[keep - 1 :]:
        old.unlink()
    return final, events


def main(argv: list[str] | None = None) -> int:
    ap = argparse.ArgumentParser(description="Back up ~/.tokenburn to a folder.")
    ap.add_argument("dest", type=Path, help="existing folder to write archives to")
    ap.add_argument("--home", type=Path, default=Path("~/.tokenburn"))
    ap.add_argument("--db", type=Path, help="database (default: TOKENBURN_DB, else db_path in config.yaml)")
    ap.add_argument("--keep", type=int, default=4, help="archives to keep (default 4)")
    args = ap.parse_args(argv)
    os.umask(0o077)  # readable by you only
    home = args.home.expanduser()
    db = args.db or default_db(home)
    stamp = f"{datetime.now():%Y-%m-%d %H:%M:%S}"
    try:
        path, events = backup(home, db.expanduser(), args.dest.expanduser(), args.keep)
    except (BackupError, OSError, sqlite3.Error, tarfile.TarError) as exc:
        print(f"{stamp} backup failed: {exc}", file=sys.stderr)
        return 1
    print(f"{stamp} wrote {path} ({path.stat().st_size / 1e6:.1f} MB, {events} events)")
    return 0


if __name__ == "__main__":
    sys.exit(main())
