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


def test_open_db_rekeys_legacy_codex_rows(tmp_path, tmp_app_config):
    from dataclasses import replace

    from tokenburn.db import open_db, upsert_events

    cfg, _ = tmp_app_config
    events = _parse(cfg, _write_forked_rollout(tmp_path / "sessions"))
    db_path = tmp_path / "ledger.sqlite"
    db = open_db(db_path)
    legacy = [replace(e, id=f"line-{i}") for i, e in enumerate(events)]
    upsert_events(db, legacy)
    # The same request ingested twice under two line ids collapses to one row.
    upsert_events(db, [replace(legacy[0], id="line-dup")])
    db.execute("PRAGMA user_version = 0")
    db.conn.commit()
    db.conn.close()

    db = open_db(db_path)
    ids = sorted(r[0] for r in db.execute("SELECT id FROM usage_events").fetchall())
    assert ids == sorted(e.id for e in events)
    # A rescan now upserts onto the same rows instead of adding new ones.
    upsert_events(db, events)
    assert db.execute("SELECT count(*) FROM usage_events").fetchone()[0] == len(events)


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
