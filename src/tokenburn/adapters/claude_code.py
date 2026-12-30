from __future__ import annotations

import json
import os
import shutil
import subprocess
from collections.abc import Iterator
from datetime import datetime
from pathlib import Path
from typing import Any

from rich.console import Console
from rich.table import Table

from ..models import Confidence, DateRange, UsageEvent
from ..privacy import project_identity
from ..util.dates import local_date, parse_iso
from ..util.hashing import event_id
from ..util.paths import decode_claude_project_dir, resolve_log_dirs
from .base import DiscoveredSource, ProviderAdapter

# The Claude desktop app's Cowork / local agent mode runs Claude Code with a
# private config dir per session, so its transcripts land in
# <root>/<account>/<org>/local_<id>/.claude/projects/<slug>/*.jsonl instead of
# ~/.claude/projects. Each session also has an audit.jsonl beside .claude/; it
# repeats the same messages with streaming-snapshot output counts, so only the
# transcripts under .claude/projects are read.
COWORK_KIND = "cowork_sessions_dir"
COWORK_DIR_NAME = "local-agent-mode-sessions"
COWORK_FALLBACK = f"~/Library/Application Support/Claude/{COWORK_DIR_NAME}"
# Overrides the probed Cowork root; set it empty (or to off/0/false/no) to turn
# the extra source off without disabling claude_code.
COWORK_ENV = "TOKENBURN_CLAUDE_COWORK_DIR"
# Beside the Cowork root, the desktop app keeps one small record per Claude Code
# session at <account>/<org>/local_<id>.json. Only its session id is read.
DESKTOP_SESSIONS_DIR = "claude-code-sessions"


class ClaudeCodeAdapter(ProviderAdapter):
    id = "claude_code"
    display_name = "Claude Code"

    def discover(self) -> list[DiscoveredSource]:
        # Probe a custom CLAUDE_CONFIG_DIR, then the default and XDG locations,
        # so a clone finds logs regardless of how the CLI was set up.
        candidates = resolve_log_dirs(
            self.provider_config.paths,
            env_subdirs=[("CLAUDE_CONFIG_DIR", "projects")],
            fallbacks=["~/.claude/projects", "~/.config/claude/projects"],
        )
        existing = [p for p in candidates if p.exists() and p.is_dir()]
        # Keep all that exist; if none do, surface the canonical default so the
        # user can see where we looked.
        chosen = existing or candidates[:1]
        # Cowork sessions are an extra source. A configured path named
        # local-agent-mode-sessions is used as one; otherwise the desktop app's
        # location (or $TOKENBURN_CLAUDE_COWORK_DIR) is added when it exists.
        cowork_dirs = [p for p in chosen if p.name == COWORK_DIR_NAME]
        if not cowork_dirs:
            cowork = _cowork_root()
            if cowork is not None and cowork.is_dir() and cowork not in chosen:
                chosen.append(cowork)
                cowork_dirs.append(cowork)
        return [
            DiscoveredSource(
                provider=self.id,
                path=p,
                kind=COWORK_KIND if p in cowork_dirs else "local_jsonl_dir",
                exists=p.exists() and p.is_dir(),
            )
            for p in chosen
        ]

    def parse(self, source: DiscoveredSource, range_: DateRange) -> Iterator[UsageEvent]:
        if not source.exists:
            return
        tz = self.app_config.timezone
        privacy = self.app_config.privacy
        is_cowork = source.kind == COWORK_KIND
        roots = _cowork_project_dirs(source.path) if is_cowork else [source.path]
        desktop = {} if is_cowork else _desktop_session_orgs()
        for root in roots:
            accounts = _Accounts(root, desktop, _cowork_org(root, source.path) if is_cowork else None)
            for jsonl_path in sorted(root.glob("**/*.jsonl")):
                project_path = self._project_from_filename(jsonl_path, root)
                yield from self._parse_file(
                    jsonl_path, project_path, range_, tz, privacy, accounts
                )

    def _project_from_filename(self, jsonl_path: Path, root: Path) -> str:
        try:
            rel = jsonl_path.relative_to(root)
            top = rel.parts[0]
        except ValueError:
            top = jsonl_path.parent.name
        return decode_claude_project_dir(top)

    def _parse_file(
        self,
        path: Path,
        project_path_fallback: str,
        range_: DateRange,
        tz: str,
        privacy: Any,
        accounts: _Accounts,
    ) -> Iterator[UsageEvent]:
        with path.open("r", encoding="utf-8", errors="replace") as fh:
            for line in fh:
                line = line.strip()
                if not line:
                    continue
                try:
                    rec = json.loads(line)
                except json.JSONDecodeError:
                    continue
                if rec.get("type") != "assistant":
                    continue
                if rec.get("isApiErrorMessage"):
                    continue
                msg = rec.get("message") or {}
                model = msg.get("model")
                if not model or model == "<synthetic>":
                    continue
                usage = msg.get("usage") or {}
                ts_raw = rec.get("timestamp")
                if not ts_raw:
                    continue
                ts = parse_iso(ts_raw)
                if local_date(ts, tz) < range_.start or local_date(ts, tz) > range_.end:
                    continue
                msg_id = msg.get("id") or rec.get("uuid")
                if not msg_id:
                    continue

                cwd = rec.get("cwd") or project_path_fallback
                project_path, project_hash = project_identity(cwd, privacy)

                input_tokens = int(usage.get("input_tokens") or 0)
                output_tokens = int(usage.get("output_tokens") or 0)
                cache_creation = int(usage.get("cache_creation_input_tokens") or 0)
                cache_read = int(usage.get("cache_read_input_tokens") or 0)
                total = input_tokens + output_tokens + cache_creation + cache_read

                yield UsageEvent(
                    id=event_id("claude_code", msg_id),
                    provider=self.id,
                    tool="claude_code",
                    account_id=accounts.lookup(path, rec.get("sessionId"), ts),
                    model=model,
                    session_id=rec.get("sessionId"),
                    conversation_id=rec.get("sessionId"),
                    project_path=project_path,
                    project_hash=project_hash,
                    repo_name=rec.get("gitBranch"),
                    timestamp_start=ts,
                    timezone=tz,
                    input_tokens=input_tokens,
                    output_tokens=output_tokens,
                    cache_creation_tokens=cache_creation,
                    cache_read_tokens=cache_read,
                    total_tokens=total,
                    source_type="local_jsonl",
                    source_path=str(path),
                    source_parser="claude_native_jsonl",
                    confidence=Confidence.EXACT_FROM_LOCAL_LOG,
                )


