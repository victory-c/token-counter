from __future__ import annotations

import json
from pathlib import Path

import yaml

from tokenburn.classifier.engine import classify_range
from tokenburn.classifier.taxonomy import CLASSIFIER_VERSION
from tokenburn.config import DEFAULT_CONFIG_TEMPLATE, AppConfig
from tokenburn.db import open_db


def _cfg_pointing_at_fixtures(tmp_path: Path) -> AppConfig:
    raw = yaml.safe_load(DEFAULT_CONFIG_TEMPLATE)
    raw["db_path"] = str(tmp_path / "tokenburn.sqlite")
    raw["timezone"] = "UTC"
    raw["providers"]["claude_code"]["paths"] = [
        str(Path(__file__).parent / "fixtures" / "claude")
    ]
    raw["providers"]["codex"]["paths"] = [
        str(Path(__file__).parent / "fixtures" / "codex" / "sessions")
    ]
    return AppConfig.model_validate(raw)


def test_classify_persists_one_row_per_session(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    db = open_db(tmp_path / "tokenburn.sqlite")

    report = classify_range(db, cfg)
    assert report.total() == 2  # one Claude session + one Codex session

    rows = list(db.query("SELECT * FROM session_classifications ORDER BY provider"))
    assert len(rows) == 2
    providers = {r["provider"] for r in rows}
    assert providers == {"claude_code", "codex"}
    for r in rows:
        assert r["classifier"] == "heuristic"
        assert r["classifier_version"] == CLASSIFIER_VERSION
        assert r["features_json"]  # non-empty


def test_classify_hashes_cwd_before_persisting_features(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    cfg.privacy.hash_project_paths = True
    db = open_db(tmp_path / "tokenburn.sqlite")

    classify_range(db, cfg)

    rows = list(db.query("SELECT features_json FROM session_classifications"))
    assert rows
    for r in rows:
        assert "/Users/victorchun/demo" not in r["features_json"]
        features = json.loads(r["features_json"])
        assert features["cwd"] is None
        assert features["cwd_hash"]


def test_classify_redacts_cwd_before_persisting_features(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    cfg.privacy.redact_project_paths = True
    db = open_db(tmp_path / "tokenburn.sqlite")

    classify_range(db, cfg)

    rows = list(db.query("SELECT features_json FROM session_classifications"))
    assert rows
    for r in rows:
        assert "/Users/victorchun/demo" not in r["features_json"]
        features = json.loads(r["features_json"])
        assert features["cwd"] is None
        assert "cwd_hash" not in features


def test_classify_is_idempotent_without_reclassify(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    db = open_db(tmp_path / "tokenburn.sqlite")

    classify_range(db, cfg)
    second = classify_range(db, cfg)
    # Second run skips both already-classified sessions
    assert second.skipped_existing == 2


def test_reclassify_overwrites(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    db = open_db(tmp_path / "tokenburn.sqlite")

    classify_range(db, cfg)
    second = classify_range(db, cfg, reclassify=True)
    assert second.skipped_existing == 0
    rows = list(db.query("SELECT count(*) AS n FROM session_classifications"))
    assert rows[0]["n"] == 2  # still just two


def test_second_run_reports_zero_newly_classified(tmp_path):
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    db = open_db(tmp_path / "tokenburn.sqlite")

    classify_range(db, cfg)
    second = classify_range(db, cfg)
    assert second.provider_counts == {"claude_code": 0, "codex": 0}


def test_one_failing_session_does_not_abort_the_run(tmp_path, monkeypatch):
    import tokenburn.classifier.engine as engine

    real_classify = engine.classify

    def flaky(feat):
        if feat.provider == "claude_code":
            raise ValueError("malformed features")
        return real_classify(feat)

    monkeypatch.setattr(engine, "classify", flaky)
    cfg = _cfg_pointing_at_fixtures(tmp_path)
    db = open_db(tmp_path / "tokenburn.sqlite")
    errors = []

    report = classify_range(db, cfg, error_cb=lambda p, sid, exc: errors.append((p, str(exc))))

    assert report.failed == 1
    assert report.provider_counts == {"claude_code": 0, "codex": 1}
    assert errors == [("claude_code", "malformed features")]
    rows = list(db.query("SELECT provider FROM session_classifications"))
    assert [r["provider"] for r in rows] == ["codex"]


def test_range_skips_files_last_modified_before_it(tmp_path):
    import os
    import shutil
    from datetime import date

    from tokenburn.models import DateRange

    fixtures = Path(__file__).parent / "fixtures"
    claude_root = tmp_path / "claude"
    codex_root = tmp_path / "codex"
    shutil.copytree(fixtures / "claude", claude_root)
    shutil.copytree(fixtures / "codex" / "sessions", codex_root)
    # Claude transcript last written 2026-03-10; Codex rollout 2026-04-20.
    stale = next(claude_root.glob("**/*.jsonl"))
    fresh = next(codex_root.glob("**/rollout-*.jsonl"))
    os.utime(stale, (1773144000, 1773144000))
    os.utime(fresh, (1776686400, 1776686400))

    cfg = _cfg_pointing_at_fixtures(tmp_path)
    cfg.providers["claude_code"].paths = [str(claude_root)]
    cfg.providers["codex"].paths = [str(codex_root)]
    db = open_db(tmp_path / "tokenburn.sqlite")

    april = DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))
    report = classify_range(db, cfg, range_=april)

    assert report.provider_counts == {"claude_code": 0, "codex": 1}
    # Without a range every file is still read.
    assert classify_range(db, cfg, reclassify=True).total() == 2
