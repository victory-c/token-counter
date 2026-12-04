"""OpenCode (sst/opencode) usage from its local data dir.

OpenCode stores one JSON document per message. Current builds keep them in
``opencode.db`` (table ``message``, JSON in ``data``); older builds wrote
``storage/message/<sessionID>/<messageID>.json``. Each assistant message is one
model request and carries that request's usage in ``tokens``.

Token semantics (from OpenCode's ``getUsage``): ``tokens.input`` already
excludes cache reads and writes. Current builds also subtract reasoning from
``tokens.output`` and record ``tokens.total`` (the SDK's full count); older
builds stored the SDK's output, reasoning included. The ledger counts reasoning
inside output, so it is added back unless ``total`` shows it is already there.

Only numeric usage, model ids, session ids, the working directory and
timestamps are read. Message text lives in the ``part`` table and is never
opened.
"""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Iterator
from datetime import UTC, datetime
from pathlib import Path

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date
from ..util.hashing import event_id
from ..util.paths import resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter

_DB_KIND = "opencode_sqlite"
_JSON_KIND = "opencode_json_dir"


def _int(value) -> int:
    try:
        return max(int(value or 0), 0)
    except (TypeError, ValueError):
        return 0


def _ms(value) -> datetime | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    try:
        return datetime.fromtimestamp(value / 1000, tz=UTC)
    except (OverflowError, OSError, ValueError):
        return None


class OpenCodeAdapter(ProviderAdapter):
    id = "opencode"
    display_name = "OpenCode"

    def discover(self) -> list[DiscoveredSource]:
        roots = resolve_log_dirs(
            self.provider_config.paths,
            env_subdirs=[("XDG_DATA_HOME", "opencode")],
            fallbacks=["~/.local/share/opencode"],
        )
        sources = []
        for root in roots:
            db = root if root.suffix == ".db" else root / "opencode.db"
            sources.append(
                DiscoveredSource(provider=self.id, path=db, kind=_DB_KIND, exists=db.is_file())
            )
            if root.suffix != ".db":
                legacy = root / "storage" / "message"
                if legacy.is_dir():
                    sources.append(
                        DiscoveredSource(provider=self.id, path=legacy, kind=_JSON_KIND, exists=True)
                    )
        return sources

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        is_json = source.kind == _JSON_KIND or source.path.is_dir()
        records = self._read_json_dir(source.path) if is_json else self._read_db(source.path)
        seen: set[str] = set()
        for msg, fallback_session, fallback_dir in records:
            # Pre-SQLite builds stored the SDK's output, reasoning included.
            ev = self._to_event(msg, fallback_session, fallback_dir, source, range_, is_json)
            if ev is not None and ev.id not in seen:
                seen.add(ev.id)
                yield ev

    def _read_db(self, path: Path) -> Iterable[tuple[dict, str | None, str | None]]:
        connection: sqlite3.Connection | None = None
        try:
            connection = sqlite3.connect(f"file:{path}?mode=ro", uri=True)
            # json_extract raises "malformed JSON" on a bad row, which would
            # abort the whole query. CASE is evaluated lazily, so invalid rows
            # are skipped instead of hiding every other message.
            rows = connection.execute(
                "SELECT m.id, m.session_id, m.data, s.directory FROM message m "
                "LEFT JOIN session s ON s.id = m.session_id "
                "WHERE CASE WHEN json_valid(m.data) THEN json_extract(m.data, '$.role') END = 'assistant' "
                "ORDER BY m.time_created, m.id"
            ).fetchall()
        except sqlite3.Error:
            return []
        finally:
            if connection is not None:
                connection.close()
        out = []
        for msg_id, session_id, data, directory in rows:
            try:
                msg = json.loads(data)
            except (TypeError, json.JSONDecodeError):
                continue
            if isinstance(msg, dict):
                msg.setdefault("id", msg_id)
                out.append((msg, session_id, directory))
        return out

    def _read_json_dir(self, root: Path) -> Iterator[tuple[dict, str | None, str | None]]:
        for f in sorted(root.glob("**/*.json")):
            try:
                msg = json.loads(f.read_text(encoding="utf-8"))
            except (OSError, UnicodeDecodeError, json.JSONDecodeError):
                continue
            if isinstance(msg, dict) and msg.get("role") == "assistant":
                msg.setdefault("id", f.stem)
                yield msg, f.parent.name, None

    def _to_event(
        self,
        msg: dict,
        fallback_session: str | None,
        fallback_dir: str | None,
        source: DiscoveredSource,
        range_: DateRange,
        is_json: bool,
    ) -> UsageEvent | None:
        tokens = msg.get("tokens")
        if not isinstance(tokens, dict) or not msg.get("id"):
            return None
        cache = tokens.get("cache") if isinstance(tokens.get("cache"), dict) else {}
        input_tokens = _int(tokens.get("input"))
        output_tokens = _int(tokens.get("output"))
        reasoning = _int(tokens.get("reasoning"))
        cache_read = _int(cache.get("read"))
        cache_write = _int(cache.get("write"))
        base_total = input_tokens + output_tokens + cache_read + cache_write
        if base_total + reasoning == 0:
            return None  # errored call that never reached the model

        # Is reasoning already inside tokens.output? ``total`` decides when it is
        # present: it equals input+output+cache only if output already holds
        # reasoning. Without ``total`` we fall back on the source format: legacy
        # JSON files predate the subtraction (reasoning included), while DB rows
        # come from builds that subtract it (reasoning excluded, so add it back).
        output_has_reasoning = is_json
        reported_total = tokens.get("total")
        if isinstance(reported_total, (int, float)):
            output_has_reasoning = int(reported_total) == base_total
        if not output_has_reasoning:
            output_tokens += reasoning

        time = msg.get("time") if isinstance(msg.get("time"), dict) else {}
        ts = _ms(time.get("created"))
        if ts is None:
            return None
        tz = self.app_config.timezone
        if not range_.start <= local_date(ts, tz) <= range_.end:
            return None

        model_id = msg.get("modelID") or None
        provider_id = msg.get("providerID") or None
        path = msg.get("path") if isinstance(msg.get("path"), dict) else {}
        project, project_hash = project_identity(
            path.get("cwd") or fallback_dir, self.app_config.privacy
        )
        return UsageEvent(
            # Message ids are globally unique, so a message copied between the
            # legacy JSON store and the DB collapses to one event.
            id=event_id("opencode", str(msg["id"])),
            provider=self.id,
            tool="opencode",
            model=model_id,
            model_alias=f"{provider_id}/{model_id}" if provider_id and model_id else None,
            session_id=msg.get("sessionID") or fallback_session,
            project_path=project,
            project_hash=project_hash,
            timestamp_start=ts,
            timestamp_end=_ms(time.get("completed")),
            timezone=tz,
            input_tokens=input_tokens,
            output_tokens=output_tokens,
            cache_creation_tokens=cache_write,
            cache_read_tokens=cache_read,
            reasoning_tokens=reasoning,
            total_tokens=input_tokens + output_tokens + cache_read + cache_write,
            source_type="local_json" if is_json else "local_sqlite",
            source_path=str(source.path),
            source_parser="opencode_message",
            confidence=Confidence.EXACT_FROM_LOCAL_LOG,
        )
