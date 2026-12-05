from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tokenburn.adapters.grok import GrokAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

RANGE = DateRange(start=date(2026, 12, 1), end=date(2026, 12, 31))


def _row(hour: str, **overrides) -> dict:
    row = {
        "hour": hour,
        "product": "grok-bot",
        "model": "grok-bot-default",
        "usage_type": "included",
        "prompt": 100,
        "completion": 20,
        "cache_write": 5,
        "cache_read": 900,
        "cost_usd": 0,
        "requests": 3,
    }
    row.update(overrides)
    return row


def _write(path: Path, rows: list) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps({"source": "grok.com/dashboard/usage", "rows": rows}))


def _parse(cfg, imports: Path):
    adapter = GrokAdapter(cfg, ProviderConfig(source="manual_import", import_dir=str(imports)))
    [src] = adapter.discover()
    assert src.exists
    return list(adapter.parse(src, RANGE))


def test_grok_hourly_rows_map_token_meters(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    imports = tmp_path / "grok"
    _write(imports / "a.json", [_row("2026-12-04T23:00:00Z"), _row("2026-11-20T10:00:00Z")])
    [ev] = _parse(cfg, imports)  # the November row is out of range
    assert ev.provider == "grok" and ev.tool == "grok-bot" and ev.model == "grok-bot-default"
    assert (ev.input_tokens, ev.output_tokens, ev.cache_creation_tokens, ev.cache_read_tokens) == (100, 20, 5, 900)
    assert ev.total_tokens == 1025
    assert ev.request_count == 3
    assert ev.billed_cost_usd == 0
    assert ev.account_plan == "included"
    assert ev.confidence == Confidence.EXACT_FROM_PROVIDER_LOG


def test_grok_later_export_replaces_same_bucket(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    imports = tmp_path / "grok"
    _write(imports / "2026-12-04a.json", [_row("2026-12-04T23:00:00Z", prompt=10)])
    _write(imports / "2026-12-04b.json", [_row("2026-12-04T23:00:00Z", prompt=50), _row("2026-12-04T22:00:00Z")])
    events = _parse(cfg, imports)
    assert len(events) == 2
    by_hour = {e.timestamp_start.hour: e for e in events}
    assert by_hour[23].input_tokens == 50
    # Same bucket -> same id, so a re-import upserts instead of duplicating.
    again = _parse(cfg, imports)
    assert {e.id for e in again} == {e.id for e in events}


def test_grok_skips_bad_files_and_rows(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    imports = tmp_path / "grok"
    imports.mkdir(parents=True)
    (imports / "broken.json").write_text("{not json")
    _write(imports / "ok.json", [{"product": "grok-bot"}, "x", _row("2026-12-02T08:00:00Z", requests=0)])
    [ev] = _parse(cfg, imports)
    assert ev.request_count == 1


def test_grok_local_bucket_rows(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    imports = tmp_path / "grok"
    row = _row("x")
    del row["hour"]
    row.update(local_date="2026-12-03", local_hour=18, timezone="America/Los_Angeles")
    _write(imports / "a.json", [row])
    [ev] = _parse(cfg, imports)
    assert ev.timestamp_start.isoformat() == "2026-12-03T18:00:00-08:00"
    assert ev.input_tokens == 100
