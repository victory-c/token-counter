from __future__ import annotations

from datetime import date

import pytest

from tokenburn.adapters.codex_account import (
    CodexAccountSnapshot,
    CodexAppServerError,
    CodexNotAuthenticatedError,
    coverage_dashboard_payload,
    coverage_for_range,
    fetch_codex_account,
    parse_rate_limit_result,
    parse_usage_result,
)

# Trimmed from a real account/usage/read response.
USAGE_RESULT = {
    "summary": {
        "lifetimeTokens": 979235900,
        "peakDailyTokens": 77516169,
        "longestRunningTurnSec": 39676,
        "currentStreakDays": 19,
        "longestStreakDays": 19,
    },
    "dailyUsageBuckets": [
        {"startDate": "2026-06-30", "tokens": 1_000},
        {"startDate": "2026-07-10", "tokens": 200_000_000},
        {"startDate": "2026-07-20", "tokens": 132_153_484},
        {"startDate": "2026-08-01", "tokens": 5_000},
    ],
}

# Trimmed from a real account/rateLimits/read response.
RATE_LIMIT_RESULT = {
    "rateLimits": {
        "limitId": "codex",
        "primary": {"usedPercent": 3, "windowDurationMins": 10080, "resetsAt": 1786826730},
        "credits": {"hasCredits": True, "unlimited": False, "balance": "4321.1234500000"},
        "planType": "plus",
        "spendControlReached": False,
    }
}


def _runner(responses):
    """Build an injectable runner returning canned id → message results."""

    def runner(method_calls):
        return responses

    return runner


def test_parse_usage_result_maps_summary_and_buckets():
    usage = parse_usage_result(USAGE_RESULT)
    assert usage.lifetime_tokens == 979235900
    assert usage.peak_daily_tokens == 77516169
    assert len(usage.daily_buckets) == 4
    assert usage.daily_buckets[0].start_date == date(2026, 6, 30)


def test_parse_usage_result_skips_malformed_buckets():
    usage = parse_usage_result(
        {"summary": {}, "dailyUsageBuckets": [
            {"startDate": "not-a-date", "tokens": 5},
            {"startDate": "2026-07-01", "tokens": "oops"},
            {"startDate": "2026-07-02", "tokens": 42},
        ]}
    )
    assert [b.tokens for b in usage.daily_buckets] == [42]
    # Missing summary fields become None, not a crash.
    assert usage.lifetime_tokens is None


def test_tokens_in_range_is_inclusive_and_bounded():
    usage = parse_usage_result(USAGE_RESULT)
    # July only: the two July buckets, not June 30 or Aug 1.
    assert usage.tokens_in_range(date(2026, 7, 1), date(2026, 7, 31)) == 332_153_484


def test_parse_rate_limit_result():
    rl = parse_rate_limit_result(RATE_LIMIT_RESULT)
    assert rl is not None
    assert rl.used_percent == 3
    assert rl.plan_type == "plus"
    assert rl.credit_balance == "4321.1234500000"
    assert rl.has_credits is True


def test_parse_rate_limit_result_empty():
    assert parse_rate_limit_result({"rateLimits": {}}) is None


def test_coverage_splits_local_and_off_device():
    usage = parse_usage_result(USAGE_RESULT)
    cov = coverage_for_range(usage, local_tokens=134_341_605, start=date(2026, 7, 1), end=date(2026, 7, 31))
    assert cov.account_tokens == 332_153_484
    assert cov.off_device_tokens == 332_153_484 - 134_341_605
    assert round(cov.local_pct) == 40
    assert round(cov.off_device_pct) == 60
    assert cov.account_has_data is True


def test_coverage_clamps_when_local_exceeds_account():
    # Near a timezone day boundary local can momentarily exceed the account
    # figure; off-device must clamp to zero, not go negative.
    usage = parse_usage_result(USAGE_RESULT)
    cov = coverage_for_range(usage, local_tokens=999_999_999, start=date(2026, 7, 1), end=date(2026, 7, 31))
    assert cov.off_device_tokens == 0
    assert cov.local_pct == 100.0


def test_coverage_flags_no_account_data_for_range():
    usage = parse_usage_result(USAGE_RESULT)
    cov = coverage_for_range(usage, local_tokens=10, start=date(2026, 1, 1), end=date(2026, 1, 31))
    assert cov.account_has_data is False
    assert cov.account_tokens == 0


def test_fetch_maps_full_snapshot_via_injected_runner():
    responses = {
        2: {"id": 2, "result": USAGE_RESULT},
        3: {"id": 3, "result": RATE_LIMIT_RESULT},
    }
    snap = fetch_codex_account(runner=_runner(responses))
    assert snap.usage.lifetime_tokens == 979235900
    assert snap.rate_limit is not None
    assert snap.rate_limit.plan_type == "plus"


def test_fetch_tolerates_missing_rate_limit_response():
    responses = {2: {"id": 2, "result": USAGE_RESULT}}
    snap = fetch_codex_account(runner=_runner(responses))
    assert snap.rate_limit is None


def test_fetch_raises_not_authenticated_on_auth_error():
    responses = {2: {"id": 2, "error": {"message": "not logged in: run codex login"}}}
    with pytest.raises(CodexNotAuthenticatedError):
        fetch_codex_account(runner=_runner(responses))


def test_fetch_raises_generic_error_on_other_error():
    responses = {2: {"id": 2, "error": {"message": "internal boom"}}}
    with pytest.raises(CodexAppServerError) as excinfo:
        fetch_codex_account(runner=_runner(responses))
    assert not isinstance(excinfo.value, CodexNotAuthenticatedError)


def test_fetch_raises_when_usage_absent():
    with pytest.raises(CodexAppServerError):
        fetch_codex_account(runner=_runner({}))


def test_coverage_dashboard_payload_omits_credit_balance():
    # The dashboard is shareable, so the share-safe serializer must never embed
    # the account credit balance (a dollar figure). Lock that in.
    snap = fetch_codex_account(
        runner=_runner({2: {"id": 2, "result": USAGE_RESULT}, 3: {"id": 3, "result": RATE_LIMIT_RESULT}})
    )
    assert snap.rate_limit is not None and snap.rate_limit.credit_balance  # present on the snapshot
    cov = coverage_for_range(snap.usage, 100_000_000, date(2026, 7, 1), date(2026, 7, 31))
    payload = coverage_dashboard_payload(snap, cov)

    blob = repr(payload)
    assert "balance" not in blob
    assert "4321" not in blob  # the balance value must not leak in any field
    # But the share-safe fields ARE present.
    assert payload["off_device_tokens"] == cov.off_device_tokens
    assert payload["plan_type"] == "plus"
    assert payload["rate_used_percent"] == 3
    # 10080-minute window -> 7 days; pins the divisor/rounding.
    assert payload["rate_window_days"] == 7


def test_coverage_dashboard_payload_handles_missing_rate_limit():
    snap = CodexAccountSnapshot(usage=parse_usage_result(USAGE_RESULT), rate_limit=None)
    cov = coverage_for_range(snap.usage, 1, date(2026, 7, 1), date(2026, 7, 31))
    payload = coverage_dashboard_payload(snap, cov)
    assert payload["rate_used_percent"] is None
    assert payload["plan_type"] is None
    assert payload["rate_window_days"] is None
