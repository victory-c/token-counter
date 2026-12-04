from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tokenburn.adapters.base import DiscoveredSource
from tokenburn.adapters.continue_dev import ContinueAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

RANGE = DateRange(start=date(2026, 1, 1), end=date(2026, 1, 31))


def _rec(ts: str, model: str, prompt: int, generated: int, **extra) -> dict:
    return {
        "timestamp": ts,
        "eventName": "tokensGenerated",
        "schema": "0.2.0",
        "model": model,
        "provider": "fake-provider",
        "promptTokens": prompt,
        "generatedTokens": generated,
        "userId": "synthetic-user",
        **extra,
    }


def _write(path: Path, records: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text("\n".join(r if isinstance(r, str) else json.dumps(r) for r in records) + "\n")


def _adapter(cfg, root: Path) -> tuple[ContinueAdapter, DiscoveredSource]:
    adapter = ContinueAdapter(cfg, ProviderConfig(source="local_jsonl", paths=[str(root)]))
    [src] = adapter.discover()
    return adapter, src


def test_continue_parses_tokens_generated(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "dev_data"
    _write(
        root / "0.2.0" / "tokensGenerated.jsonl",
        [
            _rec("2026-01-05T10:00:00.000Z", "model-a", 1200, 80),
            "not json",
            _rec("2026-01-05T10:00:05.000Z", "model-b", 300, 0),
            _rec("2026-02-05T10:00:00.000Z", "model-a", 999, 9),  # out of range
            {"eventName": "chatInteraction", "timestamp": "2026-01-05T10:00:00.000Z"},
        ],
    )
    # Text-bearing sibling logs are never read.
    _write(root / "0.2.0" / "chatInteraction.jsonl", [{"prompt": "synthetic secret"}])

    adapter, src = _adapter(cfg, root)
    assert src.exists
    events = list(adapter.parse(src, RANGE))

    assert len(events) == 2
    a = next(e for e in events if e.model == "model-a")
    assert a.provider == "continue"
    assert a.input_tokens == 1200
    assert a.output_tokens == 80
    assert a.total_tokens == 1280
    assert a.cache_read_tokens is None
    assert a.session_id is None and a.project_path is None
    assert a.confidence is Confidence.EXACT_FROM_LOCAL_LOG
    assert a.timestamp_start.isoformat() == "2026-01-05T10:00:00+00:00"


def test_continue_ids_stable_and_collapse_across_schema_copies(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "dev_data"
    same = _rec("2026-01-06T08:00:00.000Z", "model-a", 50, 5)
    _write(root / "0.1.0" / "tokensGenerated.jsonl", [same])
    # Newer copy holds the same call twice (a genuine repeat) plus a new one.
    _write(
        root / "0.2.0" / "tokensGenerated.jsonl",
        [same, same, _rec("2026-01-06T09:00:00.000Z", "model-a", 70, 7)],
    )

    adapter, src = _adapter(cfg, root)
    first = list(adapter.parse(src, RANGE))
    second = list(adapter.parse(src, RANGE))

    assert len(first) == 3
    assert len({e.id for e in first}) == 3
    assert [e.id for e in first] == [e.id for e in second]


def test_continue_discover_reports_missing_dir(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    adapter, src = _adapter(cfg, tmp_path / "nope")
    assert not src.exists
    assert list(adapter.parse(src, RANGE)) == []
