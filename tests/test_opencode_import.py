from __future__ import annotations

import json
import sqlite3
from datetime import UTC, date, datetime
from pathlib import Path

from tokenburn.adapters.base import DiscoveredSource
from tokenburn.adapters.opencode import OpenCodeAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

APRIL = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
T0 = int(datetime(2026, 4, 10, 12, 0, tzinfo=UTC).timestamp() * 1000)


def _msg(msg_id, session, *, tokens=None, role="assistant", created=T0, **extra):
    data = {
        "id": msg_id,
        "sessionID": session,
        "role": role,
        "providerID": "anthropic",
        "modelID": "claude-sonnet-4-5",
        "time": {"created": created, "completed": created + 2500},
        "path": {"cwd": "/tmp/demo-project", "root": "/tmp/demo-project"},
        "cost": 0,
        **extra,
    }
    if tokens is not None:
        data["tokens"] = tokens
    return data


def _tokens(inp, out, reasoning=0, read=0, write=0, total=None):
    t = {"input": inp, "output": out, "reasoning": reasoning, "cache": {"read": read, "write": write}}
    if total is not None:
        t["total"] = total
    return t


def _make_db(path: Path, messages: list[dict], directory="/tmp/session-dir") -> Path:
    con = sqlite3.connect(path)
    con.execute("CREATE TABLE session (id TEXT PRIMARY KEY, directory TEXT, title TEXT)")
    con.execute(
        "CREATE TABLE message (id TEXT PRIMARY KEY, session_id TEXT, time_created INTEGER, "
        "time_updated INTEGER, data TEXT)"
    )
    for m in messages:
        con.execute(
            "INSERT OR IGNORE INTO session VALUES (?, ?, 'synthetic title')", (m["sessionID"], directory)
        )
        data = {k: v for k, v in m.items() if k not in {"id", "sessionID"}}
        con.execute(
            "INSERT INTO message VALUES (?, ?, ?, ?, ?)",
            (m["id"], m["sessionID"], m["time"]["created"], m["time"]["created"], json.dumps(data)),
        )
    con.commit()
    con.close()
    return path


def _adapter(cfg, root: Path) -> OpenCodeAdapter:
    return OpenCodeAdapter(cfg, ProviderConfig(enabled=True, source="local_sqlite", paths=[str(root)]))


