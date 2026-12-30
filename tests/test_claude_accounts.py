from __future__ import annotations

import json
from datetime import date
from pathlib import Path

import pytest

from tokenburn.adapters.claude_code import COWORK_ENV, COWORK_KIND, ClaudeCodeAdapter
from tokenburn.config import ProviderConfig
from tokenburn.db import open_db, upsert_events
from tokenburn.models import DateRange

RANGE = DateRange(start=date(2026, 5, 1), end=date(2026, 5, 31))


def _assistant(msg_id: str, minute: int, session: str = "s1") -> dict:
    return {
        "type": "assistant", "sessionId": session, "cwd": "/Users/dev/game",
        "timestamp": f"2026-05-10T12:{minute:02d}:00Z",
        "message": {"id": msg_id, "model": "claude-sonnet-4-6", "usage": {"input_tokens": 1, "output_tokens": 1}},
    }


def _owner(org: str) -> dict:
    return {"type": "session-owner", "sessionId": "s1", "organizationUuid": org}


def _write(path: Path, rows: list[dict]) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join(json.dumps(r) + "\n" for r in rows))


@pytest.fixture
def scan(monkeypatch, tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    monkeypatch.setenv(COWORK_ENV, str(tmp_path / "app" / "local-agent-mode-sessions"))
    root = tmp_path / "projects"
    adapter = ClaudeCodeAdapter(cfg, ProviderConfig(enabled=True, source="local_jsonl", paths=[str(root)]))

    def run():
        src = next(s for s in adapter.discover() if s.path == root)
        return list(adapter.parse(src, RANGE))

    return run


def _accounts(events) -> dict[int, str | None]:
    return {e.timestamp_start.minute: e.account_id for e in events}


def _desktop(tmp_path: Path, org: str) -> Path:
    path = tmp_path / "app" / "claude-code-sessions" / "acct" / org / "local_x.json"
    path.parent.mkdir(parents=True)
    path.write_text(json.dumps({"cliSessionId": "s1", "title": "not read"}))
    return path


def test_no_record_means_unknown_account(scan, tmp_path):
    _write(tmp_path / "projects" / "-p" / "s1.jsonl", [_assistant("a", 1)])
    assert _accounts(scan()) == {1: None}


def test_session_switched_to_another_account_is_split(scan, tmp_path):
    _desktop(tmp_path, "org-own")
    main = tmp_path / "projects" / "-p" / "s1.jsonl"
    _write(main, [_assistant("a", 1), _assistant("b", 5), _owner("org-work"), _assistant("c", 9)])
    # Subagents carry no owner line; they follow the session's own file by time.
    _write(main.with_suffix("") / "subagents" / "agent-x.jsonl", [_assistant("d", 3), _assistant("e", 10)])
    assert _accounts(scan()) == {
        1: "org-own", 3: "org-own", 5: "org-own", 9: "org-work", 10: "org-work",
    }


def test_cowork_account_comes_from_its_folder(tmp_path, tmp_app_config, monkeypatch):
    cfg, _ = tmp_app_config
    root = tmp_path / "local-agent-mode-sessions"
    monkeypatch.setenv(COWORK_ENV, str(root))
    _write(root / "acct" / "org-own" / "local_1" / ".claude" / "projects" / "-p" / "s1.jsonl", [_assistant("a", 1)])
    adapter = ClaudeCodeAdapter(cfg, ProviderConfig(enabled=True, source="local_jsonl", paths=[]))
    src = next(s for s in adapter.discover() if s.kind == COWORK_KIND)
    assert _accounts(adapter.parse(src, RANGE)) == {1: "org-own"}


def test_rescan_keeps_an_account_whose_record_was_deleted(scan, tmp_path):
    record = _desktop(tmp_path, "org-own")
    _write(tmp_path / "projects" / "-p" / "s1.jsonl", [_assistant("a", 1)])
    db = open_db(tmp_path / "ledger.sqlite")
    upsert_events(db, scan())
    record.unlink()
    events = scan()
    assert _accounts(events) == {1: None}
    upsert_events(db, events)
    assert [r["account_id"] for r in db["usage_events"].rows] == ["org-own"]
