from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tokenburn.adapters.qwen import QwenAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

RANGE = DateRange(start=date(2026, 3, 1), end=date(2026, 3, 31))


def _row(rid: str, ts: str, **overrides) -> dict:
    row = {
        "schemaVersion": 1,
        "id": rid,
        "timestamp": ts,
        "sessionId": "sess-a",
        "model": "qwen-test-max",
        "source": "main",
        "inputTokens": 1000,
        "outputTokens": 300,
        "cachedTokens": 800,
        "thoughtsTokens": 50,
        "totalTokens": 1300,
    }
    row.update(overrides)
    return row


def _write_jsonl(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("".join((r if isinstance(r, str) else json.dumps(r)) + "\n" for r in rows))


def _qwen_home(tmp_path: Path) -> Path:
    home = tmp_path / ".qwen"
    _write_jsonl(
        home / "usage" / "token-usage-2026-03.jsonl",
        [
            _row("req-1", "2026-03-02T10:00:00Z"),
            "not json",
            _row("req-2", "2026-03-02T10:05:00Z", source="general-purpose", sessionId="sess-b"),
            _row("req-old", "2026-02-27T10:00:00Z"),  # out of range
        ],
    )
    # A second ledger file repeating req-1 must not double count it.
    _write_jsonl(home / "usage" / "token-usage-2026-04.jsonl", [_row("req-1", "2026-03-02T10:00:00Z")])
    _write_jsonl(
        home / "projects" / "-tmp-demo" / "chats" / "sess-a.jsonl",
        [{"sessionId": "sess-a", "cwd": "/tmp/demo-project", "type": "user"}],
    )
    return home


def _parse(cfg, home: Path):
    adapter = QwenAdapter(cfg, ProviderConfig(source="local_logs", paths=[str(home / "usage")]))
    [src] = adapter.discover()
    assert src.exists and src.path == (home / "usage").resolve()
    return list(adapter.parse(src, RANGE))


def test_qwen_usage_maps_tokens_and_dedupes(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    events = _parse(cfg, _qwen_home(tmp_path))

    assert len(events) == 2
    by_session = {e.session_id: e for e in events}
    e = by_session["sess-a"]
    assert e.provider == "qwen"
    assert e.model == "qwen-test-max"
    assert e.input_tokens == 200  # inputTokens minus cachedTokens
    assert e.cache_read_tokens == 800
    assert e.cache_creation_tokens == 0
    assert e.output_tokens == 300
    assert e.reasoning_tokens == 50  # subset of output, not added to total
    assert e.total_tokens == 1300
    assert e.project_path == "/tmp/demo-project"
    assert e.confidence is Confidence.EXACT_FROM_LOCAL_LOG

    # No chat transcript for sess-b, so no project.
    assert by_session["sess-b"].project_path is None


def test_qwen_event_ids_are_stable_across_rescans(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    home = _qwen_home(tmp_path)
    first = sorted(e.id for e in _parse(cfg, home))
    second = sorted(e.id for e in _parse(cfg, home))
    assert first == second
    assert len(set(first)) == 2


def test_qwen_redacts_project_paths(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    cfg.privacy.hash_project_paths = True
    events = _parse(cfg, _qwen_home(tmp_path))
    e = next(e for e in events if e.session_id == "sess-a")
    assert e.project_path is None
    assert e.project_hash
