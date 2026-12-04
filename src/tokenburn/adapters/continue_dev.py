"""Continue (VS Code / JetBrains extension) usage from its local dev_data logs.

Continue appends one ``tokensGenerated`` record per LLM call to
``~/.continue/dev_data/<schema>/tokensGenerated.jsonl``::

    {"timestamp": "...Z", "eventName": "tokensGenerated", "schema": "0.2.0",
     "model": "...", "provider": "...", "promptTokens": N, "generatedTokens": M, ...}

Only those numeric fields plus model/timestamp are read; the sibling
``chatInteraction``/``editOutcome`` logs hold prompt and code text and are
never opened. ``dev_data/devdata.sqlite`` mirrors the same rows in a
``tokens_generated`` table, so it is deliberately ignored to avoid double
counting. Records carry no cache split, session id or project path.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from pathlib import Path

from ..models import Confidence, DateRange, UsageEvent
from ..util.dates import local_date, parse_iso
from ..util.hashing import event_id
from ..util.paths import resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter

LOG_NAME = "tokensGenerated.jsonl"


class ContinueAdapter(ProviderAdapter):
    id = "continue"
    display_name = "Continue"

    def discover(self) -> list[DiscoveredSource]:
        candidates = resolve_log_dirs(
            self.provider_config.paths,
            env_subdirs=[("CONTINUE_GLOBAL_DIR", "dev_data")],
            fallbacks=["~/.continue/dev_data"],
        )
        existing = [p for p in candidates if p.is_dir()]
        return [
            DiscoveredSource(provider=self.id, path=p, kind="local_dev_data_dir", exists=p.is_dir())
            for p in (existing or candidates[:1])
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        path = source.path
        if path.is_file():
            files = [path]
        elif path.is_dir():
            files = sorted(path.rglob(LOG_NAME))
        else:
            return
        # The same call can show up in several schema-version copies of the
        # log. Ids are content-derived (not path-derived), so copies collapse.
        seen: set[str] = set()
        for f in files:
            for ev in self._parse_file(f, range_):
                if ev.id not in seen:
                    seen.add(ev.id)
                    yield ev

    def _parse_file(self, path: Path, range_: DateRange) -> Iterator[UsageEvent]:
        tz = self.app_config.timezone
        # Occurrence counter keeps genuinely repeated identical calls distinct
        # while still giving the n-th copy the same id in every file.
        occurrences: Counter[tuple] = Counter()
        for line in _read_lines(path):
            try:
                rec = json.loads(line)
            except json.JSONDecodeError:
                continue
            if not isinstance(rec, dict) or rec.get("eventName", "tokensGenerated") != "tokensGenerated":
                continue
            ts_raw = rec.get("timestamp")
            try:
                ts = parse_iso(str(ts_raw))
            except (ValueError, TypeError, OverflowError):
                continue
            input_tokens = _to_int(rec.get("promptTokens"))
            output_tokens = _to_int(rec.get("generatedTokens"))
            if input_tokens is None and output_tokens is None:
                continue
            model = str(rec.get("model") or "").strip() or None
            provider = str(rec.get("provider") or "").strip()

            key = (str(ts_raw), model or "", provider, input_tokens, output_tokens)
            occurrences[key] += 1
            if not range_.start <= local_date(ts, tz) <= range_.end:
                continue

            yield UsageEvent(
                id=event_id("continue", *map(str, key), str(occurrences[key])),
                provider=self.id,
                tool="continue",
                model=model,
                model_alias=model,
                timestamp_start=ts,
                timezone=tz,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                total_tokens=(input_tokens or 0) + (output_tokens or 0),
                source_type="local_jsonl",
                source_path=str(path),
                source_parser="continue_tokens_generated",
                confidence=Confidence.EXACT_FROM_LOCAL_LOG,
            )


def _read_lines(path: Path) -> Iterator[str]:
    """Yield lines of ``path``; an unreadable file (permissions, deleted
    mid-scan, I/O error) ends early instead of aborting the whole parse."""
    try:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield from fh
    except OSError:
        return


def _to_int(v) -> int | None:
    if v is None or isinstance(v, bool):
        return None
    try:
        return max(int(v), 0)
    except (TypeError, ValueError):
        return None
