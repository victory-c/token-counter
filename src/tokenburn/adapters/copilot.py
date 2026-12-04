"""GitHub Copilot Chat usage from VS Code-family chatSessions files.

Copilot Chat (in VS Code, Cursor, Antigravity, ...) persists each chat session
under ``<app>/User/workspaceStorage/<hash>/chatSessions/`` (or
``globalStorage/emptyWindowChatSessions/`` for windows with no folder). Older
builds wrote a full JSON snapshot (``*.json``); newer ones write an op-log
(``*.jsonl``) that has to be replayed:

* ``{"kind": 0, "v": state}``          initial session state
* ``{"kind": 1, "k": path, "v": x}``   set the value at ``path``
* ``{"kind": 2, "k": path, "v": [..], "i": n}``  truncate the array at
  ``path`` to ``n`` items (when ``i`` is given) and append ``v``

Only numeric usage, model ids, timestamps and ids are read from the replayed
state; prompt and response text are never copied into events.
"""

from __future__ import annotations

import json
from collections import Counter
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from urllib.parse import unquote, urlparse

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date
from ..util.hashing import event_id
from .base import DiscoveredSource, ProviderAdapter

# Every VS Code-family app keeps a `<App>/User` dir under one of these roots.
APP_SUPPORT_ROOTS = ["~/Library/Application Support", "~/.config"]


def _apply_op(state, op: dict):
    """Apply one op-log entry to ``state`` and return the new state."""
    kind, keys, value = op.get("kind"), op.get("k") or [], op.get("v")
    if kind == 0:
        return value
    if state is None or not keys or not isinstance(keys, list):
        return state
    if kind == 1:
        target = state
        for key in keys[:-1]:
            target = target[key]
        target[keys[-1]] = value
    elif kind == 2:
        target = state
        for key in keys:
            target = target[key]
        if not isinstance(target, list) or not isinstance(value or [], list):
            return state
        if op.get("i") is not None:
            del target[op["i"] :]
        target.extend(value or [])
    return state


def _replay(path: Path) -> dict | None:
    """Rebuild the final session state from a snapshot or an op-log.

    A truncated or malformed op-log line (e.g. a file still being written, or
    a patch whose path no longer exists) is skipped; the state built from the
    other lines is kept rather than discarding the whole session.
    """
    state = None
    try:
        if path.suffix == ".json":
            state = json.loads(path.read_text(encoding="utf-8"))
            return state if isinstance(state, dict) else None
        with path.open("r", encoding="utf-8") as fh:
            for line in fh:
                if not line.strip():
                    continue
                try:
                    op = json.loads(line)
                    if isinstance(op, dict):
                        state = _apply_op(state, op)
                except (ValueError, KeyError, IndexError, TypeError, AttributeError):
                    continue
    except (OSError, ValueError):
        # ValueError covers UnicodeDecodeError mid-file; keep what was built.
        pass
    return state if isinstance(state, dict) else None


def _workspace_folder(session_file: Path) -> str | None:
    """The local folder a workspaceStorage entry belongs to, from workspace.json."""
    ws = session_file.parent.parent / "workspace.json"
    try:
        uri = json.loads(ws.read_text(encoding="utf-8")).get("folder")
    except (OSError, ValueError, AttributeError):
        return None
    if isinstance(uri, str) and uri.startswith("file://"):
        return unquote(urlparse(uri).path)
    return None


def _ms(value) -> datetime | None:
    if not isinstance(value, (int, float)) or value <= 0:
        return None
    return datetime.fromtimestamp(value / 1000, tz=UTC)


def _int(value) -> int | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    return int(value)


def _dict(value) -> dict:
    return value if isinstance(value, dict) else {}


def _list(value) -> list:
    return value if isinstance(value, list) else []


def _str(value) -> str | None:
    return value if isinstance(value, str) and value else None


def _first(*values):
    """The first value that is not None (a present-but-null key counts as absent)."""
    return next((v for v in values if v is not None), None)


