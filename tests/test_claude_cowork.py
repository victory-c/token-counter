from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from tokenburn.adapters.claude_code import COWORK_ENV, COWORK_KIND, ClaudeCodeAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import DateRange
from tokenburn.util.hashing import event_id

RANGE = DateRange(start=date(2026, 5, 1), end=date(2026, 5, 31))


def _assistant(msg_id: str, cwd: str, output: int) -> dict:
    return {
        "type": "assistant",
        "sessionId": "sess-cowork-1",
        "cwd": cwd,
        "timestamp": "2026-05-10T12:00:00Z",
        "message": {
            "id": msg_id,
            "model": "claude-sonnet-4-6",
            "usage": {
                "input_tokens": 10,
                "output_tokens": output,
                "cache_creation_input_tokens": 100,
                "cache_read_input_tokens": 1000,
            },
        },
    }


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


def _cowork_tree(home: Path) -> Path:
    root = home / "Library" / "Application Support" / "Claude" / "local-agent-mode-sessions"
    session = root / "acct-a" / "org-b" / "local_fake1"
    cwd = str(session / "outputs")
    projects = session / ".claude" / "projects" / "-fake-slug"
    _write(projects / "sess-cowork-1.jsonl", [_assistant("msg_a", cwd, 5), _assistant("msg_a", cwd, 50)])
    _write(projects / "sess-cowork-1" / "subagents" / "agent-x.jsonl", [_assistant("msg_b", cwd, 7)])
    # audit.jsonl repeats the message with a streaming-snapshot output count.
    _write(session / "audit.jsonl", [_assistant("msg_a", cwd, 1)])
    return root


def test_discover_adds_cowork_root_when_present(monkeypatch, tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    monkeypatch.delenv("CLAUDE_CONFIG_DIR", raising=False)
    monkeypatch.delenv(COWORK_ENV)
    monkeypatch.setenv("HOME", str(tmp_path))
    root = _cowork_tree(tmp_path)

    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[str(tmp_path / "nope")])
    sources = ClaudeCodeAdapter(cfg, pcfg).discover()

    cowork = [s for s in sources if s.kind == COWORK_KIND]
    assert len(cowork) == 1 and cowork[0].exists and cowork[0].path == root


def test_discover_skips_cowork_root_when_missing(monkeypatch, tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    monkeypatch.delenv(COWORK_ENV)
    monkeypatch.setenv("HOME", str(tmp_path))
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[])
    assert not [s for s in ClaudeCodeAdapter(cfg, pcfg).discover() if s.kind == COWORK_KIND]


def test_cowork_parse_reads_transcripts_not_audit(monkeypatch, tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    monkeypatch.setenv("HOME", str(tmp_path))
    root = _cowork_tree(tmp_path)
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[str(root)])
    adapter = ClaudeCodeAdapter(cfg, pcfg)
    [src] = adapter.discover()
    assert src.kind == COWORK_KIND

    events = list(adapter.parse(src, RANGE))

    assert all("audit.jsonl" not in e.source_path for e in events)
    assert {e.id for e in events} == {event_id("claude_code", "msg_a"), event_id("claude_code", "msg_b")}
    # The same message seen on several rows keeps one id; the last row wins on upsert.
    last_a = [e for e in events if e.id == event_id("claude_code", "msg_a")][-1]
    assert last_a.output_tokens == 50
    assert last_a.total_tokens == 10 + 50 + 100 + 1000
    assert last_a.session_id == "sess-cowork-1"
    assert last_a.project_path.endswith("local_fake1/outputs")


@pytest.mark.parametrize("value", ["", "off", "0", "false", "No"])
def test_cowork_env_turns_source_off(monkeypatch, tmp_path, tmp_app_config, value):
    cfg, _ = tmp_app_config
    monkeypatch.setenv("HOME", str(tmp_path))
    monkeypatch.setenv(COWORK_ENV, value)
    _cowork_tree(tmp_path)
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[str(tmp_path / "nope")])
    assert not [s for s in ClaudeCodeAdapter(cfg, pcfg).discover() if s.kind == COWORK_KIND]


def test_cowork_env_overrides_root(monkeypatch, tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    monkeypatch.setenv("HOME", str(tmp_path / "elsewhere"))
    root = _cowork_tree(tmp_path)
    moved = root.rename(tmp_path / "custom-cowork")
    monkeypatch.setenv(COWORK_ENV, str(moved))
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[str(tmp_path / "nope")])
    adapter = ClaudeCodeAdapter(cfg, pcfg)

    [src] = [s for s in adapter.discover() if s.kind == COWORK_KIND]

    assert src.path == moved
    assert {e.id for e in adapter.parse(src, RANGE)} == {
        event_id("claude_code", "msg_a"),
        event_id("claude_code", "msg_b"),
    }


def test_test_suite_never_sees_real_cowork_root(tmp_app_config):
    # The autouse conftest fixture keeps fixture-only scans hermetic.
    cfg, _ = tmp_app_config
    pcfg = ProviderConfig(enabled=True, source="local_jsonl", paths=[])
    assert not [s for s in ClaudeCodeAdapter(cfg, pcfg).discover() if s.kind == COWORK_KIND]