class _Accounts:
    """Which organization a request ran under, or None when no log says.

    Claude Code writes a `session-owner` line when a session starts under a login
    and again when another login resumes it, so each one applies from there on.
    Requests before the first such line fall back to the desktop app's record.
    """

    def __init__(self, root: Path, desktop: dict[str, str], fixed: str | None = None) -> None:
        self.root = root
        self.desktop = desktop
        self.fixed = fixed
        self._owners: dict[Path, list[tuple[datetime | None, str]]] = {}

    def lookup(self, path: Path, session_id: str | None, ts: datetime) -> str | None:
        if self.fixed or not session_id:
            return self.fixed
        # Subagent transcripts sit below the session's own file, which has the owner.
        main = self.root / path.relative_to(self.root).parts[0] / f"{session_id}.jsonl"
        if main not in self._owners:
            self._owners[main] = _session_owners(main)
        org = self.desktop.get(session_id)
        for since, owner in self._owners[main]:
            if since is None or since < ts:
                org = owner
        return org


def _session_owners(path: Path) -> list[tuple[datetime | None, str]]:
    """(time of the last record before it, organization) per session-owner line."""
    owners: list[tuple[datetime | None, str]] = []
    try:
        lines = path.read_bytes().splitlines()
    except OSError:
        return owners
    for i, line in enumerate(lines):
        if b'"session-owner"' not in line:
            continue
        rec = _loads(line)
        if rec.get("type") != "session-owner" or not rec.get("organizationUuid"):
            continue
        # The line has no timestamp of its own.
        since = next(
            (parse_iso(ts) for prev in reversed(lines[:i]) if (ts := _loads(prev).get("timestamp"))),
            None,
        )
        owners.append((since, rec["organizationUuid"]))
    return owners


def _loads(line: bytes) -> dict:
    try:
        rec = json.loads(line)
    except ValueError:
        return {}
    return rec if isinstance(rec, dict) else {}


