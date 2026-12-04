from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date
from ..util.hashing import event_id
from ..util.paths import resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter


def _load_json(path: Path) -> dict | None:
    try:
        data = json.loads(path.read_text(encoding="utf-8", errors="replace"))
    except (OSError, json.JSONDecodeError):
        return None
    return data if isinstance(data, dict) else None


def _count(metrics: dict, key: str) -> int:
    try:
        return max(0, int(metrics.get(key) or 0))
    except (TypeError, ValueError):
        return 0


def _split_input(metrics: dict) -> tuple[int, int, int]:
    """Return (input, cache_creation, cache_read) in ledger semantics.

    Cline copies each provider's usage as-is. OpenAI-style providers count
    cached tokens inside inputTokens; Anthropic-style ones report them apart.
    Detect per record: a cache read larger than the input can only be
    exclusive, otherwise treat the input as inclusive and remove the cache.
    """
    raw_input = _count(metrics, "inputTokens")
    cache_read = _count(metrics, "cacheReadTokens")
    cache_write = _count(metrics, "cacheWriteTokens")
    if cache_read <= raw_input:
        raw_input -= cache_read
    return raw_input, cache_write, cache_read


class ClineAdapter(ProviderAdapter):
    """Native Cline desktop sessions under ~/.cline/data/sessions.

    Each session dir holds ``<id>.json`` (metadata: cwd, importedFrom) and
    ``*.messages.json`` files for the lead agent, teammates and subagents.
    Teammate files are successive snapshots of one conversation, so a
    message can appear in several files: events are keyed on
    (lead session id, message id) and emitted once.
    """

    id = "cline"
    display_name = "Cline"

    def discover(self) -> list[DiscoveredSource]:
        dirs = resolve_log_dirs(
            self.provider_config.paths,
            env_subdirs=[],
            fallbacks=["~/.cline/data/sessions"],
        )
        return [
            DiscoveredSource(
                provider=self.id, path=d, kind="cline_sessions_dir", exists=d.is_dir()
            )
            for d in dirs
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        if not source.path.is_dir():
            return
        for session_dir in sorted(p for p in source.path.iterdir() if p.is_dir()):
            yield from self._parse_session(session_dir, range_)

    def _parse_session(self, session_dir: Path, range_: DateRange) -> Iterator[UsageEvent]:
        meta = _load_json(session_dir / f"{session_dir.name}.json")
        # Without metadata we cannot tell a native session from an import.
        if meta is None:
            return
        # Imported history duplicates Claude Code / Codex / OpenCode logs that
        # their own adapters already count.
        if (meta.get("metadata") or {}).get("importedFrom"):
            return

        tz = self.app_config.timezone
        lead_id = str(meta.get("session_id") or session_dir.name)
        project, project_hash = project_identity(
            meta.get("cwd") or meta.get("workspace_root"), self.app_config.privacy
        )

        lead_file = session_dir / f"{session_dir.name}.messages.json"
        files = sorted(session_dir.glob("*.messages.json"), key=lambda p: (p != lead_file, p.name))
        seen: set[str] = set()
        for path in files:
            doc = _load_json(path)
            if doc is None:
                continue
            # Teammate/subagent files live in their lead's dir and carry their
            # own sessionId; usage is rolled up to the lead session.
            conversation_id = str(doc.get("sessionId") or lead_id)
            for msg in doc.get("messages") or []:
                if not isinstance(msg, dict) or msg.get("role") != "assistant":
                    continue
                metrics = msg.get("metrics")
                msg_id = msg.get("id")
                ts_ms = msg.get("ts")
                if not isinstance(metrics, dict) or not msg_id or not isinstance(ts_ms, int | float):
                    continue
                key = event_id("cline", lead_id, str(msg_id))
                if key in seen:
                    continue
                seen.add(key)

                try:
                    ts = datetime.fromtimestamp(ts_ms / 1000, tz=UTC)
                except (OverflowError, OSError, ValueError):
                    continue
                if not range_.start <= local_date(ts, tz) <= range_.end:
                    continue

                input_tokens, cache_write, cache_read = _split_input(metrics)
                output_tokens = _count(metrics, "outputTokens")
                total = input_tokens + output_tokens + cache_write + cache_read
                if total == 0:
                    continue

                info = msg.get("modelInfo") or {}
                model = info.get("id") or meta.get("model")
                provider = info.get("provider") or meta.get("provider")
                yield UsageEvent(
                    id=key,
                    provider=self.id,
                    tool="cline",
                    model=model,
                    model_alias=f"{provider}/{model}" if provider and model else None,
                    session_id=lead_id,
                    conversation_id=conversation_id,
                    project_path=project,
                    project_hash=project_hash,
                    timestamp_start=ts,
                    timezone=tz,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_creation_tokens=cache_write,
                    cache_read_tokens=cache_read,
                    total_tokens=total,
                    source_type="local_json",
                    source_path=str(path),
                    source_parser="cline_messages_json",
                    confidence=Confidence.EXACT_FROM_PROVIDER_LOG,
                )
