from __future__ import annotations

import json
import logging
import shutil
import subprocess
import uuid
from datetime import date
from pathlib import Path
from types import SimpleNamespace

import pytest

from tokenburn.adapters import codex
from tokenburn.adapters.base import DiscoveredSource
from tokenburn.adapters.codex import CodexAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import DateRange

from .test_codex_parser import _write_forked_rollout

APRIL = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
NAME = "rollout-2026-04-15T10-00-00-forked.jsonl"

needs_zstd = pytest.mark.skipif(
    codex.zstandard is None and shutil.which("zstd") is None, reason="no zstd decoder"
)


def _compress(data: bytes, dest: Path) -> None:
    dest.parent.mkdir(parents=True, exist_ok=True)
    if codex.zstandard is not None:
        dest.write_bytes(codex.zstandard.ZstdCompressor().compress(data))
    else:
        subprocess.run(["zstd", "-q", "-f", "-o", str(dest)], input=data, check=True)


def _parse(cfg, sessions: Path) -> list:
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[str(sessions)])
    adapter = CodexAdapter(cfg, pcfg)
    src = DiscoveredSource(provider="codex", path=sessions, kind="local_rollout_dir", exists=True)
    return sorted(adapter.parse(src, APRIL), key=lambda e: e.timestamp_start)


def _key(events) -> list:
    return [(e.id, e.session_id, e.model, e.total_tokens) for e in events]


@needs_zstd
@pytest.mark.parametrize("archived", [False, True], ids=["sessions", "archived_sessions"])
def test_compressed_or_archived_rollout_keeps_its_plain_ids(tmp_path, tmp_app_config, archived):
    cfg, _ = tmp_app_config
    sessions = _write_forked_rollout(tmp_path / "sessions")
    plain = sessions / "2026" / "04" / "15" / NAME
    # The live rollout carries a non-usage record that Codex drops when it
    # rewrites the file, shifting every later line number.
    live = plain.read_text().splitlines(keepends=True)
    noise = '{"type":"event_msg","payload":{"type":"agent_message"}}\n'
    plain.write_text(live[0] + noise + "".join(live[1:]))
    baseline = _parse(cfg, sessions)
    assert len(baseline) == 2
    assert baseline[0].session_id == plain.stem

    # Codex compresses the finished rollout in place, or archives it.
    if archived:
        dest = tmp_path / "archived_sessions" / (NAME + ".zst")
    else:
        dest = plain.with_name(NAME + ".zst")
    _compress("".join(live).encode(), dest)
    plain.unlink()

    moved = _parse(cfg, sessions)
    assert _key(moved) == _key(baseline)
    assert all(e.source_path == str(dest) for e in moved)


