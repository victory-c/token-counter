"""Classifier orchestration.

Reads source JSONL via signals.iter_session_features, runs the heuristic
classifier on each session, and persists the result into
session_classifications. Returns per-provider counts for CLI feedback.
"""
from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import UTC, datetime

import sqlite_utils

from ..config import AppConfig
from ..models import DateRange
from ..privacy import project_identity
from .heuristic import classify
from .signals import (
    SessionFeatures,
    claude_code_features,
    codex_features,
    discover_claude_jsonl,
    discover_codex_rollouts,
)
from .taxonomy import CLASSIFIER_VERSION, TaskCategory


@dataclass
class ClassifyReport:
    provider_counts: dict[str, int]
    category_counts: dict[TaskCategory, int]
    skipped_existing: int
    failed: int = 0

    def total(self) -> int:
        return sum(self.provider_counts.values())


def _load_existing_session_ids(db: sqlite_utils.Database, provider: str) -> set[str]:
    rows = db.query(
        "SELECT session_id FROM session_classifications WHERE provider = :p",
        {"p": provider},
    )
    return {r["session_id"] for r in rows}


def _persist(
    db: sqlite_utils.Database,
    feat: SessionFeatures,
    cls,
    cfg: AppConfig,
) -> None:
    features = feat.to_json_safe()
    cwd, cwd_hash = project_identity(features.get("cwd"), cfg.privacy)
    features["cwd"] = cwd
    if cwd_hash:
        features["cwd_hash"] = cwd_hash

    row = {
        "session_id": feat.session_id,
        "provider": feat.provider,
        "task_category": cls.category.value,
        "confidence": cls.confidence,
        "classifier": "heuristic",
        "classifier_version": CLASSIFIER_VERSION,
        "features_json": json.dumps(features, default=str),
        "classified_at": datetime.now(UTC).isoformat(),
    }
    db["session_classifications"].insert(
        row, pk=("session_id", "provider"), replace=True
    )


# Commit every N newly classified sessions, so an interrupted run keeps its
# progress instead of losing everything since the start.
_COMMIT_EVERY = 100


def classify_range(
    db: sqlite_utils.Database,
    cfg: AppConfig,
    providers: list[str] | None = None,
    *,
    range_: DateRange | None = None,
    reclassify: bool = False,
    progress_cb=None,
    error_cb=None,
) -> ClassifyReport:
    """Classify all sessions for the requested providers.

    `range_` limits the scan to source files modified on or after its start
    (a file last written before the range cannot hold sessions in it).
    `progress_cb(provider, current, total)` is called as work progresses
    (used by the CLI to draw a progress bar; tests pass None).
    `error_cb(provider, session_id, exc)` is called for a session that fails
    to classify; that session is counted in `failed` and the run continues.
    """
    targets = providers or ["claude_code", "codex"]
    provider_counts: dict[str, int] = {}
    category_counts: dict[TaskCategory, int] = {c: 0 for c in TaskCategory}
    skipped = 0
    failed = 0

    sources = {
        "claude_code": lambda: claude_code_features(discover_claude_jsonl(cfg, range_)),
        "codex": lambda: codex_features(discover_codex_rollouts(cfg, range_)),
    }
    for provider in ("claude_code", "codex"):
        if provider not in targets:
            continue
        existing = set() if reclassify else _load_existing_session_ids(db, provider)
        sessions = sources[provider]()
        sids = list(sessions)
        classified = 0
        for i, sid in enumerate(sids, start=1):
            if progress_cb:
                progress_cb(provider, i, len(sids))
            if sid in existing:
                skipped += 1
                continue
            try:
                cls = classify(sessions[sid])
                _persist(db, sessions[sid], cls, cfg)
            except Exception as exc:  # one bad session must not sink the run
                failed += 1
                if error_cb:
                    error_cb(provider, sid, exc)
                continue
            category_counts[cls.category] += 1
            classified += 1
            if classified % _COMMIT_EVERY == 0:
                db.conn.commit()
        provider_counts[provider] = classified

    db.conn.commit()
    return ClassifyReport(
        provider_counts=provider_counts,
        category_counts=category_counts,
        skipped_existing=skipped,
        failed=failed,
    )
