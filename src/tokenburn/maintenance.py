"""One-off ledger maintenance helpers. Nothing here writes to the ledger."""

from __future__ import annotations

import sqlite3
from datetime import date, datetime
from pathlib import Path

from .adapters.codex import CodexAdapter, codex_event_id
from .models import DateRange

_ALL_TIME = DateRange(start=date(1970, 1, 1), end=date(9999, 12, 31))


def _connect(db: str | Path | sqlite3.Connection | object) -> tuple[sqlite3.Connection, bool]:
    """A connection to the ledger and whether this module opened it."""
    if isinstance(db, sqlite3.Connection):
        return db, False
    conn = getattr(db, "conn", None)  # a sqlite_utils.Database
    if isinstance(conn, sqlite3.Connection):
        return conn, False
    uri = Path(db).expanduser().resolve().as_uri() + "?mode=ro"
    return sqlite3.connect(uri, uri=True), True


def codex_orphan_ids(
    db: str | Path | sqlite3.Connection | object, adapter: CodexAdapter
) -> list[str]:
    """Ids of Codex ledger rows that a full rescan no longer reproduces.

    Earlier parsers wrote rows that the current one deliberately does not
    yield: a forked or subagent thread's replay of its parent's history, and
    token_count reports Codex re-emitted unchanged. A rescan upserts by id,
    so those rows are never replaced and keep double counting.

    A row is an orphan when all of these hold:

    - its session's rollout was found and every copy of it was read
      successfully (rows of gone or unreadable rollouts are the only record
      of that usage);
    - no yielded event has the row's id. The id is recomputed from the row's
      columns (as db._rekey_codex_rows does), so rows still keyed by the old
      line-number scheme compare correctly; the *stored* id is returned;
    - its usage is still counted by some yielded event: one with the same
      cached, output, reasoning and total tokens, in this session (a
      re-emitted report, or a request whose timestamp Codex rewrote) or
      another one (the parent of a replayed history). Codex also drops
      records when it compresses or rolls back a thread; a row whose request
      no rollout holds any more is kept, since deleting it loses real usage.

    Read-only. A path is opened with ``mode=ro``; deleting the returned ids
    is the caller's decision.
    """
    yielded: set[str] = set()
    counted: set[tuple[int, int, int, int]] = set()
    complete_sessions: set[str] = set()
    incomplete: set[str] = set()
    for source in adapter.discover():
        for session_id, events, complete in adapter.parse_sessions(source, _ALL_TIME):
            for e in events:
                yielded.add(e.id)
                counted.add(
                    (e.cache_read_tokens, e.output_tokens, e.reasoning_tokens, e.total_tokens)
                )
            # The same session under two configured roots must read fully in both.
            (complete_sessions if complete else incomplete).add(session_id)
    complete_sessions -= incomplete

    conn, owned = _connect(db)
    try:
        rows = conn.execute(
            "SELECT id, session_id, timestamp_start, cache_read_tokens, output_tokens, "
            "reasoning_tokens, total_tokens FROM usage_events "
            "WHERE provider = 'codex' AND source_parser = 'codex_native_jsonl'"
        ).fetchall()
    finally:
        if owned:
            conn.close()

    orphans = []
    for row_id, session_id, ts, *counts in rows:
        if session_id not in complete_sessions or not ts:
            continue
        usage = tuple(int(n or 0) for n in counts)
        if usage not in counted:
            continue
        if codex_event_id(session_id, datetime.fromisoformat(ts), *usage) not in yielded:
            orphans.append(row_id)
    return sorted(orphans)