@needs_zstd
def test_rollout_present_plain_and_compressed_is_read_once(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    sessions = _write_forked_rollout(tmp_path / "sessions")
    plain = sessions / "2026" / "04" / "15" / NAME
    baseline = _parse(cfg, sessions)
    _compress(plain.read_bytes(), plain.with_name(NAME + ".zst"))
    _compress(plain.read_bytes(), tmp_path / "archived_sessions" / (NAME + ".zst"))

    events = _parse(cfg, sessions)
    assert _key(events) == _key(baseline)
    assert all(e.source_path == str(plain) for e in events)


def test_event_id_can_be_recomputed_from_ledger_columns(tmp_path, tmp_app_config):
    # Lets existing rows be re-keyed in place, without the source files.
    cfg, _ = tmp_app_config
    for e in _parse(cfg, _write_forked_rollout(tmp_path / "sessions")):
        assert e.id == codex.codex_event_id(
            e.session_id,
            e.timestamp_start,
            e.cache_read_tokens,
            e.output_tokens,
            e.reasoning_tokens,
            e.total_tokens,
        )


def test_compressed_rollouts_are_skipped_without_a_decoder(
    tmp_path, tmp_app_config, monkeypatch, caplog
):
    cfg, _ = tmp_app_config
    sessions = _write_forked_rollout(tmp_path / "sessions")
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    (archived / "rollout-2026-04-16T08-00-00-other.jsonl.zst").write_bytes(b"\x28\xb5\x2f\xfd")
    monkeypatch.setattr(codex, "zstandard", None)
    monkeypatch.setattr(codex.shutil, "which", lambda _name: None)

    with caplog.at_level(logging.WARNING, logger=codex.__name__):
        events = _parse(cfg, sessions)
    assert len(events) == 2  # the plain rollout still parses
    assert "skipped 1 compressed rollout" in caplog.text


def test_codex_upsert_rekeys_legacy_rows(tmp_path, tmp_app_config):
    from dataclasses import replace

    from tokenburn.db import open_db, upsert_events

    cfg, _ = tmp_app_config
    events = _parse(cfg, _write_forked_rollout(tmp_path / "sessions"))
    db_path = tmp_path / "ledger.sqlite"
    db = open_db(db_path)
    legacy = [replace(e, id=f"line-{i}") for i, e in enumerate(events)]
    # The same request ingested twice under two line ids collapses to one row.
    legacy.append(replace(legacy[0], id="line-dup"))
    db["usage_events"].insert_all(
        [{**e.to_row(), "raw_available": 0} for e in legacy], pk="id", replace=True
    )
    db.conn.commit()
    db.conn.close()

    def ids(db):
        return sorted(r[0] for r in db.execute("SELECT id FROM usage_events").fetchall())

    # Opening the ledger (e.g. for a read-only report) leaves it untouched.
    db = open_db(db_path)
    assert ids(db) == sorted(e.id for e in legacy)

    # A Codex write re-keys, so the rescan lands on the same rows.
    upsert_events(db, events)
    assert ids(db) == sorted(e.id for e in events)

    # An older install can add line-number rows later. The next write drops them
    # and keeps the row under the content id.
    late = {**replace(events[0], id="line-later", input_tokens=999).to_row(), "raw_available": 0}
    db["usage_events"].insert(late, pk="id")
    upsert_events(db, events[1:])
    assert ids(db) == sorted(e.id for e in events)
    kept = db["usage_events"].get(events[0].id)
    assert kept["input_tokens"] == events[0].input_tokens


def _token_count(ts: str, last: dict, total: dict) -> str:
    info = {"last_token_usage": last, "total_token_usage": total}
    rec = {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": info}}
    return json.dumps(rec) + "\n"


def _usage(inp: int, cached: int, out: int) -> dict:
    return {
        "input_tokens": inp,
        "cached_input_tokens": cached,
        "output_tokens": out,
        "reasoning_output_tokens": 0,
        "total_tokens": inp + out,
    }


def test_repeated_token_count_with_unchanged_cumulative_is_not_a_new_request(
    tmp_path, tmp_app_config
):
    cfg, _ = tmp_app_config
    day = tmp_path / "sessions" / "2026" / "04" / "15"
    day.mkdir(parents=True)
    first, second = _usage(100, 40, 10), _usage(200, 150, 20)
    after_first = _usage(100, 40, 10)
    after_second = _usage(300, 190, 30)
    (day / NAME).write_text(
        _token_count("2026-04-15T10:01:00Z", first, after_first)
        # Codex re-emits the same report later: same last AND same cumulative.
        + _token_count("2026-04-15T10:01:05Z", first, after_first)
        + _token_count("2026-04-15T10:02:00Z", second, after_second)
        + _token_count("2026-04-15T10:02:09Z", second, after_second)
    )
    events = _parse(cfg, tmp_path / "sessions")
    assert [e.total_tokens for e in events] == [110, 220]


@needs_zstd
def test_request_found_in_only_one_copy_is_still_counted(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    day = tmp_path / "sessions" / "2026" / "04" / "15"
    day.mkdir(parents=True)
    a, b = _usage(100, 40, 10), _usage(200, 150, 20)
    line_a = _token_count("2026-04-15T10:01:00Z", a, a)
    line_b = _token_count("2026-04-15T10:02:00Z", b, _usage(300, 190, 30))
    # The plain copy stopped early; the compressed copy has the full session.
    (day / NAME).write_text(line_a)
    _compress((line_a + line_b).encode(), day / (NAME + ".zst"))
    events = _parse(cfg, tmp_path / "sessions")
    assert [e.total_tokens for e in events] == [110, 220]
    assert events[0].source_path == str(day / NAME)


def test_unreadable_compressed_rollout_is_skipped_not_fatal(
    tmp_path, tmp_app_config, monkeypatch, caplog
):
    class FakeZstdError(Exception):
        pass

    class FakeDecompressor:
        def stream_reader(self, _raw):
            raise FakeZstdError("corrupt frame")

    fake = SimpleNamespace(ZstdError=FakeZstdError, ZstdDecompressor=FakeDecompressor)
    monkeypatch.setattr(codex, "zstandard", fake)
    cfg, _ = tmp_app_config
    sessions = _write_forked_rollout(tmp_path / "sessions")
    archived = tmp_path / "archived_sessions"
    archived.mkdir()
    (archived / "rollout-2026-04-16T08-00-00-other.jsonl.zst").write_bytes(b"garbage")

    with caplog.at_level(logging.WARNING, logger=codex.__name__):
        events = _parse(cfg, sessions)
    assert len(events) == 2  # the plain rollout still parses
    assert "could not read rollout-2026-04-16T08-00-00-other.jsonl.zst" in caplog.text


FORK_MS = 1_776_247_200_000  # 2026-04-15T10:00:00Z
FORK_TS = "2026-04-15T10:00:00.000Z"


def _uuid7(ms: int, tail: int = 1) -> str:
    """A UUIDv7 minted at Unix time ``ms`` (Codex's thread and turn ids)."""
    value = (ms << 80) | (0x7 << 76) | (0b10 << 62) | tail
    return str(uuid.UUID(int=value))


def _turn(turn_ms: int, ts: str = FORK_TS) -> list[dict]:
    turn_id = _uuid7(turn_ms, tail=turn_ms)
    return [
        {
            "timestamp": ts,
            "type": "event_msg",
            "payload": {"type": "task_started", "turn_id": turn_id},
        },
        {
            "timestamp": ts,
            "type": "turn_context",
            "payload": {"turn_id": turn_id, "model": "gpt-5.4"},
        },
    ]


def _count(ts: str, last: dict, total: dict) -> dict:
    info = {"last_token_usage": last, "total_token_usage": total}
    return {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": info}}


def _child_rollout(path: Path, meta: dict, records: list[dict]) -> None:
    """A rollout whose records carry Codex's `ordinal` field."""
    lines = [{"timestamp": FORK_TS, "type": "session_meta", "payload": meta}, *records]
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps({**rec, "ordinal": i}) + "\n" for i, rec in enumerate(lines))
    )


PARENT_A, PARENT_B = _usage(100, 40, 10), _usage(200, 150, 20)
PARENT_TOTAL = _usage(300, 190, 30)
OWN = _usage(400, 300, 40)


def _replayed_parent_history() -> list[dict]:
    """Two parent requests replayed into a child, stamped with the fork time."""
    return [
        *_turn(FORK_MS - 600_000),  # the parent's turn, started 10 min before the fork
        _count(FORK_TS, PARENT_A, PARENT_A),
        _count(FORK_TS, PARENT_B, PARENT_TOTAL),
    ]


def _own_turn() -> list[dict]:
    return [
        *_turn(FORK_MS + 5_000, ts="2026-04-15T10:00:05Z"),
        # Codex repeats the inherited last report when the child's turn opens.
        _count("2026-04-15T10:00:06Z", PARENT_B, PARENT_TOTAL),
        _count("2026-04-15T10:05:00Z", OWN, _usage(700, 490, 70)),
    ]


@pytest.mark.parametrize(
    "meta",
    [
        # Older forks (Apr 2026) carry no subagent_history_start_ordinal.
        {"forked_from_id": "parent-1"},
        {"forked_from_id": "parent-1", "subagent_history_start_ordinal": 7},
        # The ordinal can also point past the child's own work once Codex
        # renumbers a compressed rollout; it is not trusted.
        {"forked_from_id": "parent-1", "subagent_history_start_ordinal": 99},
        {"forked_from_id": "parent-1", "subagent_history_start_ordinal": 2},
    ],
    ids=["no_history_start", "history_start", "history_start_too_late", "history_start_too_early"],
)
def test_fork_counts_only_its_own_turns(tmp_path, tmp_app_config, meta):
    cfg, _ = tmp_app_config
    meta = {"id": _uuid7(FORK_MS), **meta}
    _child_rollout(
        tmp_path / "sessions" / "2026" / "04" / "15" / NAME,
        meta,
        _replayed_parent_history() + _own_turn(),
    )
    events = _parse(cfg, tmp_path / "sessions")
    assert [e.total_tokens for e in events] == [440]
    assert events[0].timestamp_start.isoformat() == "2026-04-15T10:05:00+00:00"


def test_fork_with_no_turn_of_its_own_counts_nothing(tmp_path, tmp_app_config):
    # A fork that was opened and abandoned: the file is the parent's replay only.
    cfg, _ = tmp_app_config
    _child_rollout(
        tmp_path / "sessions" / "2026" / "04" / "15" / NAME,
        {"id": _uuid7(FORK_MS), "forked_from_id": "parent-1"},
        _replayed_parent_history(),
    )
    assert _parse(cfg, tmp_path / "sessions") == []


def test_subagent_skips_compacted_parent_context(tmp_path, tmp_app_config):
    # A guardian-style subagent: not a fork, but it opens with a compacted copy
    # of the parent's context and the parent's last token_count.
    cfg, _ = tmp_app_config
    meta = {
        "id": _uuid7(FORK_MS),
        "parent_thread_id": "parent-1",
        "source": {"subagent": {"other": "guardian"}},
        "subagent_history_start_ordinal": 5,
    }
    records = [
        {"timestamp": FORK_TS, "type": "compacted", "payload": {}},
        {"timestamp": FORK_TS, "type": "turn_context", "payload": {"turn_id": _uuid7(FORK_MS - 1)}},
        _count(FORK_TS, PARENT_B, PARENT_TOTAL),
        *_own_turn(),
    ]
    _child_rollout(tmp_path / "sessions" / "2026" / "04" / "15" / NAME, meta, records)
    assert [e.total_tokens for e in _parse(cfg, tmp_path / "sessions")] == [440]


def test_subagent_work_before_history_start_is_counted(tmp_path, tmp_app_config):
    # Spawned (not forked) subagents start with their own turn; whatever
    # subagent_history_start_ordinal says, nothing before it is inherited.
    cfg, _ = tmp_app_config
    meta = {
        "id": _uuid7(FORK_MS),
        "source": {"subagent": {"thread_spawn": {"parent_thread_id": "parent-1"}}},
        "subagent_history_start_ordinal": 50,
    }
    records = [
        *_turn(FORK_MS + 3, ts="2026-04-15T10:00:01Z"),
        _count("2026-04-15T10:00:02Z", PARENT_A, PARENT_A),
        _count("2026-04-15T10:00:03Z", PARENT_B, PARENT_TOTAL),
    ]
    _child_rollout(tmp_path / "sessions" / "2026" / "04" / "15" / NAME, meta, records)
    assert [e.total_tokens for e in _parse(cfg, tmp_path / "sessions")] == [110, 220]


def test_top_level_thread_never_skips_usage(tmp_path, tmp_app_config):
    # Only child threads inherit history; a normal session's turn ids are
    # not compared with anything.
    cfg, _ = tmp_app_config
    _child_rollout(
        tmp_path / "sessions" / "2026" / "04" / "15" / NAME,
        {"id": _uuid7(FORK_MS)},
        _replayed_parent_history(),
    )
    assert [e.total_tokens for e in _parse(cfg, tmp_path / "sessions")] == [110, 220]


@needs_zstd
def test_compressed_fork_with_rewritten_timestamps_keeps_its_ids(tmp_path, tmp_app_config):
    # Codex can rewrite every timestamp in a forked rollout to the session
    # start when it compresses it. The replayed records are skipped and the
    # child's own records keep theirs, so the copies still agree.
    cfg, _ = tmp_app_config
    meta = {"id": _uuid7(FORK_MS), "forked_from_id": "parent-1"}
    day = tmp_path / "sessions" / "2026" / "04" / "15"
    replay = _replayed_parent_history()
    replay[2]["timestamp"] = "2026-04-15T09:52:00Z"  # the live file kept the parent's time
    _child_rollout(day / NAME, meta, replay + _own_turn())
    baseline = _parse(cfg, tmp_path / "sessions")
    assert [e.total_tokens for e in baseline] == [440]

    plain = day / NAME
    rewritten = plain.read_text().replace("2026-04-15T09:52:00Z", FORK_TS)
    plain.unlink()
    _compress(rewritten.encode(), tmp_path / "archived_sessions" / (NAME + ".zst"))
    assert _key(_parse(cfg, tmp_path / "sessions")) == _key(baseline)


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs the zstd CLI")
@pytest.mark.parametrize("damage", ["truncated", "not_zstd"])
def test_zstd_cli_failure_is_reported(tmp_path, tmp_app_config, monkeypatch, caplog, damage):
    monkeypatch.setattr(codex, "zstandard", None)  # force the CLI fallback
    cfg, _ = tmp_app_config
    day = tmp_path / "sessions" / "2026" / "04" / "15"
    day.mkdir(parents=True)
    usage = _usage(100, 40, 10)
    data = "".join(
        _token_count(f"2026-04-15T10:{m:02d}:00Z", usage, _usage(100 * m, 40 * m, 10 * m))
        for m in range(1, 60)
    ).encode()
    dest = day / (NAME + ".zst")
    _compress(data, dest)
    blob = dest.read_bytes()
    dest.write_bytes(blob[: len(blob) // 2] if damage == "truncated" else data[:200])

    with caplog.at_level(logging.WARNING, logger=codex.__name__):
        _parse(cfg, tmp_path / "sessions")
    assert f"could not read {NAME}.zst" in caplog.text


@pytest.mark.skipif(shutil.which("zstd") is None, reason="needs the zstd CLI")
def test_zstd_cli_reader_stopping_early_is_not_an_error(tmp_path, monkeypatch):
    monkeypatch.setattr(codex, "zstandard", None)
    dest = tmp_path / "big.jsonl.zst"
    _compress(b"{}\n" * 500_000, dest)
    with codex._open_rollout(dest) as fh:
        assert fh.readline() == "{}\n"  # stop here, like the prescan does
