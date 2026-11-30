"""Cross-device Codex usage via the Codex CLI app-server.

Local rollout logs only ever see the machine they were written on. Codex's
own `/usage` command, by contrast, reports account-wide totals aggregated
server-side across every device and platform (local CLI, Codex Cloud, web).

That command is backed by the app-server JSON-RPC method `account/usage/read`
(plus `account/rateLimits/read`). We drive the same interface here. The
app-server authenticates itself from the user's existing Codex login, so this
module never reads, stores, or transmits any credential — it only spawns
`codex app-server` and speaks JSON-RPC over its stdio.

The account endpoint is deliberately coarse: a single token total per day plus
some lifetime/streak stats, with no model, token-type, cost, or project
breakdown. It therefore cannot feed the per-model cost report; it is used only
as a coverage layer that shows how much usage happened off this machine.
"""

from __future__ import annotations

import json
import shutil
import subprocess
import threading
from dataclasses import dataclass, field
from datetime import date

DEFAULT_BINARY = "codex"
DEFAULT_TIMEOUT_SEC = 30.0

# JSON-RPC ids for the two read-only calls we issue after initialization.
_USAGE_ID = 2
_RATE_LIMIT_ID = 3

MethodCall = tuple[int, str, dict]


class CodexAppServerError(RuntimeError):
    """The Codex app-server could not be reached or returned an error."""


class CodexNotInstalledError(CodexAppServerError):
    """The `codex` binary is not on PATH."""


class CodexNotAuthenticatedError(CodexAppServerError):
    """Codex is installed but no account is logged in."""


@dataclass(frozen=True)
class DailyBucket:
    start_date: date
    tokens: int


@dataclass(frozen=True)
class AccountUsage:
    lifetime_tokens: int | None
    peak_daily_tokens: int | None
    current_streak_days: int | None
    longest_streak_days: int | None
    longest_running_turn_sec: int | None
    daily_buckets: list[DailyBucket] = field(default_factory=list)

    def tokens_in_range(self, start: date, end: date) -> int:
        return sum(b.tokens for b in self.daily_buckets if start <= b.start_date <= end)


@dataclass(frozen=True)
class RateLimitStatus:
    used_percent: float | None
    window_duration_mins: int | None
    resets_at: int | None
    plan_type: str | None
    credit_balance: str | None
    has_credits: bool
    spend_control_reached: bool


@dataclass(frozen=True)
class CodexAccountSnapshot:
    usage: AccountUsage
    rate_limit: RateLimitStatus | None


@dataclass(frozen=True)
class CoverageReport:
    account_tokens: int
    local_tokens: int
    # Usage the account attributes to the window that never reached this
    # machine's logs. Clamped at zero: local can momentarily exceed the account
    # figure near day boundaries because the two are bucketed in different
    # timezones (see coverage_for_range).
    off_device_tokens: int
    local_pct: float
    off_device_pct: float
    # False when the account returned no daily buckets overlapping the range,
    # so account_tokens is 0 and no meaningful comparison is possible.
    account_has_data: bool


def _parse_iso_date(value: str) -> date | None:
    try:
        return date.fromisoformat(value[:10])
    except (ValueError, TypeError):
        return None


def _as_int(value: object) -> int | None:
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        return value
    try:
        return int(value)  # type: ignore[arg-type]
    except (ValueError, TypeError):
        return None


def parse_usage_result(result: dict) -> AccountUsage:
    """Map a GetAccountTokenUsageResponse payload to AccountUsage."""
    summary = result.get("summary") or {}
    buckets: list[DailyBucket] = []
    for raw in result.get("dailyUsageBuckets") or []:
        d = _parse_iso_date(str(raw.get("startDate", "")))
        tokens = _as_int(raw.get("tokens"))
        if d is not None and tokens is not None:
            buckets.append(DailyBucket(start_date=d, tokens=tokens))
    buckets.sort(key=lambda b: b.start_date)
    return AccountUsage(
        lifetime_tokens=_as_int(summary.get("lifetimeTokens")),
        peak_daily_tokens=_as_int(summary.get("peakDailyTokens")),
        current_streak_days=_as_int(summary.get("currentStreakDays")),
        longest_streak_days=_as_int(summary.get("longestStreakDays")),
        longest_running_turn_sec=_as_int(summary.get("longestRunningTurnSec")),
        daily_buckets=buckets,
    )


