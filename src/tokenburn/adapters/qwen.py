from __future__ import annotations

import json
from collections.abc import Iterator
from pathlib import Path

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date, parse_iso
from ..util.hashing import event_id
from ..util.paths import resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter

# How many leading lines of a chat file to scan for its `cwd` field. Every
# record carries it, so the first line is normally enough.
_CWD_SCAN_LINES = 20


def _int(value) -> int:
    try:
        return int(value or 0)
    except (TypeError, ValueError):
        return 0


def _session_cwd(chat_path: Path) -> str | None:
    """Read only the `cwd` field from the start of a Qwen chat transcript."""
    try:
        with chat_path.open("r", encoding="utf-8", errors="replace") as fh:
            for _ in range(_CWD_SCAN_LINES):
                line = fh.readline()
                if not line:
                    break
                try:
                    cwd = json.loads(line).get("cwd")
                except (json.JSONDecodeError, AttributeError):
                    continue
                if isinstance(cwd, str) and cwd:
                    return cwd
    except OSError:
        pass
    return None


class QwenAdapter(ProviderAdapter):
    """Qwen Code's per-request usage ledger (~/.qwen/usage/token-usage-*.jsonl).

    Each row is one API response. `inputTokens` includes `cachedTokens`, and
    `thoughtsTokens` is already part of `outputTokens` (totalTokens ==
    inputTokens + outputTokens), so reasoning is recorded but not added again.
    The chat transcripts under ~/.qwen/projects repeat the same requests; they
    are only consulted for each session's working directory.
    """

    id = "qwen"
    display_name = "Qwen Code"

    def discover(self) -> list[DiscoveredSource]:
        candidates = resolve_log_dirs(
            self.provider_config.paths, env_subdirs=[], fallbacks=["~/.qwen/usage"]
        )
        existing = [p for p in candidates if p.is_dir()]
        return [
            DiscoveredSource(provider=self.id, path=p, kind="local_jsonl_dir", exists=p.is_dir())
            for p in (existing or candidates[:1])
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        path = source.path
        if not path.exists():
            return
        files = sorted(path.glob("token-usage-*.jsonl")) if path.is_dir() else [path]
        projects = (path if path.is_dir() else path.parent).parent / "projects"
        # sessionId -> chat transcript; its cwd is read lazily, once per session.
        chats = {c.stem: c for c in sorted(projects.glob("*/chats/*.jsonl"))}
        cwds: dict[str, str | None] = {}
        seen: set[str] = set()
        for f in files:
            yield from self._parse_file(f, range_, chats, cwds, seen)

    def _parse_file(
        self,
        path: Path,
        range_: DateRange,
        chats: dict[str, Path],
        cwds: dict[str, str | None],
        seen: set[str],
    ) -> Iterator[UsageEvent]:
        tz = self.app_config.timezone
        privacy = self.app_config.privacy
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict) or not rec.get("id") or not rec.get("timestamp"):
                    continue
                try:
                    ts = parse_iso(str(rec["timestamp"]))
                except (ValueError, TypeError):
                    continue
                if not range_.start <= local_date(ts, tz) <= range_.end:
                    continue
                eid = event_id("qwen", str(rec["id"]))
                if eid in seen:
                    continue
                seen.add(eid)

                session_id = rec.get("sessionId")
                session_id = session_id if isinstance(session_id, str) and session_id else None
                if session_id in chats and session_id not in cwds:
                    cwds[session_id] = _session_cwd(chats[session_id])
                project, project_hash = project_identity(cwds.get(session_id), privacy)
                cached = _int(rec.get("cachedTokens"))
                input_tokens = max(0, _int(rec.get("inputTokens")) - cached)
                output_tokens = _int(rec.get("outputTokens"))

                yield UsageEvent(
                    id=eid,
                    provider=self.id,
                    tool="qwen_code",
                    model=rec.get("model"),
                    session_id=session_id,
                    conversation_id=session_id,
                    project_path=project,
                    project_hash=project_hash,
                    timestamp_start=ts,
                    timezone=tz,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_creation_tokens=0,
                    cache_read_tokens=cached,
                    reasoning_tokens=_int(rec.get("thoughtsTokens")),
                    total_tokens=input_tokens + output_tokens + cached,
                    source_type="local_jsonl",
                    source_path=str(path),
                    source_parser="qwen_usage_jsonl",
                    confidence=Confidence.EXACT_FROM_LOCAL_LOG,
                )
