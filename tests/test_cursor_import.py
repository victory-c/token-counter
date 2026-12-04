from __future__ import annotations

from datetime import date
from pathlib import Path

from tokenburn.adapters.base import DiscoveredSource
from tokenburn.adapters.cursor import CursorAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange


def test_cursor_csv_import_handles_auto_and_cost_only(tmp_app_config):
    cfg, _ = tmp_app_config
    csv_path = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    pcfg = ProviderConfig(enabled=True, source="manual_import", import_dir=str(csv_path.parent))
    adapter = CursorAdapter(cfg, pcfg)
    src = DiscoveredSource(provider="cursor", path=csv_path, kind="manual_import", exists=True)
    range_ = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
    events = list(adapter.parse(src, range_))

    assert len(events) == 3
    by_session = {e.session_id: e for e in events}

    s1 = by_session["s1"]
    assert s1.model == "claude-sonnet-4"
    assert s1.input_tokens == 1000
    assert s1.cache_read_tokens == 5000
    assert s1.billed_cost_usd == 0.10
    assert s1.confidence is Confidence.MANUAL_IMPORT

    s2 = by_session["s2"]
    assert s2.model == "cursor-auto"
    assert s2.model_alias is None

    s3 = by_session["s3"]
    assert s3.model == "cursor-auto"
    assert s3.input_tokens is None
    assert s3.output_tokens is None
    assert s3.billed_cost_usd == 0.40
    assert s3.confidence is Confidence.MANUAL_IMPORT


def test_cursor_import_redacts_project_paths(tmp_app_config):
    cfg, _ = tmp_app_config
    cfg.privacy.redact_project_paths = True
    csv_path = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    pcfg = ProviderConfig(enabled=True, source="manual_import", import_dir=str(csv_path.parent))
    adapter = CursorAdapter(cfg, pcfg)
    src = DiscoveredSource(provider="cursor", path=csv_path, kind="manual_import", exists=True)
    range_ = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
    events = list(adapter.parse(src, range_))

    assert events
    assert {e.project_path for e in events} == {None}
    assert {e.project_hash for e in events} == {None}


def test_cursor_import_hashes_project_paths_without_storing_raw_path(tmp_app_config):
    cfg, _ = tmp_app_config
    cfg.privacy.hash_project_paths = True
    csv_path = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    pcfg = ProviderConfig(enabled=True, source="manual_import", import_dir=str(csv_path.parent))
    adapter = CursorAdapter(cfg, pcfg)
    src = DiscoveredSource(provider="cursor", path=csv_path, kind="manual_import", exists=True)
    range_ = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
    events = list(adapter.parse(src, range_))

    assert events
    assert {e.project_path for e in events} == {None}
    assert all(e.project_hash for e in events)


OLD_HEADER = (
    "Date,Kind,Model,Max Mode,Input (w/ Cache Write),Input (w/o Cache Write),"
    "Cache Read,Output Tokens,Total Tokens,Cost\n"
)
NEW_HEADER = (
    "Date,Cloud Agent ID,Automation ID,Kind,Model,Max Mode,Input (w/ Cache Write),"
    "Input (w/o Cache Write),Cache Read,Output Tokens,Total Tokens,Cost\n"
)


def _parse_dir(cfg, folder: Path, start=date(2026, 3, 1), end=date(2026, 3, 31)):
    pcfg = ProviderConfig(enabled=True, source="manual_import", import_dir=str(folder))
    adapter = CursorAdapter(cfg, pcfg)
    src = DiscoveredSource(provider="cursor", path=folder, kind="manual_import_dir", exists=True)
    return list(adapter.parse(src, DateRange(start=start, end=end)))