def parse_rate_limit_result(result: dict) -> RateLimitStatus | None:
    """Map a GetAccountRateLimitsResponse payload to RateLimitStatus."""
    limits = result.get("rateLimits") or {}
    if not limits:
        return None
    primary = limits.get("primary") or {}
    credits = limits.get("credits") or {}
    return RateLimitStatus(
        used_percent=_as_int(primary.get("usedPercent")),
        window_duration_mins=_as_int(primary.get("windowDurationMins")),
        resets_at=_as_int(primary.get("resetsAt")),
        plan_type=limits.get("planType"),
        credit_balance=credits.get("balance"),
        has_credits=bool(credits.get("hasCredits")),
        spend_control_reached=bool(limits.get("spendControlReached")),
    )


def _classify_error(error: dict) -> CodexAppServerError:
    message = str(error.get("message", "")).lower()
    if any(word in message for word in ("auth", "login", "unauthor", "401", "logged in")):
        return CodexNotAuthenticatedError(
            "Codex is not logged in — run `codex login`, then retry."
        )
    return CodexAppServerError(f"app-server error: {error.get('message', error)}")


def coverage_for_range(
    usage: AccountUsage, local_tokens: int, start: date, end: date
) -> CoverageReport:
    account = usage.tokens_in_range(start, end)
    has_data = any(start <= b.start_date <= end for b in usage.daily_buckets)
    off_device = max(account - local_tokens, 0)
    local_pct = 0.0 if account == 0 else min(local_tokens / account * 100, 100.0)
    off_pct = 0.0 if account == 0 else off_device / account * 100
    return CoverageReport(
        account_tokens=account,
        local_tokens=local_tokens,
        off_device_tokens=off_device,
        local_pct=local_pct,
        off_device_pct=off_pct,
        account_has_data=has_data,
    )


def coverage_dashboard_payload(
    snapshot: CodexAccountSnapshot, coverage: CoverageReport
) -> dict:
    """Serialize a snapshot + coverage into a share-safe dashboard block.

    The HTML dashboard is designed to be shareable, so this deliberately embeds
    only aggregate usage counts, the rate-limit window percentage, and the plan
    tier. It intentionally omits the account credit *balance* (a dollar figure):
    that is account-financial detail, not aggregate usage, and has no place in a
    file the user may hand to someone else. Keep that exclusion if you extend
    this — it is a privacy decision, not an oversight.
    """
    rl = snapshot.rate_limit
    window_days = None
    if rl is not None and rl.window_duration_mins:
        window_days = round(rl.window_duration_mins / 1440)
    return {
        "account_tokens": coverage.account_tokens,
        "local_tokens": coverage.local_tokens,
        "off_device_tokens": coverage.off_device_tokens,
        "local_pct": round(coverage.local_pct, 1),
        "off_device_pct": round(coverage.off_device_pct, 1),
        "account_has_data": coverage.account_has_data,
        "rate_used_percent": rl.used_percent if rl else None,
        "rate_window_days": window_days,
        "plan_type": rl.plan_type if rl else None,
        "lifetime_tokens": snapshot.usage.lifetime_tokens,
        "current_streak_days": snapshot.usage.current_streak_days,
    }


