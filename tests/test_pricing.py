from __future__ import annotations

from datetime import date, datetime
from pathlib import Path

import pytest

import tokenburn
from tokenburn.models import Confidence, UsageEvent
from tokenburn.pricing import PriceRow, PricingTable, default_pricing_path, estimate_cost


def test_pricing_lookup_picks_latest_effective_row():
    table = PricingTable.load(default_pricing_path())
    early = table.lookup("claude_code", "claude-sonnet-4", datetime(2025, 6, 1))
    later = table.lookup("claude_code", "claude-sonnet-4", datetime(2026, 4, 15))
    assert early is not None and later is not None
    assert later.effective_date >= early.effective_date


def test_pricing_lookup_prefix_match_for_versioned_model():
    table = PricingTable.load(default_pricing_path())
    # Claude often returns versioned ids like "claude-sonnet-4-5-20251029"; prefix match should still hit.
    row = table.lookup("claude_code", "claude-sonnet-4-5-20251029", datetime(2026, 4, 15))
    assert row is not None
    assert row.model == "claude-sonnet-4"


def test_match_reports_whether_the_rate_was_exact_or_guessed():
    table = PricingTable.load(default_pricing_path())
    when = datetime(2026, 8, 15)

    exact = table.match("claude_code", "claude-opus-5", when)
    assert exact is not None
    assert exact.kind == "exact"
    assert not exact.is_approximate
    assert exact.matched_model == "claude-opus-5"

    guessed = table.match("claude_code", "claude-sonnet-4-5-20251029", when)
    assert guessed is not None
    assert guessed.kind == "prefix"
    assert guessed.is_approximate
    # Names the row the rate actually came from, so the report can say so.
    assert guessed.matched_model == "claude-sonnet-4"

    assert table.match("claude_code", "totally-made-up-model", when) is None


def test_lookup_still_returns_the_row_for_existing_callers():
    # estimate_cost and by_task depend on lookup()'s shape; match() is additive.
    table = PricingTable.load(default_pricing_path())
    when = datetime(2026, 8, 15)
    for model in ("claude-opus-5", "claude-sonnet-4-5-20251029"):
        assert table.lookup("claude_code", model, when) == table.match("claude_code", model, when).row
    assert table.lookup("claude_code", "totally-made-up-model", when) is None


def test_prefix_fallback_understates_a_model_priced_off_a_shorter_row():
    """The gpt-5.6-sol regression, as data rather than prose.

    A model with no exact row silently inherits a shorter key's rate. That is
    the right default (better than $0) but it is a guess, and it was wrong by
    4x on input here — so `match` must flag it rather than let a report present
    the number as a quoted price.
    """
    table = PricingTable.load(default_pricing_path())
    when = datetime(2026, 8, 15)

    sol = table.match("codex", "gpt-5.6-sol", when)
    assert sol is not None and sol.kind == "exact", (
        "gpt-5.6-sol now has an exact row; if this fails the row was removed"
    )

    # An unknown sibling variant still falls back, and must be flagged.
    unknown = table.match("codex", "gpt-5.6-nova", when)
    assert unknown is not None, "prefix fallback should still price unknown variants"
    assert unknown.is_approximate
    assert unknown.matched_model != "gpt-5.6-nova"
    # And the guess is materially wrong — the whole reason it must be surfaced.
    assert unknown.row.input_per_million_usd < sol.row.input_per_million_usd, (
        "expected the shorter-prefix row to be cheaper than the real gpt-5.6 rate; "
        f"guessed {unknown.matched_model} at ${unknown.row.input_per_million_usd}/M "
        f"vs exact ${sol.row.input_per_million_usd}/M"
    )


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("claude_code", "claude-opus-5", (5.0, 25.0, 6.25, 0.5)),
        ("claude_code", "gpt-5.5", (5.0, 30.0, 0.0, 0.5)),
        ("codex", "gpt-5.3-codex", (1.75, 14.0, 0.0, 0.175)),
        ("codex", "gpt-5.4", (2.5, 15.0, 0.0, 0.25)),
        ("codex", "gpt-5.4-mini", (0.75, 4.5, 0.0, 0.075)),
        ("codex", "gpt-5.5", (5.0, 30.0, 0.0, 0.5)),
        ("codex", "gpt-5.6-sol", (5.0, 30.0, 6.25, 0.5)),
        ("codex", "gpt-5.6-terra", (2.5, 15.0, 3.125, 0.25)),
    ],
)
def test_corrected_model_rates(provider: str, model: str, expected: tuple[float, ...]):
    table = PricingTable.load(default_pricing_path())

    row = table.lookup(provider, model, datetime(2026, 8, 9))

    assert row is not None
    assert (
        row.input_per_million_usd,
        row.output_per_million_usd,
        row.cache_write_per_million_usd,
        row.cache_read_per_million_usd,
    ) == expected