def test_cursor_overlapping_exports_share_event_ids(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    folder = tmp_path / "cursor"
    folder.mkdir()
    # Older export: taken while request B was still running (partial tokens),
    # and shows "Included" where the newer export shows a price.
    (folder / "usage-events-2026-03-10.csv").write_text(
        OLD_HEADER
        + "2026-03-09T10:00:00.100Z,Included,model-x,Yes,0,100,1000,10,1110,Included\n"
        + "2026-03-10T08:00:00.200Z,Included,model-x,No,0,50,200,5,255,Included\n"
    )
    # Newer export repeats A and B (final numbers) and adds C plus two
    # distinct requests that share a timestamp and model.
    (folder / "usage-events-2026-03-20.csv").write_text(
        NEW_HEADER
        + "2026-03-20T09:00:00.000Z,,,Included,model-y,No,0,7,0,3,10,Included\n"
        + "2026-03-20T09:00:00.000Z,,,Included,model-y,No,0,9,0,4,13,Included\n"
        + "2026-03-15T12:00:00.000Z,,,Included,Auto,No,0,1,2,3,6,Included\n"
        + "2026-03-10T08:00:00.200Z,,,Included,model-x,No,0,80,900,20,1000,Included\n"
        + "2026-03-09T10:00:00.100Z,,,Included,model-x,Yes,0,100,1000,10,1110,0.42\n"
    )

    events = _parse_dir(cfg, folder)
    by_file: dict[str, dict[str, object]] = {}
    for e in events:
        by_file.setdefault(Path(e.source_path).name, {})[e.id] = e

    old = by_file["usage-events-2026-03-10.csv"]
    new = by_file["usage-events-2026-03-20.csv"]
    assert set(old) <= set(new)
    assert len(new) == 5  # same-timestamp requests stay distinct
    # Dedupe by id (the ledger upserts): the newer export wins, totals are final.
    merged = {e.id: e for e in events}
    assert len(merged) == 5
    assert sum(e.total_tokens for e in merged.values()) == 1110 + 1000 + 6 + 10 + 13

    # Stable across rescans and independent of the scanned range.
    assert [e.id for e in _parse_dir(cfg, folder)] == [e.id for e in events]
    narrow = _parse_dir(cfg, folder, start=date(2026, 3, 20), end=date(2026, 3, 20))
    assert {e.id for e in narrow} == {e.id for e in events if e.timestamp_start.day == 20}


def test_cursor_ids_include_session_and_kind(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    folder = tmp_path / "cursor"
    folder.mkdir()
    ts = "2026-03-12T07:30:00.000Z"
    # Two exports, each holding one row for the same timestamp + model, but
    # from different cloud-agent sessions / kinds. With a (timestamp, model,
    # occurrence) key both would be occurrence 0 and collide across files.
    (folder / "usage-events-2026-03-12.csv").write_text(
        NEW_HEADER
        + f"{ts},agent-a,,Included,model-z,No,0,10,0,1,11,Included\n"
        + f"{ts},,auto-1,Included,model-z,No,0,20,0,2,22,Included\n"
    )
    (folder / "usage-events-2026-03-13.csv").write_text(
        NEW_HEADER
        + f"{ts},agent-b,,Included,model-z,No,0,30,0,3,33,Included\n"
        + f"{ts},,,Usage-based,model-z,No,0,40,0,4,44,0.01\n"
        # Same request as agent-a in the earlier export: must still collapse.
        + f"{ts},agent-a,,Included,model-z,No,0,10,0,1,11,0.02\n"
    )

    events = _parse_dir(cfg, folder)
    assert len(events) == 5
    merged = {e.id: e for e in events}
    assert len(merged) == 4
    assert sum(e.total_tokens for e in merged.values()) == 11 + 22 + 33 + 44
    assert {e.session_id for e in merged.values()} == {"agent-a", "auto-1", "agent-b", None}

    # Within one file, rows sharing timestamp + model + session + kind are
    # still told apart by the occurrence counter.
    dup = tmp_path / "dup"
    dup.mkdir()
    (dup / "usage-events-2026-03-14.csv").write_text(
        NEW_HEADER
        + f"{ts},agent-a,,Included,model-z,No,0,1,0,1,2,Included\n"
        + f"{ts},agent-a,,Included,model-z,No,0,2,0,2,4,Included\n"
    )
    assert len({e.id for e in _parse_dir(cfg, dup)}) == 2