def test_opencode_db_maps_tokens_and_skips_noise(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    db = _make_db(
        tmp_path / "opencode.db",
        [
            # Current format: output excludes reasoning, total includes it.
            _msg("msg_a", "ses_1", tokens=_tokens(100, 40, reasoning=10, read=500, write=50, total=700)),
            # Errored call with zero tokens: skipped.
            _msg("msg_b", "ses_1", tokens=_tokens(0, 0), error={"name": "APIError"}),
            # User message: skipped.
            _msg("msg_c", "ses_1", role="user"),
            # Out of range.
            _msg("msg_d", "ses_1", tokens=_tokens(5, 5), created=T0 + 40 * 86_400_000),
            # No cwd: falls back to the session directory.
            _msg("msg_e", "ses_2", tokens=_tokens(7, 3), path={}),
        ],
    )
    adapter = _adapter(cfg, tmp_path)
    [src] = [s for s in adapter.discover() if s.exists]
    assert src.path == db.resolve()

    events = {e.session_id: e for e in adapter.parse(src, APRIL)}
    assert set(events) == {"ses_1", "ses_2"}

    e = events["ses_1"]
    assert e.provider == "opencode" and e.tool == "opencode"
    assert e.model == "claude-sonnet-4-5"
    assert e.model_alias == "anthropic/claude-sonnet-4-5"
    assert (e.input_tokens, e.output_tokens, e.reasoning_tokens) == (100, 50, 10)
    assert (e.cache_read_tokens, e.cache_creation_tokens) == (500, 50)
    assert e.total_tokens == 700
    assert e.project_path == "/tmp/demo-project"
    assert e.timestamp_start == datetime(2026, 4, 10, 12, 0, tzinfo=UTC)
    assert (e.timestamp_end - e.timestamp_start).total_seconds() == 2.5
    assert e.confidence is Confidence.EXACT_FROM_LOCAL_LOG
    assert e.source_type == "local_sqlite"

    assert events["ses_2"].project_path == "/tmp/session-dir"
    assert events["ses_2"].total_tokens == 10

    # Rescans give the same ids.
    assert {x.id for x in adapter.parse(src, APRIL)} == {x.id for x in events.values()}


def test_opencode_respects_project_privacy(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    cfg.privacy.hash_project_paths = True
    _make_db(tmp_path / "opencode.db", [_msg("msg_a", "ses_1", tokens=_tokens(1, 1))])
    adapter = _adapter(cfg, tmp_path)
    [e] = adapter.parse(adapter.discover()[0], APRIL)
    assert e.project_path is None and e.project_hash


def test_opencode_legacy_json_and_db_collapse_to_one_event(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    shared = _msg("msg_shared", "ses_1", tokens=_tokens(10, 20, reasoning=5))
    _make_db(tmp_path / "opencode.db", [shared])
    legacy = tmp_path / "storage" / "message" / "ses_1"
    legacy.mkdir(parents=True)
    (legacy / "msg_shared.json").write_text(json.dumps(shared))
    (legacy / "msg_old.json").write_text(json.dumps(_msg("msg_old", "ses_1", tokens=_tokens(3, 4, reasoning=2))))

    adapter = _adapter(cfg, tmp_path)
    sources = adapter.discover()
    assert {s.kind for s in sources} == {"opencode_sqlite", "opencode_json_dir"}
    events = {}
    for s in sources:
        for e in adapter.parse(s, APRIL):
            events[e.id] = e  # the ledger upserts on id
    assert len(events) == 2

    old = next(e for e in events.values() if e.output_tokens + e.reasoning_tokens < 10)
    assert old.source_type == "local_json"
    # Legacy builds stored output with reasoning already included.
    assert (old.output_tokens, old.reasoning_tokens, old.total_tokens) == (4, 2, 7)


def test_opencode_missing_db_yields_nothing(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    adapter = _adapter(cfg, tmp_path)
    src = DiscoveredSource(provider="opencode", path=tmp_path / "opencode.db", kind="opencode_sqlite", exists=False)
    assert list(adapter.parse(src, APRIL)) == []


def test_opencode_bad_json_row_does_not_hide_db(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    db = _make_db(tmp_path / "opencode.db", [_msg("msg_ok", "ses_1", tokens=_tokens(10, 5))])
    con = sqlite3.connect(db)
    con.execute("INSERT INTO message VALUES ('msg_bad', 'ses_1', ?, ?, '{not json')", (T0, T0))
    con.execute("INSERT INTO message VALUES ('msg_null', 'ses_1', ?, ?, NULL)", (T0, T0))
    con.commit()
    con.close()
    adapter = _adapter(cfg, tmp_path)
    [e] = adapter.parse(adapter.discover()[0], APRIL)
    assert e.total_tokens == 15


def test_opencode_db_row_without_total_adds_reasoning_to_output(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    # DB rows come from builds that subtract reasoning from output; with no
    # total to check against, reasoning is added back.
    _make_db(tmp_path / "opencode.db", [_msg("msg_a", "ses_1", tokens=_tokens(10, 20, reasoning=5))])
    adapter = _adapter(cfg, tmp_path)
    [e] = adapter.parse(adapter.discover()[0], APRIL)
    assert (e.output_tokens, e.reasoning_tokens, e.total_tokens) == (25, 5, 35)


def test_opencode_total_proves_reasoning_already_in_output(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    _make_db(
        tmp_path / "opencode.db",
        [_msg("msg_a", "ses_1", tokens=_tokens(10, 20, reasoning=5, total=30))],
    )
    adapter = _adapter(cfg, tmp_path)
    [e] = adapter.parse(adapter.discover()[0], APRIL)
    assert (e.output_tokens, e.reasoning_tokens, e.total_tokens) == (20, 5, 30)