def _session_files(user_dir: Path) -> list[Path]:
    dirs = [
        *user_dir.glob("workspaceStorage/*/chatSessions"),
        user_dir / "globalStorage/emptyWindowChatSessions",
    ]
    files = [f for d in dirs for f in d.glob("*.json*") if f.suffix in {".json", ".jsonl"}]
    # Live op-logs first, so a stale legacy snapshot of the same session never
    # wins the per-request dedupe in parse().
    return sorted(files, key=lambda f: (f.suffix != ".jsonl", str(f)))


class CopilotAdapter(ProviderAdapter):
    id = "copilot"
    display_name = "GitHub Copilot"

    def discover(self) -> list[DiscoveredSource]:
        if self.provider_config.paths:
            user_dirs = [Path(p).expanduser() for p in self.provider_config.paths]
        else:
            user_dirs = sorted(
                d for root in APP_SUPPORT_ROOTS for d in Path(root).expanduser().glob("*/User")
            )
        return [
            DiscoveredSource(
                provider=self.id,
                path=d,
                kind="vscode_chat_sessions",
                exists=bool(_session_files(d)),
            )
            for d in user_dirs
            if d.is_dir()
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        seen: set[str] = set()
        for path in _session_files(source.path):
            state = _replay(path)
            if state is None:
                continue
            for ev in self._session_events(path, state, range_):
                if ev.id not in seen:
                    seen.add(ev.id)
                    yield ev

    def _session_events(self, path: Path, state: dict, range_: DateRange) -> Iterator[UsageEvent]:
        tz = self.app_config.timezone
        session_id = _str(state.get("sessionId")) or path.stem
        project, project_hash = project_identity(_workspace_folder(path), self.app_config.privacy)

        for index, req in enumerate(_list(state.get("requests"))):
            if not isinstance(req, dict):
                continue
            ts = _ms(req.get("timestamp"))
            if ts is None or not (range_.start <= local_date(ts, tz) <= range_.end):
                continue
            meta = _dict(_dict(req.get("result")).get("metadata"))
            rounds = [r for r in _list(meta.get("toolCallRounds")) if isinstance(r, dict)]

            # completionTokens is cumulative across all tool-call rounds of the
            # request. promptTokens, however, is only the context size of the
            # LAST round (each round re-sends the growing context), so the input
            # recorded here is a lower bound on what was actually processed; the
            # event is therefore marked as estimated. No cache split is
            # recorded, so cache fields stay unknown.
            #
            # metadata.outputTokens is only the LAST round's output (unlike the
            # cumulative top-level completionTokens), so the fallback undercounts
            # multi-round requests; it is used only for older builds that lack
            # completionTokens.
            input_tokens = _int(_first(req.get("promptTokens"), meta.get("promptTokens")))
            output_tokens = _int(_first(req.get("completionTokens"), meta.get("outputTokens")))
            if input_tokens is None and output_tokens is None:
                continue
            thinking = [
                t for r in rounds if (t := _int(_dict(r.get("thinking")).get("tokens"))) is not None
            ]
            reasoning = sum(thinking) if thinking else None

            # Requests made through a router label like "copilot/auto" record the
            # real model on each tool-call round.
            alias = _str(req.get("modelId"))
            model = alias
            if not alias or alias.startswith("copilot/"):
                round_models = Counter(m for r in rounds if (m := _str(r.get("modelId"))))
                model = (
                    round_models.most_common(1)[0][0]
                    if round_models
                    else _str(meta.get("resolvedModel")) or alias
                )

            request_key = _str(req.get("requestId")) or str(index)
            yield UsageEvent(
                id=event_id("copilot", str(session_id), str(request_key)),
                provider=self.id,
                tool="copilot_chat",
                model=model,
                model_alias=alias if alias != model else None,
                session_id=str(session_id),
                project_path=project,
                project_hash=project_hash,
                timestamp_start=ts,
                timestamp_end=_ms(req.get("responseTimestamp")),
                timezone=tz,
                input_tokens=input_tokens,
                output_tokens=output_tokens,
                reasoning_tokens=reasoning,
                total_tokens=(input_tokens or 0) + (output_tokens or 0),
                request_count=max(len(rounds), 1),
                source_type="local_jsonl" if path.suffix == ".jsonl" else "local_json",
                source_path=str(path),
                source_parser="copilot_chat_sessions",
                confidence=Confidence.ESTIMATED_FROM_SESSION_SUMMARY,
            )
