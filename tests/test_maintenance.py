from __future__ import annotations

import sqlite3
from datetime import date
from pathlib import Path

from tokenburn.adapters.base import DiscoveredSource
from tokenburn.adapters.codex import CodexAdapter
from tokenburn.config import ProviderConfig
from tokenburn.db import open_db, upsert_events
from tokenburn.maintenance import codex_orphan_ids
from tokenburn.models import DateRange

from .test_codex_zst import (
    FORK_MS,
    _child_rollout,
    _count,
    _own_turn,
    _replayed_parent_history,
    _usage,
    _uuid7,
    needs_zstd,
)

DAY = ("2026", "04", "15")
FORKED = "rollout-2026-04-15T10-00-00-forked.jsonl"
GONE = "rollout-2026-04-14T09-00-00-gone.jsonl"
BROKEN = "rollout-2026-04-13T09-00-00-broken.jsonl"
PARENT = "rollout-2026-04-15T09-50-00-parent.jsonl"


def _adapter(cfg, sessions: Path) -> CodexAdapter:
    return CodexAdapter(
        cfg, ProviderConfig(enabled=True, source="local_jsonl", paths=[str(sessions)])
    )


def _rows(db_path: Path) -> list[tuple]:
    with sqlite3.connect(db_path) as conn:
        return conn.execute("SELECT * FROM usage_events ORDER BY id").fetchall()


def _ledger_from_old_parser(cfg, tmp_path: Path) -> tuple[Path, Path, dict[str, str]]:
    """A ledger written by a parser that counted the fork's replayed history.

    Returns (sessions dir, db path, {event id: session id}) after writing:
    the forked session (replay + own turn), a session whose rollout has since
    been deleted, and one whose only copy is now an unreadable .zst.
    """
    sessions = tmp_path / "sessions"
    day = sessions.joinpath(*DAY)
    records = _replayed_parent_history() + _own_turn()
    # The parent thread, which still counts the two replayed requests.
    _child_rollout(day / PARENT, {"id": _uuid7(FORK_MS - 600_000)}, _replayed_parent_history())
    # Parsed without forked_from_id, the replay is counted, as it used to be.
    # The live file also held a request Codex later dropped from the rollout.
    dropped = _count("2026-04-15T10:06:00Z", _usage(50, 5, 0), _usage(750, 495, 70))
    _child_rollout(day / FORKED, {"id": _uuid7(FORK_MS)}, [*records, dropped])
    _child_rollout(day / GONE, {"id": _uuid7(FORK_MS - 86_400_000)}, records)
    _child_rollout(day / BROKEN, {"id": _uuid7(FORK_MS - 2 * 86_400_000)}, records)
    old_events = list(_adapter(cfg, sessions).parse(*_source(sessions)))
    assert len(old_events) == 12

    db_path = tmp_path / "ledger.sqlite"
    db = open_db(db_path)
    upsert_events(db, old_events)
    db.conn.commit()
    db.conn.close()

    # Now the forked rollout says what it is, one rollout is gone and one
    # can no longer be read.
    _child_rollout(day / FORKED, {"id": _uuid7(FORK_MS), "forked_from_id": "p-1"}, records)
    (day / GONE).unlink()
    (day / BROKEN).unlink()
    (day / (BROKEN + ".zst")).write_bytes(b"not zstd at all")
    return sessions, db_path, {e.id: e.session_id for e in old_events}


def _source(sessions: Path):
    src = DiscoveredSource(provider="codex", path=sessions, kind="local_rollout_dir", exists=True)
    return src, DateRange(start=date(2026, 1, 1), end=date(2026, 12, 31))


@needs_zstd
def test_orphans_are_only_rows_of_fully_read_sessions(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    sessions, db_path, owners = _ledger_from_old_parser(cfg, tmp_path)
    before = _rows(db_path)

    orphans = codex_orphan_ids(db_path, _adapter(cfg, sessions))

    forked = Path(FORKED).stem
    # The two replayed parent requests in the fork, nothing else: the gone and
    # unreadable sessions keep their rows, the fork's own request stays, and
    # so does the request no rollout holds any more.
    assert len(orphans) == 2
    assert {owners[i] for i in orphans} == {forked}
    with sqlite3.connect(db_path) as conn:
        totals = sorted(
            conn.execute(
                f"SELECT total_tokens FROM usage_events WHERE id IN ({','.join('?' * 2)})",
                orphans,
            ).fetchall()
        )
    assert totals == [(110,), (220,)]
    assert _rows(db_path) == before  # nothing deleted or rewritten


@needs_zstd
def test_orphans_recompute_ids_of_rows_not_yet_rekeyed(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    sessions, db_path, _owners = _ledger_from_old_parser(cfg, tmp_path)
    with sqlite3.connect(db_path) as conn:
        # Rows from before content ids were keyed by path and line number.
        rows = conn.execute(
            "SELECT id, total_tokens FROM usage_events WHERE session_id = ?",
            (Path(FORKED).stem,),
        ).fetchall()
        for n, (row_id, _total) in enumerate(rows):
            conn.execute("UPDATE usage_events SET id = ? WHERE id = ?", (f"legacy-{n}", row_id))
        legacy = {f"legacy-{n}": total for n, (_id, total) in enumerate(rows)}
        # Another provider's row in the same ledger is never considered.
        conn.execute(
            "UPDATE usage_events SET provider = 'claude_code' WHERE session_id = ?",
            (Path(GONE).stem,),
        )

    conn = sqlite3.connect(db_path)
    orphans = codex_orphan_ids(conn, _adapter(cfg, sessions))
    conn.close()
    assert sorted(legacy[i] for i in orphans) == [110, 220]


def test_no_orphans_once_the_ledger_matches_a_rescan(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    sessions = tmp_path / "sessions"
    _child_rollout(
        sessions.joinpath(*DAY) / FORKED,
        {"id": _uuid7(FORK_MS), "forked_from_id": "p-1"},
        _replayed_parent_history() + _own_turn(),
    )
    adapter = _adapter(cfg, sessions)
    db = open_db(tmp_path / "ledger.sqlite")
    upsert_events(db, list(adapter.parse(*_source(sessions))))
    db.conn.commit()
    assert codex_orphan_ids(db, adapter) == []