@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("claude-opus-5-5", (4.0, 20.0, 5.0, 0.2)),
        ("claude-opus-5", (5.0, 25.0, 6.25, 0.5)),
        ("claude-fable-5-1", (10.0, 50.0, 12.5, 0.25)),
        ("claude-mythos-5-1", (10.0, 50.0, 12.5, 0.25)),
        # The $3/$15 increase scheduled for 2026-09-01 was cancelled.
        ("claude-sonnet-5", (2.0, 10.0, 2.5, 0.2)),
    ],
)
def test_claude_5x_rates_after_september_2026_releases(model: str, expected: tuple[float, ...]):
    table = PricingTable.load(default_pricing_path())

    match = table.match("claude_code", model, datetime(2026, 9, 26))

    assert match is not None
    # A new point release must not silently inherit its parent's rate by prefix:
    # Opus 5.5 is 20% cheaper than Opus 5, and its cache reads are 60% cheaper.
    assert match.kind == "exact"
    assert match.matched_model == model
    row = match.row
    assert (
        row.input_per_million_usd,
        row.output_per_million_usd,
        row.cache_write_per_million_usd,
        row.cache_read_per_million_usd,
    ) == expected


def test_estimate_cost_handles_all_token_dimensions():
    table = PricingTable.load(default_pricing_path())
    e = UsageEvent(
        id="x",
        provider="claude_code",
        tool="claude_code",
        timestamp_start=datetime(2026, 4, 15),
        timezone="UTC",
        source_type="local_jsonl",
        source_parser="claude_native_jsonl",
        confidence=Confidence.EXACT_FROM_LOCAL_LOG,
        model="claude-sonnet-4",
        input_tokens=1_000_000,
        output_tokens=1_000_000,
        cache_creation_tokens=1_000_000,
        cache_read_tokens=1_000_000,
    )
    cost = estimate_cost(e, table)
    # 3 + 15 + 3.75 + 0.30 = 22.05
    assert cost is not None
    assert abs(cost - 22.05) < 1e-6


def test_estimate_cost_does_not_double_charge_reasoning_tokens():
    table = PricingTable.load(default_pricing_path())
    e = UsageEvent(
        id="x",
        provider="claude_code",
        tool="claude_code",
        timestamp_start=datetime(2026, 4, 15),
        timezone="UTC",
        source_type="local_jsonl",
        source_parser="claude_native_jsonl",
        confidence=Confidence.EXACT_FROM_LOCAL_LOG,
        model="claude-sonnet-4",
        output_tokens=1_000_000,
        reasoning_tokens=1_000_000,
    )
    assert estimate_cost(e, table) == 15.0


def test_estimate_cost_unknown_model_returns_none():
    table = PricingTable.load(default_pricing_path())
    e = UsageEvent(
        id="x",
        provider="claude_code",
        tool="claude_code",
        timestamp_start=datetime(2026, 4, 15),
        timezone="UTC",
        source_type="local_jsonl",
        source_parser="claude_native_jsonl",
        confidence=Confidence.EXACT_FROM_LOCAL_LOG,
        model="nonexistent-7000",
        input_tokens=10,
    )
    assert estimate_cost(e, table) is None


