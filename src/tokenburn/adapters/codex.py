from __future__ import annotations

import io
import json
import logging
import shutil
import subprocess
import uuid
from collections.abc import Iterator
from contextlib import contextmanager
from datetime import datetime
from pathlib import Path

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date, parse_iso
from ..util.hashing import event_id
from ..util.paths import resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter

try:  # optional; the zstd CLI is the fallback
    import zstandard
except ImportError:  # pragma: no cover - depends on the environment
    zstandard = None

log = logging.getLogger(__name__)

_USAGE_FIELDS = (
    "input_tokens",
    "cached_input_tokens",
    "output_tokens",
    "reasoning_output_tokens",
    "total_tokens",
)


def _usage_counts(raw: dict) -> dict[str, int]:
    return {field: int(raw.get(field, 0) or 0) for field in _USAGE_FIELDS}


def _record_model(payload: dict) -> str | None:
    """Any model id this record advertises, wherever Codex happened to put it."""
    if not isinstance(payload, dict):
        return None
    paths = (
        ("model",),
        ("thread_settings", "model"),
        ("state", "model"),
        ("collaboration_mode", "settings", "model"),
        ("thread_settings", "collaboration_mode", "settings", "model"),
    )
    for keys in paths:
        value = payload
        for key in keys:
            if not isinstance(value, dict):
                break
            value = value.get(key)
        else:
            if isinstance(value, str) and value.strip():
                return value.strip()
    return None


def _uuid7_ms(value: object) -> int | None:
    """Creation time (Unix ms) encoded in a UUIDv7, else None."""
    if not isinstance(value, str):
        return None
    try:
        parsed = uuid.UUID(value)
    except ValueError:
        return None
    if parsed.version != 7:
        return None
    return parsed.int >> 80


def _is_child_thread(meta: dict) -> bool:
    """Whether a rollout belongs to a thread spawned from another one.

    Such a rollout opens with history it inherited: a fork replays the parent
    thread's turns (token_count reports included, timestamps rewritten to the
    fork time) and a subagent may start from a compacted copy of its parent's
    context, again with the parent's last token_count. Those requests were
    already counted in the parent's rollout. The replay ends at the thread's
    first own turn: the first task_started/turn_context whose turn_id, a
    UUIDv7, was minted no earlier than the thread itself. Inherited turns all
    started before the fork. Turn ids that are not UUIDv7 (Codex writes
    placeholders such as "rollout-2" for some replayed turns) decide nothing.

    session_meta.subagent_history_start_ordinal is not used: older forks do
    not write it, and in compressed rollouts it often points past the
    thread's own work because the records were renumbered.
    """
    if meta.get("forked_from_id") or meta.get("parent_thread_id"):
        return True
    if meta.get("subagent_history_start_ordinal") is not None:
        return True
    source = meta.get("source")
    return isinstance(source, dict) and "subagent" in source


def _thread_created_ms(meta: dict) -> int | None:
    """When the thread was created: its UUIDv7 id, else session_meta's time.

    The id is preferred: session_meta.timestamp can lag it by seconds, and a
    parent turn started in that gap would otherwise count as the child's own.
    """
    created = _uuid7_ms(meta.get("id"))
    if created is not None:
        return created
    raw = meta.get("timestamp")
    if isinstance(raw, str) and raw:
        try:
            return int(parse_iso(raw).timestamp() * 1000)
        except ValueError:
            return None
    return None


def _zstd_available() -> bool:
    return zstandard is not None or shutil.which("zstd") is not None


def _read_errors() -> tuple[type[Exception], ...]:
    """Errors that mean "this rollout is unreadable", not "the scan is broken"."""
    if zstandard is not None:
        return (OSError, zstandard.ZstdError)
    return (OSError,)