def _spawn_runner(method_calls: list[MethodCall], *, binary: str, timeout: float) -> dict[int, dict]:
    """Drive `codex app-server` over stdio and collect responses by id.

    Performs the JSON-RPC handshake (initialize + initialized), issues each
    method call, and returns a mapping of request id → response message. The
    app-server supplies its own authentication from the local Codex session.
    """
    try:
        proc = subprocess.Popen(
            [binary, "app-server"],
            stdin=subprocess.PIPE,
            stdout=subprocess.PIPE,
            stderr=subprocess.PIPE,
            text=True,
            bufsize=1,
        )
    except OSError as exc:  # pragma: no cover - defensive; PATH checked earlier
        raise CodexAppServerError(f"failed to launch `{binary} app-server`: {exc}") from exc

    wanted = {call_id for call_id, _, _ in method_calls}
    responses: dict[int, dict] = {}
    complete = threading.Event()

    def read_stdout() -> None:
        assert proc.stdout is not None
        for line in proc.stdout:
            line = line.strip()
            if not line:
                continue
            try:
                msg = json.loads(line)
            except json.JSONDecodeError:
                continue
            msg_id = msg.get("id")
            if msg_id in wanted and ("result" in msg or "error" in msg):
                responses[msg_id] = msg
                if wanted <= responses.keys():
                    complete.set()
                    return

    reader = threading.Thread(target=read_stdout, daemon=True)
    reader.start()

    def send(obj: dict) -> None:
        assert proc.stdin is not None
        proc.stdin.write(json.dumps(obj) + "\n")
        proc.stdin.flush()

    try:
        send(
            {
                "jsonrpc": "2.0",
                "id": 0,
                "method": "initialize",
                "params": {"clientInfo": {"name": "tokencounter", "version": "1"}},
            }
        )
        # initialize returns synchronously; the app-server tolerates the
        # follow-up notification and calls arriving right after.
        send({"jsonrpc": "2.0", "method": "initialized", "params": {}})
        for call_id, method, params in method_calls:
            send({"jsonrpc": "2.0", "id": call_id, "method": method, "params": params})

        complete.wait(timeout=timeout)
    finally:
        proc.terminate()
        try:
            proc.wait(timeout=5)
        except subprocess.TimeoutExpired:  # pragma: no cover - defensive
            proc.kill()

    if not responses:
        stderr = (proc.stderr.read() if proc.stderr else "") or ""
        raise CodexAppServerError(
            "no response from `codex app-server` within "
            f"{timeout:.0f}s{': ' + stderr.strip()[-300:] if stderr.strip() else ''}"
        )
    return responses


def fetch_codex_account(
    *,
    binary: str = DEFAULT_BINARY,
    timeout: float = DEFAULT_TIMEOUT_SEC,
    runner=None,
) -> CodexAccountSnapshot:
    """Fetch account-wide Codex usage and rate-limit status.

    `runner` is the transport that issues the JSON-RPC method calls and returns
    id → response-message. It defaults to spawning `codex app-server`; tests
    inject a fake. Raises CodexNotInstalledError / CodexNotAuthenticatedError /
    CodexAppServerError on the obvious failure modes.
    """
    if runner is None:
        if shutil.which(binary) is None:
            raise CodexNotInstalledError(
                f"`{binary}` is not on PATH — install the Codex CLI to read account usage."
            )

        def runner(method_calls: list[MethodCall]) -> dict[int, dict]:
            return _spawn_runner(method_calls, binary=binary, timeout=timeout)

    responses = runner(
        [(_USAGE_ID, "account/usage/read", {}), (_RATE_LIMIT_ID, "account/rateLimits/read", {})]
    )

    usage_msg = responses.get(_USAGE_ID)
    if usage_msg is None:
        raise CodexAppServerError("app-server did not answer account/usage/read")
    if "error" in usage_msg:
        raise _classify_error(usage_msg["error"])
    usage = parse_usage_result(usage_msg.get("result") or {})

    rate_limit = None
    rate_msg = responses.get(_RATE_LIMIT_ID)
    if rate_msg is not None and "result" in rate_msg:
        rate_limit = parse_rate_limit_result(rate_msg["result"])

    return CodexAccountSnapshot(usage=usage, rate_limit=rate_limit)