def test_packaged_pricing_file_exists():
    assert default_pricing_path().exists()
    assert (Path(tokenburn.__file__).with_name("pricing.yaml")).exists()


def test_pricing_path_override_pins_the_table(tmp_path):
    # Without a pin, the table is resolved from the checkout — so the numbers,
    # and the costs written back to the DB on the next scan, change with
    # whichever branch is checked out. A real branch flip re-priced a month
    # from $1,729 to $781 silently. Pinning must beat the checkout.
    pinned = tmp_path / "pinned.yaml"
    pinned.write_text(
        "prices:\n"
        "  - provider: codex\n"
        "    model: only-in-pinned\n"
        "    effective_date: 2026-01-01\n"
        "    input_per_million_usd: 1.0\n"
        "    output_per_million_usd: 2.0\n"
        "    cache_write_per_million_usd: 0.0\n"
        "    cache_read_per_million_usd: 0.1\n"
        "    source_url: ''\n"
    )
    assert default_pricing_path(str(pinned)) == pinned
    assert default_pricing_path(pinned) == pinned
    # ...and it really is the table that gets used.
    table = PricingTable.load(default_pricing_path(pinned))
    assert table.lookup("codex", "only-in-pinned", datetime(2026, 8, 15)) is not None

    # No override -> checkout copy, which is the branch-dependent path.
    assert default_pricing_path() != pinned
    assert default_pricing_path(None) != pinned


def test_pinned_but_missing_pricing_path_fails_loudly(tmp_path):
    # Falling back silently would reintroduce exactly the bug the pin exists to
    # prevent: the user believes the table is pinned while costs quietly track
    # the branch again.
    from tokenburn.pricing import PricingPathError

    missing = tmp_path / "nope.yaml"
    with pytest.raises(PricingPathError) as exc:
        default_pricing_path(str(missing))
    assert "pricing.path" in str(exc.value)
    assert str(missing) in str(exc.value)


def test_pricing_path_defaults_to_none_in_config():
    from tokenburn.config import PricingConfig

    assert PricingConfig().path is None


@pytest.mark.parametrize("provider", ["codex", "cursor", "claude_code"])
@pytest.mark.parametrize(
    ("model", "expected"),
    [
        ("gpt-6-astra", (10.0, 50.0, 12.5, 1.0)),
        ("gpt-6.1-sol", (2.0, 10.0, 2.5, 0.1)),
        ("gpt-6-sol", (2.0, 10.0, 2.5, 0.2)),
        ("gpt-6-luna", (0.1, 0.5, 0.125, 0.01)),
        ("gpt-5.6-sol", (4.0, 20.0, 5.0, 0.4)),
        ("gpt-5.6-terra", (2.0, 12.0, 2.5, 0.2)),
        ("gpt-5.6-luna", (0.2, 1.2, 0.25, 0.02)),
    ],
)
def test_verified_openai_rates(provider, model, expected):
    table = PricingTable.load(default_pricing_path())
    match = table.match(provider, model, datetime(2026, 10, 20))
    assert match is not None and match.kind == "exact"
    row = match.row
    assert (
        row.input_per_million_usd, row.output_per_million_usd,
        row.cache_write_per_million_usd, row.cache_read_per_million_usd,
    ) == expected


@pytest.mark.parametrize(
    ("provider", "model", "before", "after", "early", "late"),
    [
        ("codex", "gpt-5.6-sol", "2026-10-19", "2026-10-20", 5.0, 4.0),
        ("codex", "gpt-5.6-terra", "2026-10-19", "2026-10-20", 2.5, 2.0),
        ("gemini", "gemini-3.6-flash", "2026-12-31", "2027-01-01", 0.75, 1.5),
        ("gemini", "gemini-4-argon", "2026-11-30", "2026-12-01", 2.0, 4.0),
        ("cursor", "gemini-4-argon", "2026-11-30", "2026-12-01", 2.0, 4.0),
    ],
)
def test_verified_rates_preserve_date_boundaries(provider, model, before, after, early, late):
    table = PricingTable.load(default_pricing_path())
    assert table.lookup(provider, model, datetime.fromisoformat(before)).input_per_million_usd == early
    assert table.lookup(provider, model, datetime.fromisoformat(after)).input_per_million_usd == late