@contextmanager
def _open_rollout(path: Path) -> Iterator[io.TextIOBase]:
    """Open a rollout as text, transparently decompressing ``.zst`` files.

    Codex compresses finished rollouts (and moves some to archived_sessions/).
    Uses the ``zstandard`` module when importable, else streams ``zstd -dc``.
    """
    if path.suffix != ".zst":
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            yield fh
        return
    if zstandard is not None:
        with path.open("rb") as raw:
            reader = zstandard.ZstdDecompressor().stream_reader(raw)
            yield io.TextIOWrapper(reader, encoding="utf-8", errors="replace")
        return
    binary = shutil.which("zstd")
    if binary is None:
        raise OSError("no zstd decoder available")
    proc = subprocess.Popen(
        [binary, "-dc", "--", str(path)],
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    stream = io.TextIOWrapper(proc.stdout, encoding="utf-8", errors="replace")
    finished = False
    try:
        yield stream
        # A truncated or corrupt file still streams what it can, so only the
        # exit status tells it apart. Readers that stop early (the prescan)
        # are not at EOF and get zstd killed; its exit status means nothing.
        finished = stream.read(1) == ""
    finally:
        if not finished and proc.poll() is None:
            proc.kill()
        proc.wait()
        stream.close()
    if finished and proc.returncode != 0:
        raise OSError(f"zstd exited with status {proc.returncode}")


def codex_event_id(
    session_id: str,
    timestamp: datetime,
    cache_read_tokens: int,
    output_tokens: int,
    reasoning_tokens: int,
    total_tokens: int,
) -> str:
    """Id of one Codex request, from what the request *is*, not where it sits.

    Codex rewrites rollouts when it compresses them to ``.jsonl.zst`` or
    archives them, dropping non-usage records, so line numbers shift (on real
    data about half the already-ingested requests moved). Keying on session,
    time and the request's usage keeps an id stable across plain, compressed
    and archived copies. Uncached input is left out: it is implied by the
    other counts, and older ledger rows stored it with cached input included,
    so leaving it out lets ids of existing rows be recomputed from the DB.
    """
    counts = (cache_read_tokens, output_tokens, reasoning_tokens, total_tokens)
    return event_id("codex", session_id, timestamp.isoformat(), *map(str, counts))


def _prescan_context(path: Path) -> tuple[str | None, str | None]:
    """Find the thread's model and cwd before attributing any usage.

    `turn_context` is written when a turn *starts*, but a thread forked into a
    subagent resumes its parent's context and reports usage long before that —
    in real logs the first turn_context lands on line 384 of 501 while
    token_count events begin on line 5. Streaming state forward therefore
    leaves everything up to that point with no model and no project, which
    grouped 42.6M tokens as "(unknown)" and priced them at $0.

    Resolve the first available context up front (session_meta holds cwd;
    the model may only appear in a mid-file event_msg's thread_settings).
    The main loop then applies metadata updates in order, including model
    switches advertised outside turn_context.
    """
    model: str | None = None
    cwd: str | None = None
    try:
        with _open_rollout(path) as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                payload = rec.get("payload") or {}
                if model is None:
                    model = _record_model(payload)
                if cwd is None and isinstance(payload, dict):
                    value = payload.get("cwd")
                    if isinstance(value, str) and value.strip():
                        cwd = value.strip()
                if model and cwd:
                    break
    except _read_errors():
        return None, None
    return model, cwd


class CodexAdapter(ProviderAdapter):
    id = "codex"
    display_name = "OpenAI Codex CLI"

    def discover(self) -> list[DiscoveredSource]:
        # Honour an explicit config; otherwise probe CODEX_HOME, then the
        # default and XDG-style locations.
        candidates = resolve_log_dirs(
            self.provider_config.paths,
            env_subdirs=[("CODEX_HOME", "sessions")],
            fallbacks=["~/.codex/sessions", "~/.config/codex/sessions"],
        )
        existing = [p for p in candidates if p.exists() and p.is_dir()]
        chosen = existing or candidates[:1]
        return [
            DiscoveredSource(
                provider=self.id,
                path=p,
                kind="local_rollout_dir",
                exists=p.exists() and p.is_dir(),
            )
            for p in chosen
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        for _session_id, events, _complete in self.parse_sessions(source, range_):
            yield from events

    def parse_sessions(
        self, source: DiscoveredSource, range_: DateRange
    ) -> Iterator[tuple[str, list[UsageEvent], bool]]:
        """Parse rollouts one session at a time: ``(session_id, events, complete)``.

        ``complete`` is True only when every copy of the session's rollout was
        read to the end; a copy that could not be decompressed or read leaves
        it False, since requests only that copy held are then missing.
        """
        if not source.exists:
            return
        tz = self.app_config.timezone
        privacy = self.app_config.privacy

        # One rollout can exist as .jsonl and .jsonl.zst, in sessions/ or the
        # sibling archived_sessions/. Read every copy, plain first, and yield
        # each request once: ids collapse across copies (see codex_event_id),
        # so a request found in only one copy is still counted.
        roots = [source.path]
        if source.path.name == "sessions":
            roots.append(source.path.parent / "archived_sessions")
        copies: dict[str, list[Path]] = {}
        for root in roots:
            for path in sorted(root.glob("**/rollout-*.jsonl*")):
                if path.suffix not in (".jsonl", ".zst") or not path.is_file():
                    continue
                session_id = path.name.removesuffix(".zst").removesuffix(".jsonl")
                copies.setdefault(session_id, []).append(path)

        can_decompress = _zstd_available()
        skipped = 0
        for session_id, paths in sorted(copies.items()):
            seen: set[str] = set()
            events: list[UsageEvent] = []
            complete = True
            for path in sorted(paths, key=lambda p: p.suffix == ".zst"):
                if path.suffix == ".zst" and not can_decompress:
                    skipped += 1
                    complete = False
                    continue
                try:
                    for event in self._parse_file(path, session_id, range_, tz, privacy):
                        if event.id not in seen:
                            seen.add(event.id)
                            events.append(event)
                except _read_errors() as exc:
                    complete = False
                    log.warning("codex: could not read %s: %s", path.name, exc)
            yield session_id, events, complete
        if skipped:
            log.warning(
                "codex: skipped %d compressed rollout(s); install zstd or the "
                "zstandard package to read them",
                skipped,
            )

    def _parse_file(
        self, path: Path, session_id: str, range_: DateRange, tz: str, privacy
    ) -> Iterator[UsageEvent]:
        # Resolve the thread's model/cwd up front; usage can be reported long
        # before the record that declares them. See _prescan_context.
        current_model, current_cwd = _prescan_context(path)
        prev_usage = {field: 0 for field in _USAGE_FIELDS}
        prev_cumulative: dict | None = None
        seen_meta = False
        inherited = False
        created_ms = 0
        plan_type: str | None = None
        with _open_rollout(path) as fh:
            for raw_line in fh:
                line = raw_line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if not isinstance(rec, dict):
                    continue
                rtype = rec.get("type")
                payload = rec.get("payload") or {}
                if not isinstance(payload, dict):
                    continue

                # Metadata can announce a model change without turn_context.
                # Apply it before attributing this record's usage and keep it
                # for subsequent records; the prescan only seeds early usage.
                current_model = _record_model(payload) or current_model
                cwd = payload.get("cwd")
                if isinstance(cwd, str) and cwd.strip():
                    current_cwd = cwd.strip()

                # A rollout can open with history inherited from another thread
                # (see _is_child_thread). Only the thread's own turns count.
                if rtype == "session_meta" and not seen_meta:
                    seen_meta = True
                    if _is_child_thread(payload):
                        created_ms = _thread_created_ms(payload)
                        inherited = created_ms is not None
                elif inherited and (
                    rtype == "turn_context"
                    or (rtype == "event_msg" and payload.get("type") == "task_started")
                ):
                    turn_ms = _uuid7_ms(payload.get("turn_id"))
                    if turn_ms is not None and turn_ms >= created_ms:
                        inherited = False

                if rtype != "event_msg":
                    continue
                if payload.get("type") != "token_count":
                    continue
                # Codex logs name the ChatGPT plan, not the account. Some reports
                # leave it out; those belong to the plan last seen in the thread.
                limits = payload.get("rate_limits")
                if isinstance(limits, dict) and isinstance(limits.get("plan_type"), str):
                    plan_type = limits["plan_type"]
                info = payload.get("info") or {}
                last = info.get("last_token_usage")
                cumulative = info.get("total_token_usage") or {}
                cumulative_usage = _usage_counts(cumulative)
                # Codex often re-emits the previous token_count verbatim (same
                # last *and* cumulative usage). An unchanged cumulative means no
                # new request happened, so counting it would double count.
                if cumulative:
                    if cumulative_usage == prev_cumulative:
                        continue
                    prev_cumulative = cumulative_usage

                if last:
                    delta = last
                    confidence = Confidence.EXACT_FROM_LOCAL_LOG
                else:
                    baseline = prev_usage
                    if cumulative_usage["total_tokens"] < prev_usage["total_tokens"]:
                        baseline = {field: 0 for field in _USAGE_FIELDS}
                    delta = {
                        field: max(cumulative_usage[field] - baseline[field], 0)
                        for field in _USAGE_FIELDS
                    }
                    confidence = Confidence.ESTIMATED_FROM_SESSION_SUMMARY

                if cumulative:
                    prev_usage = cumulative_usage
                elif last:
                    last_usage = _usage_counts(last)
                    prev_usage = {
                        field: prev_usage[field] + last_usage[field]
                        for field in _USAGE_FIELDS
                    }

                if inherited:
                    continue
                ts_raw = rec.get("timestamp")
                if not ts_raw:
                    continue
                ts = parse_iso(ts_raw)
                if local_date(ts, tz) < range_.start or local_date(ts, tz) > range_.end:
                    continue

                prompt_tokens = int(delta.get("input_tokens", 0))
                cached = int(delta.get("cached_input_tokens", 0))
                output_tokens = int(delta.get("output_tokens", 0))
                reasoning = int(delta.get("reasoning_output_tokens", 0))
                total = int(delta.get("total_tokens", prompt_tokens + output_tokens))
                # Codex's input_tokens *includes* cached_input_tokens (OpenAI
                # convention; total == input + output). UsageEvent.input_tokens
                # is the uncached part, as for Claude, so storing the raw value
                # billed every cached token at the input rate and again at the
                # cache-read rate (~6x on real, mostly-cached rollouts).
                input_tokens = max(prompt_tokens - cached, 0)

                project, project_hash = project_identity(current_cwd, privacy)

                yield UsageEvent(
                    id=codex_event_id(session_id, ts, cached, output_tokens, reasoning, total),
                    provider=self.id,
                    tool="codex_cli",
                    account_id=f"chatgpt:{plan_type}" if plan_type else None,
                    model=current_model,
                    session_id=session_id,
                    project_path=project,
                    project_hash=project_hash,
                    timestamp_start=ts,
                    timezone=tz,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_read_tokens=cached,
                    reasoning_tokens=reasoning,
                    total_tokens=total,
                    source_type="local_jsonl",
                    source_path=str(path),
                    source_parser="codex_native_jsonl",
                    confidence=confidence,
                )
