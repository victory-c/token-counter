from __future__ import annotations

import json
import logging
import shutil
import subprocess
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


def test_first_codex_upsert_rekeys_legacy_rows(tmp_path, tmp_app_config):
    from dataclasses import replace

    from tokenburn.db import _rekey_codex_rows_once, open_db, upsert_events

    cfg, _ = tmp_app_config
    events = _parse(cfg, _write_forked_rollout(tmp_path / "sessions"))
    db_path = tmp_path / "ledger.sqlite"
    db = open_db(db_path)
    _rekey_codex_rows_once(db)  # nothing to re-key on a fresh ledger
    db.execute("DELETE FROM applied_migrations")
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

    # The first Codex write re-keys, so the rescan lands on the same rows.
    upsert_events(db, events)
    assert ids(db) == sorted(e.id for e in events)
    db.execute("UPDATE usage_events SET id = 'line-later' WHERE id = ?", (events[0].id,))
    upsert_events(db, events)  # runs once: later rows are not re-keyed again
    assert len(ids(db)) == len(events) + 1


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


def _ordinal_rollout(path: Path, meta: dict, records: list[tuple[str, dict, dict]]) -> None:
    """A rollout whose records carry Codex's `ordinal` field."""
    lines = [{"timestamp": "2026-04-15T10:00:00Z", "type": "session_meta", "payload": meta}]
    for ts, last, total in records:
        info = {"last_token_usage": last, "total_token_usage": total}
        lines.append(
            {"timestamp": ts, "type": "event_msg", "payload": {"type": "token_count", "info": info}}
        )
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "".join(json.dumps({**rec, "ordinal": i}) + "\n" for i, rec in enumerate(lines))
    )


@pytest.mark.parametrize("forked", [True, False])
def test_forked_subagent_does_not_count_replayed_parent_history(tmp_path, tmp_app_config, forked):
    cfg, _ = tmp_app_config
    meta = {"id": "child-1", "subagent_history_start_ordinal": 3}
    if forked:
        meta["forked_from_id"] = "parent-1"
    parent_a, parent_b = _usage(100, 40, 10), _usage(200, 150, 20)
    own = _usage(400, 300, 40)
    _ordinal_rollout(
        tmp_path / "sessions" / "2026" / "04" / "15" / NAME,
        meta,
        [
            # Ordinals 1-2: the parent's requests, replayed when the child forked.
            ("2026-04-15T10:00:00.001Z", parent_a, parent_a),
            ("2026-04-15T10:00:00.002Z", parent_b, _usage(300, 190, 30)),
            # Ordinal 3 on: the child's own request.
            ("2026-04-15T10:05:00Z", own, _usage(700, 490, 70)),
        ],
    )
    totals = [e.total_tokens for e in _parse(cfg, tmp_path / "sessions")]
    # Without forked_from_id the ordinal marks no replay: everything is the child's.
    assert totals == ([440] if forked else [110, 220, 440])


@needs_zstd
def test_compressed_fork_with_rewritten_timestamps_keeps_its_ids(tmp_path, tmp_app_config):
    # Codex can rewrite every timestamp in a forked rollout to the session
    # start when it compresses it. The replayed records are skipped and the
    # child's own records keep theirs, so the copies still agree.
    cfg, _ = tmp_app_config
    meta = {"id": "child-1", "forked_from_id": "parent-1", "subagent_history_start_ordinal": 2}
    a, b = _usage(100, 40, 10), _usage(200, 150, 20)
    day = tmp_path / "sessions" / "2026" / "04" / "15"
    _ordinal_rollout(
        day / NAME,
        meta,
        [
            ("2026-04-15T10:00:00.004Z", a, a),
            ("2026-04-15T10:05:00Z", b, _usage(300, 190, 30)),
        ],
    )
    baseline = _parse(cfg, tmp_path / "sessions")
    assert [e.total_tokens for e in baseline] == [220]

    plain = day / NAME
    rewritten = plain.read_text().replace("2026-04-15T10:00:00.004Z", "2026-04-15T10:00:00Z")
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