@pytest.mark.parametrize(
    ("provider", "model", "expected"),
    [
        ("claude_code", "claude-sonnet-5-5", (2.0, 10.0, 2.5, 0.1)),
        ("claude_code", "claude-haiku-5-5", (0.1, 0.5, 0.125, 0.01)),
        ("cursor", "composer-2.5", (0.5, 2.5, 0.0, 0.2)),
        ("cursor", "composer-2.5-fast", (3.0, 15.0, 0.0, 0.5)),
        ("cursor", "claude-4.6-opus-high-thinking", (5.0, 25.0, 6.25, 0.5)),
        ("cursor", "gemini-3.1-pro-preview", (2.0, 12.0, 2.0, 0.2)),
        ("gemini", "gemini-3.6-flash", (0.75, 3.75, 0.75, 0.075)),
        ("gemini", "gemini-4-argon", (2.0, 10.0, 0.0, 0.1)),
    ],
)
def test_verified_claude_cursor_and_gemini_rates(provider, model, expected):
    table = PricingTable.load(default_pricing_path())
    match = table.match(provider, model, datetime(2026, 10, 20))
    assert match is not None and match.kind == "exact"
    row = match.row
    assert (
        row.input_per_million_usd, row.output_per_million_usd,
        row.cache_write_per_million_usd, row.cache_read_per_million_usd,
    ) == expected


def _row(provider: str, model: str, *, eff="2025-01-01", inp=1.0, out=1.0):
    return PriceRow(
        provider=provider,
        model=model,
        effective_date=date.fromisoformat(eff),
        input_per_million_usd=inp,
        output_per_million_usd=out,
        cache_write_per_million_usd=0.0,
        cache_read_per_million_usd=0.0,
        source_url="",
    )


def test_prefix_match_requires_a_version_boundary():
    """A `gpt-4` row must not price `gpt-4o`: same prefix, different model."""
    table = PricingTable([_row("codex", "gpt-4", inp=10.0, out=10.0)])
    when = datetime(2026, 4, 15)
    assert table.match("codex", "gpt-4o", when) is None
    assert table.match("codex", "gpt-4", when).kind == "exact"
    assert table.match("codex", "gpt-4-turbo", when).kind == "prefix"
    assert table.match("codex", "gpt-4.1", when).kind == "prefix"


def test_prefix_match_longest_boundary_match_still_wins():
    table = PricingTable([
        _row("claude_code", "claude-sonnet-4", inp=3.0, out=15.0),
        _row("claude_code", "claude-sonnet-4-6", inp=4.0, out=20.0),
    ])
    row = table.lookup("claude_code", "claude-sonnet-4-6-thinking-20251029", datetime(2026, 4, 15))
    assert row is not None
    assert row.model == "claude-sonnet-4-6"


def test_rows_are_keyed_case_insensitively():
    """A row written as `Claude-Sonnet-5` in pricing.yaml must still match
    lookups, which are lower-cased; before, it silently never matched."""
    table = PricingTable([_row("claude_code", "Claude-Sonnet-5", inp=5.0, out=25.0)])
    found = table.match("claude_code", "claude-sonnet-5", datetime(2026, 4, 15))
    assert found is not None
    assert found.kind == "exact"
    assert found.row.input_per_million_usd == 5.0


def test_shipped_table_has_no_model_shadowed_without_a_boundary():
    """Every model in the shipped table must still price as itself, exactly."""
    table = PricingTable.load(default_pricing_path())
    for (provider, model), rows in table._by_key.items():
        found = table.match(provider, model, datetime.combine(rows[-1].effective_date, datetime.min.time()))
        assert found is not None and found.kind == "exact", (provider, model)