def _desktop_session_orgs() -> dict[str, str]:
    """Claude Code session id -> organization, from the desktop app's records."""
    cowork = _cowork_root()
    if cowork is None:
        return {}
    orgs = {}
    for record in (cowork.parent / DESKTOP_SESSIONS_DIR).glob("*/*/local_*.json"):
        try:
            session_id = _loads(record.read_bytes()).get("cliSessionId")
        except OSError:
            continue
        if session_id:
            orgs[session_id] = record.parent.name
    return orgs


def _cowork_org(projects_dir: Path, root: Path) -> str | None:
    """The <org> of <root>/<account>/<org>/local_<id>/.claude/projects."""
    parts = projects_dir.relative_to(root).parts
    return parts[1] if len(parts) == 5 else None


def _cowork_root() -> Path | None:
    raw = os.environ.get(COWORK_ENV)
    if raw is None:
        raw = COWORK_FALLBACK
    elif raw.strip().lower() in {"", "0", "off", "false", "no"}:
        return None
    return Path(raw).expanduser()


def _cowork_project_dirs(root: Path) -> list[Path]:
    """Every <session>/.claude/projects dir under a Cowork sessions root."""
    found = []
    for dirpath, dirnames, _ in os.walk(root):
        if Path(dirpath).name == ".claude" and "projects" in dirnames:
            found.append(Path(dirpath) / "projects")
            dirnames.clear()  # nothing else of interest inside .claude
    return sorted(found)


def reconcile_with_ccusage(db, range_: DateRange, console: Console) -> None:
    """Compare summed native totals against `ccusage daily --json`. Prints a table."""
    binary = shutil.which("ccusage") or (
        shutil.which("npx") and "npx ccusage"
    )
    if not binary:
        console.print("[yellow]ccusage not found on PATH — skipping reconciliation.[/yellow]")
        return

    cmd = (
        ["ccusage", "daily", "--json", "--since", range_.start.strftime("%Y%m%d"), "--until", range_.end.strftime("%Y%m%d")]
        if shutil.which("ccusage")
        else ["npx", "ccusage", "daily", "--json", "--since", range_.start.strftime("%Y%m%d"), "--until", range_.end.strftime("%Y%m%d")]
    )
    try:
        result = subprocess.run(cmd, capture_output=True, text=True, timeout=120, check=False)
    except (OSError, subprocess.TimeoutExpired) as exc:
        console.print(f"[red]Failed to run ccusage:[/red] {exc}")
        return
    if result.returncode != 0:
        console.print(f"[red]ccusage exited {result.returncode}[/red]\n{result.stderr}")
        return

    try:
        data = json.loads(result.stdout)
    except json.JSONDecodeError:
        console.print("[red]Could not parse ccusage JSON output.[/red]")
        return

    cc_total = 0
    for day in data.get("daily", []):
        cc_total += int(day.get("inputTokens", 0))
        cc_total += int(day.get("outputTokens", 0))
        cc_total += int(day.get("cacheCreationTokens", 0))
        cc_total += int(day.get("cacheReadTokens", 0))

    rows = list(
        db.query(
            """
            SELECT
              COALESCE(SUM(input_tokens),0)
              + COALESCE(SUM(output_tokens),0)
              + COALESCE(SUM(cache_creation_tokens),0)
              + COALESCE(SUM(cache_read_tokens),0) AS native_total
            FROM usage_events
            WHERE provider = 'claude_code'
              AND local_date BETWEEN :s AND :e
            """,
            {"s": range_.start.isoformat(), "e": range_.end.isoformat()},
        )
    )
    native = int(rows[0]["native_total"]) if rows else 0
    delta_pct = 0.0 if cc_total == 0 else abs(native - cc_total) / cc_total * 100

    table = Table(title="Claude Code reconciliation")
    table.add_column("Source")
    table.add_column("Total tokens", justify="right")
    table.add_row("native parser", f"{native:,}")
    table.add_row("ccusage", f"{cc_total:,}")
    table.add_row("delta", f"{delta_pct:.2f}%")
    console.print(table)
    if delta_pct > 5:
        console.print("[yellow]Warning: delta > 5% — investigate.[/yellow]")
