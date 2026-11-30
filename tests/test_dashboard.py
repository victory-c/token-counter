from __future__ import annotations

import json
import re
from datetime import UTC, date, datetime
from html.parser import HTMLParser
from pathlib import Path

import pytest
import yaml
from typer.testing import CliRunner

from tokenburn.cli import _maybe_codex_coverage, app
from tokenburn.db import open_db, upsert_events
from tokenburn.models import Confidence, DateRange, UsageEvent
from tokenburn.pricing import PricingTable, default_pricing_path
from tokenburn.reports.dashboard import (
    _HTML_TEMPLATE,
    build_dashboard_payload,
    render_dashboard_html,
    render_static_fallback,
)


def _make_event(**kw) -> UsageEvent:
    base = dict(
        id="evt",
        provider="claude_code",
        tool="claude_code",
        timestamp_start=datetime(2026, 4, 15, 10, tzinfo=UTC),
        timezone="UTC",
        source_type="local_jsonl",
        source_parser="claude_native_jsonl",
        confidence=Confidence.EXACT_FROM_LOCAL_LOG,
        model="claude-sonnet-4",
        session_id="s1",
        project_path="/Users/v/proj",
        input_tokens=1000,
        output_tokens=200,
        cache_creation_tokens=0,
        cache_read_tokens=4000,
        total_tokens=5200,
        estimated_cost_usd=0.12,
    )
    base.update(kw)
    return UsageEvent(**base)


def _seed(db) -> None:
    upsert_events(
        db,
        [
            _make_event(id="a", session_id="s1"),
            _make_event(id="b", session_id="s1", input_tokens=500, total_tokens=500, estimated_cost_usd=0.03),
            _make_event(
                id="c",
                provider="cursor",
                tool="cursor",
                source_type="manual_import",
                source_parser="cursor_csv",
                confidence=Confidence.MANUAL_IMPORT,
                model="cursor-auto",
                session_id="s2",
                project_path="/Users/v/other",
                input_tokens=0,
                output_tokens=0,
                cache_read_tokens=0,
                total_tokens=900_000,
                estimated_cost_usd=0.0,
            ),
        ],
    )


def _april() -> DateRange:
    return DateRange(start=date(2026, 4, 1), end=date(2026, 4, 30))


def _pricing() -> PricingTable:
    return PricingTable.load(default_pricing_path())


def test_payload_aggregates_sessions(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)

    sessions = {s["session"]: s for s in payload["sessions"]}
    # Two events in s1 collapse into one session row with summed tokens.
    assert sessions["s1"]["total_tokens"] == 5700
    assert sessions["s1"]["events"] == 2
    assert sessions["s1"]["provider"] == "claude_code"
    assert sessions["s2"]["provider"] == "cursor"
    assert sessions["s2"]["confidence"] == "manual_import"


def test_payload_redacts_home(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config  # redact_home_dir defaults to True
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(db, [_make_event(id="a", project_path=str(Path.home() / "secret/proj"))])
    payload = build_dashboard_payload(db, _april(), cfg)
    projects = [s["project"] for s in payload["sessions"]]
    assert any(p and p.startswith("~/") for p in projects)
    assert not any(p and str(Path.home()) in p for p in projects)


def test_payload_subscription_mapping_and_warning(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)

    subs = {s["name"]: s for s in payload["subscriptions"]}
    assert "claude_pro" in subs
    assert subs["claude_pro"]["monthly_cost_usd"] == 20
    # cursor session has huge token count and manual_import confidence ->
    # soft-confidence share is high, so a data-quality warning is emitted.
    assert any("estimated or manually imported" in w for w in payload["warnings"])


def test_prefix_priced_models_are_flagged_not_presented_as_exact(tmp_path, tmp_app_config):
    # The failure this prevents: a model with no exact row inherits a shorter
    # key's rate and every surface reports the result as a quoted price. That
    # understated a real month by ~$640 with nothing on the page to hint at it.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(db, [_make_event(id="a", model="claude-sonnet-4-5-20251029")])
    payload = build_dashboard_payload(db, _april(), cfg, pricing=_pricing())

    row = next(r for r in payload["pricing"] if r["model"] == "claude-sonnet-4-5-20251029")
    assert row["status"] == "approximate", "prefix-matched rate must not read as exact"
    assert row["priced_as"] == "claude-sonnet-4"
    # It still carries a rate — flagging it must not regress it to $0/missing.
    assert row["input_per_million_usd"] is not None

    warning = [w for w in payload["warnings"] if "shorter-prefix rate" in w]
    assert warning, f"no approximate-pricing warning raised: {payload['warnings']}"
    assert "claude-sonnet-4-5-20251029 → priced as claude-sonnet-4" in warning[0]


def test_exact_priced_models_raise_no_approximation_warning(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(db, [_make_event(id="a", model="claude-sonnet-4")])
    payload = build_dashboard_payload(db, _april(), cfg, pricing=_pricing())

    assert all(r["status"] == "exact" for r in payload["pricing"])
    assert not [w for w in payload["warnings"] if "shorter-prefix rate" in w]


def test_both_views_show_the_approximate_pricing_badge(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(db, [_make_event(id="a", model="claude-sonnet-4-5-20251029")])
    payload = build_dashboard_payload(db, _april(), cfg, pricing=_pricing())

    # Static view renders the badge server-side...
    static = render_static_fallback(payload)
    assert "~ priced as claude-sonnet-4" in static
    # ...and the interactive view has a branch for it too, so the two agree.
    assert "p.status==='approximate'" in _HTML_TEMPLATE
    assert "~ priced as ${esc(p.priced_as)}" in _HTML_TEMPLATE


def test_render_html_is_self_contained(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)
    html = render_dashboard_html(payload)

    assert html.lstrip().startswith("<!DOCTYPE html>")
    assert 'id="tokenburn-data"' in html
    # No external resource loads — fully offline.
    assert "http://" not in html.replace("http://www.w3.org", "")  # svg ns is fine
    assert "src=" not in html
    # API-equivalent cost labelled as estimate.
    assert "API-equivalent estimate" in html
    # Embedded JSON must not prematurely close the script tag.
    assert "</script>" in html  # the real closer exists
    block = re.search(r'type="application/json">(.*?)</script>', html, re.DOTALL)
    assert block, "embedded JSON block missing"
    # The escaped payload should round-trip after un-escaping.
    restored = block.group(1).replace("<\\/", "</")
    data = json.loads(restored)
    assert data["sessions"]


# A string that, if it ever reached the page unescaped/un-neutralized, would
# both break out of the JSON <script> island and fire an XSS payload.
_XSS = "</script><img src=x onerror=alert(1)>'\"&"


class _TagCollector(HTMLParser):
    """Collects every element AND attribute the browser would actually construct.

    `HTMLParser` treats <script> content as raw text, so tags that appear only
    inside the JSON island are correctly *not* reported — which is the point:
    this asserts on the real element tree, not on byte presence.

    Attributes matter as much as tags: the static fallback interpolates
    log-derived text into `title="…"`, so a lost `quote=True` would break out of
    the attribute and graft an event handler onto an *existing* element without
    ever creating a new one. Tag-only assertions cannot see that.
    """

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.tags: list[str] = []
        self.attrs: list[tuple[str, str | None]] = []

    def handle_starttag(self, tag, attrs):  # noqa: D102
        self.tags.append(tag)
        self.attrs.extend(attrs)

    def handle_startendtag(self, tag, attrs):  # noqa: D102
        self.handle_starttag(tag, attrs)


def test_render_neutralizes_script_breakout_from_user_data(tmp_path, tmp_app_config):
    # Log-derived fields (project path, model, session id) are attacker-
    # influenceable, and now reach the page through TWO sinks: the <script
    # type="application/json"> island (defended by the "</" -> "<\/"
    # neutralization) and the server-rendered static fallback (defended by
    # _esc/html.escape). Lock both down.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(
        db,
        [
            _make_event(
                id="x",
                # `provider` too: it feeds the "Top provider" card, the provider
                # bars and the caveats panel, and it is a bare str on UsageEvent
                # (no enum), so it is not structurally safe — only conventionally.
                provider=_XSS,
                model=_XSS,
                session_id=_XSS,
                project_path="/tmp/" + _XSS,
            )
        ],
    )
    payload = build_dashboard_payload(db, _april(), cfg)
    html = render_dashboard_html(payload)

    block = re.search(r'type="application/json">(.*?)</script>', html, re.DOTALL)
    assert block, "embedded JSON block missing"
    island = block.group(1)
    # Every "</" inside the island is neutralized, so the hostile data cannot
    # prematurely close the script tag; the island still parses as JSON.
    assert "</" not in island
    assert json.loads(island.replace("<\\/", "</"))["sessions"]

    # The hostile payload must never become a real element. Parsing the whole
    # document is stricter than substring checks: it proves no <img> (or any
    # other injected tag) is constructed anywhere outside the script islands.
    collector = _TagCollector()
    collector.feed(html)
    assert "img" not in collector.tags
    assert "iframe" not in collector.tags
    # Exactly the two script islands the template declares — no third one was
    # smuggled in by breaking out of an attribute or text node.
    assert collector.tags.count("script") == 2

    # ...and no attribute was grafted onto an existing element either. This is
    # the assertion that a lost quote= on the title attribute trips. An
    # allowlist beats an "on*" denylist: it also catches style, href, srcdoc
    # and formaction injections, which need no event handler to be dangerous.
    #
    # (Attribute VALUES legitimately contain "<" here: convert_charrefs decodes
    # `title="&lt;img…"` back to text, which is exactly the inert outcome we
    # want. Only the attribute *set* distinguishes safe from injected.)
    allowed = {
        "charset", "class", "content", "hidden", "id", "lang",
        "name", "placeholder", "style", "title", "type", "value",
    }
    grafted = {name for name, _ in collector.attrs} - allowed
    assert not grafted, f"unexpected attributes materialized: {grafted}"

    # The static fallback renders the hostile text, but inert: angle brackets
    # and quotes are entity-escaped rather than dropped (dropping would hide
    # data; escaping keeps it readable and safe).
    outside = html[: block.start(1)] + html[block.end(1) :]
    assert "&lt;/script&gt;&lt;img src=x onerror=alert(1)&gt;" in outside
    assert "<img" not in outside
    assert "</script><img" not in outside


def test_attribute_context_injection_is_escaped(tmp_path, tmp_app_config):
    # The static fallback puts log-derived text inside title="…". A breakout
    # there needs no angle bracket at all — just a quote — so it is invisible to
    # every "<img not in html" style assertion. Guard it explicitly.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    attr_xss = '" onmouseover="alert(1)'
    upsert_events(
        db,
        [_make_event(id="a", model=attr_xss, project_path="/tmp/" + attr_xss, session_id=attr_xss)],
    )
    html = render_dashboard_html(build_dashboard_payload(db, _april(), cfg))

    collector = _TagCollector()
    collector.feed(html)
    assert not [name for name, _ in collector.attrs if name.startswith("on")]
    # The quote is entity-escaped, so the attribute value stays one value.
    assert "&quot; onmouseover=&quot;alert(1)" in html
    assert ' onmouseover="alert(1)"' not in html


def test_static_fallback_carries_real_numbers_without_js(tmp_path, tmp_app_config):
    # The regression this guards: every panel used to be an empty div filled in
    # by JS, so any environment that does not run scripts (preview panes,
    # snapshot renderers, email clients, CSP-restricted viewers) showed a page
    # of headings with no data at all.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)
    static = render_static_fallback(payload)

    # Real aggregates, server-rendered.
    assert "5,700" in static  # summed s1 tokens
    assert "claude_code" in static and "cursor" in static
    assert "$0.15" in static  # 0.12 + 0.03 API-equiv cost
    # Session-level rows are present without any scripting.
    assert "s1" in static and "s2" in static
    # And it explains itself rather than looking broken.
    assert "Static view" in static


def test_static_view_visible_and_app_hidden_until_js_boots(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    html = render_dashboard_html(build_dashboard_payload(db, _april(), cfg))

    # Shipped state: static visible, interactive hidden.
    assert re.search(r'<div id="tb-app" hidden>', html)
    assert re.search(r'<div id="tb-static">', html)
    # [hidden] must win against .cards/.grid2 display rules.
    assert "[hidden]{display:none !important}" in html
    # The swap happens only after init() completes, and a throw restores the
    # static view instead of leaving a blank page.
    assert "document.getElementById('tb-app').hidden = false;" in html
    assert "document.getElementById('tb-static').hidden = true;" in html
    assert "catch (err)" in html


def test_every_element_the_script_looks_up_actually_exists():
    # init() is wrapped in try/catch so a boot failure falls back to the static
    # view instead of a blank page. That safety net also makes a *totally dead*
    # interactive view look plausible: real numbers, small banner, and a green
    # test suite. The cheapest thing that catches the common cause — an id
    # renamed in the template but not in the script — is a dangling-reference
    # check, so a careless edit fails here rather than silently downgrading
    # every user to the static view.
    declared = set(re.findall(r'\bid="([^"]+)"', _HTML_TEMPLATE))
    looked_up = set(re.findall(r"getElementById\('([^']+)'\)", _HTML_TEMPLATE))
    looked_up |= set(re.findall(r"querySelector(?:All)?\('#([A-Za-z0-9_-]+)", _HTML_TEMPLATE))
    dangling = looked_up - declared
    assert not dangling, f"script references ids that the template never defines: {dangling}"


def test_static_fallback_escapes_log_derived_fields(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    upsert_events(
        db,
        [_make_event(id="x", model=_XSS, session_id=_XSS, project_path="/tmp/" + _XSS)],
    )
    static = render_static_fallback(build_dashboard_payload(db, _april(), cfg))
    # No live markup survives; the raw text is preserved but entity-escaped.
    assert "<img" not in static
    assert "<script" not in static
    assert "&lt;img src=x onerror=alert(1)&gt;" in static
    assert "&quot;" in static and "&#x27;" in static


def test_bars_scales_to_true_peak_even_when_input_is_unsorted():
    # _bars must be correct for ANY input, independent of whether its callers
    # happen to sort. Asserting this only through the subscription panel would
    # let the panel's own sort mask a broken peak.
    from tokenburn.reports.dashboard import _bars, _fmt_compact

    html = _bars([("small", 1.0), ("huge", 1000.0)], _fmt_compact, 15)
    widths = [float(w) for w in re.findall(r"width:([0-9.]+)%", html)]
    # 1.0 is the deliberate minimum-width floor that keeps a tiny bar visible;
    # the peak bar is the one that must land exactly on 100%.
    assert widths == [1.0, 100.0], f"bars not scaled to the true peak: {widths}"


def test_bar_widths_never_exceed_full_track(tmp_path, tmp_app_config):
    # _bars used to take peak = pairs[0][1], assuming its input was sorted. The
    # subscription panel passes config-declaration order, so a low-multiple
    # subscription declared first made every other bar wider than its track --
    # and overflow:hidden clipped them all to "completely full", inverting the
    # ranking the panel exists to show.
    cfg, _ = tmp_app_config
    base = cfg.subscriptions["claude_pro"]
    # Declaration order matters and must be worst-first: if the highest
    # multiple happens to be declared first, peak is accidentally correct and
    # the bug hides. $1000/mo (tiny multiple) is declared before $1/mo (huge).
    cfg.subscriptions = {
        "a_overpriced": base.model_copy(update={"monthly_cost_usd": 1000.0}),
        "z_bargain": base.model_copy(update={"monthly_cost_usd": 1.0}),
    }
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)
    assert [s["name"] for s in payload["subscriptions"]] == ["a_overpriced", "z_bargain"], (
        "fixture must present the low-multiple subscription first"
    )
    static = render_static_fallback(payload)

    widths = [float(w) for w in re.findall(r"width:([0-9.]+)%", static)]
    assert widths, "expected bar widths"
    assert max(widths) <= 100.0, f"bar overflows its track: {max(widths)}%"
    # And the panel ranks best-first regardless of declaration order.
    sub_panel = static.split("Subscription value", 1)[1].split("<h2>", 1)[0]
    names = re.findall(r'class="lab" title="([^"]+?) \(', sub_panel)
    assert names[0] == "z_bargain", f"subscription bars not ranked by multiple: {names}"


def test_static_view_honours_configured_default_metric(tmp_path, tmp_app_config):
    # Both views ship in one file; if the config says lead with cost, the static
    # charts must not silently rank by tokens under an identical heading.
    cfg, _ = tmp_app_config
    cfg.dashboard.default_metric = "cost"
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)
    static = render_static_fallback(payload)

    assert payload["config"]["default_metric"] == "cost"
    # Scope to the Top models panel: reading labels across the whole page would
    # pick up the provider bars first and pass no matter what the models panel
    # is ranked by.
    models_panel = static.split("Top models", 1)[1].split("<h2>", 1)[0]
    labels = re.findall(r'class="lab" title="([^"]+)"', models_panel)
    assert labels, "expected labelled model bars"
    # cursor-auto has 900k tokens but cost $0, so token-ranking puts it first
    # and cost-ranking puts the $0.15 Claude model first. The label is the
    # discriminator between the two rankings.
    assert labels[0] == "claude-sonnet-4", f"models not ranked by cost: {labels}"
    # Panels announce the metric they are plotting.
    assert "API-equiv $" in static


def test_static_and_js_formatters_round_alike():
    # Python's %.2f rounds ties to even, JS toFixed/toLocaleString round them
    # away from zero: 3.125 rendered as $3.12 statically and $3.13 interactively
    # in the same file. Lock the JS semantics in on the Python side.
    from tokenburn.reports.dashboard import _fmt_compact, _fmt_money

    assert _fmt_money(3.125) == "$3.13"
    assert _fmt_money(1.625) == "$1.63"
    assert _fmt_compact(6250) == "6.3k"
    assert _fmt_compact(1250) == "1.3k"
    # ...without breaking the case where the stored double is really 1.00499…,
    # which JS also rounds down.
    assert _fmt_money(1.005) == "$1.00"
    assert _fmt_money(-1234.5) == "-$1,234.50"
    assert _fmt_money(0) == "$0.00"


def test_static_fallback_handles_empty_range(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    static = render_static_fallback(build_dashboard_payload(db, _april(), cfg))
    assert "No usage events in this range." in static
    assert "Static view" in static


def test_user_controlled_fields_are_escaped_in_dashboard_js():
    # All rendering happens client-side via innerHTML, so every interpolation
    # of an attacker-influenceable field must pass through esc(). This catches
    # a future field being wired into innerHTML without escaping (the residual
    # XSS risk for this dashboard). Static, app-controlled values (column
    # labels, numeric formatters) are intentionally not required to be escaped.
    #
    # These accessors are user/log-controlled text that only ever reaches the
    # page through an innerHTML template literal (never textContent), so every
    # interpolation referencing one must wrap it in esc().
    user_field_tokens = (
        "p[0]",  # project name (top-projects + donut)
        "p.model",
        "p.provider",
        "p.source_url",
        "pv",  # provider (composition chart)
        "d.name",  # subscription name
        "r.model",
        "r.provider",
        "r.project",
        "r.session",
    )
    interpolations = re.findall(r"\$\{([^{}]+)\}", _HTML_TEMPLATE)
    offenders = [
        expr
        for expr in interpolations
        if any(tok in expr for tok in user_field_tokens) and "esc(" not in expr
    ]
    assert not offenders, f"un-escaped user-controlled interpolations: {offenders}"
    # Fields escaped at their innerHTML site, asserted directly: the metadata
    # line (generated_at/timezone), caveat keys/values (may echo provider/model
    # names), and warnings. `k`/`v`/`w` are too generic to token-match safely,
    # and DATA.meta.timezone also appears in a textContent sink (safe) above.
    for site in ("esc(DATA.meta.generated_at)", "esc(DATA.meta.timezone)",
                 "esc(k)", "esc(v)", "esc(w)"):
        assert site in _HTML_TEMPLATE, f"missing expected escaping site: {site}"


_CODEX_USAGE = {
    "account_tokens": 332_153_484,
    "local_tokens": 134_341_605,
    "off_device_tokens": 197_811_879,
    "local_pct": 40.4,
    "off_device_pct": 59.6,
    "account_has_data": True,
    "rate_used_percent": 3,
    "rate_window_days": 7,
    "plan_type": "plus",
    "lifetime_tokens": 979_235_900,
    "current_streak_days": 19,
}


def test_payload_includes_codex_usage_and_warns(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg, codex_usage=_CODEX_USAGE)
    assert payload["codex_usage"] == _CODEX_USAGE
    assert any("other devices" in w and "60%" in w for w in payload["warnings"])


def test_payload_codex_usage_absent_by_default(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg)
    assert payload["codex_usage"] is None
    assert not any("other devices" in w for w in payload["warnings"])


def test_payload_no_codex_warning_when_off_device_small(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    low = {**_CODEX_USAGE, "off_device_pct": 2.0}
    payload = build_dashboard_payload(db, _april(), cfg, codex_usage=low)
    assert not any("other devices" in w for w in payload["warnings"])


def test_render_includes_coverage_panel(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    payload = build_dashboard_payload(db, _april(), cfg, codex_usage=_CODEX_USAGE)
    html = render_dashboard_html(payload)
    assert 'id="codex-coverage"' in html
    # The coverage numbers ride inside the JSON island and are rendered by JS.
    block = re.search(r'type="application/json">(.*?)</script>', html, re.DOTALL)
    data = json.loads(block.group(1).replace("<\\/", "</"))
    assert data["codex_usage"]["off_device_tokens"] == 197_811_879


def test_static_view_shows_coverage_numbers(tmp_path, tmp_app_config):
    # The off-device warning points at the coverage panel, so the no-JS view
    # must carry the same numbers rather than a dangling reference.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    static = render_static_fallback(build_dashboard_payload(db, _april(), cfg, codex_usage=_CODEX_USAGE))
    assert "Codex cross-device coverage" in static
    assert "197,811,879" in static
    assert "60%" in static


def test_static_view_has_no_coverage_panel_by_default(tmp_path, tmp_app_config):
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    static = render_static_fallback(build_dashboard_payload(db, _april(), cfg))
    assert "cross-device" not in static


def test_coverage_panel_account_strings_are_escaped():
    # plan_type / rate_used_percent / current_streak_days come from the account
    # API, so their innerHTML interpolations must pass through esc().
    for site in ("esc(cu.plan_type)", "esc(cu.rate_used_percent)", "esc(cu.current_streak_days)"):
        assert site in _HTML_TEMPLATE, f"coverage field not escaped: {site}"


@pytest.mark.parametrize("pct,expect_warning", [(5.0, True), (4.9, False)])
def test_codex_warning_threshold_boundary(tmp_path, tmp_app_config, pct, expect_warning):
    # The off-device warning fires at >= 5%. off_device_pct is rounded to one
    # decimal, so exactly 5.0 is reachable; pin the inclusive boundary so a
    # `>= 5` -> `> 5` regression is caught.
    cfg, _ = tmp_app_config
    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    cu = {**_CODEX_USAGE, "off_device_pct": pct}
    payload = build_dashboard_payload(db, _april(), cfg, codex_usage=cu)
    warned = any("other devices" in w for w in payload["warnings"])
    assert warned is expect_warning


def _raise(exc):
    def _boom(*args, **kwargs):
        raise exc
    return _boom


@pytest.mark.parametrize("exc_name", ["CodexAppServerError", "CodexNotInstalledError", "CodexNotAuthenticatedError"])
def test_maybe_codex_coverage_degrades_to_none(tmp_path, exc_name, monkeypatch):
    # Hard constraint: --cross-device must NEVER make the dashboard fail. Every
    # fetch failure (including the CodexAppServerError subclasses) must be
    # swallowed into None, not raised. This is the sole mechanism upholding that
    # guarantee, so lock it in against a future narrowing of the except clause.
    import tokenburn.adapters.codex_account as ca

    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    monkeypatch.setattr(ca, "fetch_codex_account", _raise(getattr(ca, exc_name)("boom")))
    assert _maybe_codex_coverage(db, _april(), None, enabled=True) is None


def test_maybe_codex_coverage_skips_non_codex_provider(tmp_path, monkeypatch):
    # When the dashboard is filtered to a non-Codex provider the panel is
    # irrelevant, so no live app-server call must be attempted at all.
    import tokenburn.adapters.codex_account as ca

    db = open_db(tmp_path / "t.sqlite")
    _seed(db)
    monkeypatch.setattr(ca, "fetch_codex_account", _raise(AssertionError("fetch must not run")))
    assert _maybe_codex_coverage(db, _april(), "cursor", enabled=True) is None


def test_maybe_codex_coverage_disabled_makes_no_call(tmp_path, monkeypatch):
    import tokenburn.adapters.codex_account as ca

    db = open_db(tmp_path / "t.sqlite")
    monkeypatch.setattr(ca, "fetch_codex_account", _raise(AssertionError("fetch must not run")))
    assert _maybe_codex_coverage(db, _april(), None, enabled=False) is None


def test_cli_dashboard_cross_device_degrades_gracefully(tmp_path, monkeypatch):
    # End-to-end: `dashboard --cross-device` on a machine where the fetch fails
    # still writes the dashboard (exit 0), warns, and leaves codex_usage null.
    import tokenburn.adapters.codex_account as ca

    monkeypatch.setattr(ca, "fetch_codex_account", _raise(ca.CodexAppServerError("app-server down")))
    runner = CliRunner()
    cfg_path = _init_cfg(runner, tmp_path)
    fixture = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    runner.invoke(app, ["import", "cursor", str(fixture), "--config", str(cfg_path)])

    out = tmp_path / "dash.html"
    r = runner.invoke(
        app,
        ["dashboard", "--month", "2026-04", "--output", str(out), "--config", str(cfg_path), "--no-scan", "--cross-device"],
    )
    assert r.exit_code == 0, r.output
    assert out.exists()
    assert "skipped" in r.output.lower()
    block = re.search(r'type="application/json">(.*?)</script>', out.read_text(), re.DOTALL)
    assert json.loads(block.group(1).replace("<\\/", "</"))["codex_usage"] is None


def _init_cfg(runner: CliRunner, tmp_path: Path) -> Path:
    cfg_path = tmp_path / "tb.yaml"
    runner.invoke(app, ["init", "--path", str(cfg_path)])
    raw = yaml.safe_load(cfg_path.read_text())
    raw["db_path"] = str(tmp_path / "tb.sqlite")
    raw["timezone"] = "UTC"
    cfg_path.write_text(yaml.safe_dump(raw))
    return cfg_path


def test_cli_dashboard_writes_file(tmp_path):
    runner = CliRunner()
    cfg_path = _init_cfg(runner, tmp_path)
    fixture = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    runner.invoke(app, ["import", "cursor", str(fixture), "--config", str(cfg_path)])

    out = tmp_path / "dash.html"
    r = runner.invoke(
        app,
        ["dashboard", "--month", "2026-04", "--output", str(out), "--config", str(cfg_path), "--no-scan"],
    )
    assert r.exit_code == 0, r.output
    assert out.exists()
    assert "tokenburn-data" in out.read_text()
    assert "Generated interactive HTML dashboard" in r.output


def test_cli_export_month_writes_both(tmp_path):
    runner = CliRunner()
    cfg_path = _init_cfg(runner, tmp_path)
    fixture = Path(__file__).parent / "fixtures" / "cursor" / "april.csv"
    runner.invoke(app, ["import", "cursor", str(fixture), "--config", str(cfg_path)])

    r = runner.invoke(
        app,
        ["export-month", "--month", "2026-04", "--output-dir", str(tmp_path), "--config", str(cfg_path), "--no-scan"],
    )
    assert r.exit_code == 0, r.output
    md = tmp_path / "tokenburn-report-2026-04.md"
    html = tmp_path / "tokenburn-dashboard-2026-04.html"
    assert md.exists() and html.exists()
    assert "# AI Coding Agent Token Burn Report" in md.read_text()
    assert "tokenburn-data" in html.read_text()


def _init_cfg_claude_fixture(runner: CliRunner, tmp_path: Path) -> Path:
    """Config whose only enabled provider points at the bundled Claude fixture,
    so a default-scan stays hermetic (no real ~/.claude access)."""
    cfg_path = tmp_path / "tb.yaml"
    runner.invoke(app, ["init", "--path", str(cfg_path)])
    raw = yaml.safe_load(cfg_path.read_text())
    raw["db_path"] = str(tmp_path / "tb.sqlite")
    raw["timezone"] = "UTC"
    claude_dir = Path(__file__).parent / "fixtures" / "claude"
    raw["providers"]["claude_code"]["paths"] = [str(claude_dir)]
    for name in ("codex", "cursor", "gemini"):
        raw["providers"][name]["enabled"] = False
    cfg_path.write_text(yaml.safe_dump(raw))
    return cfg_path


def test_cli_dashboard_scans_by_default(tmp_path):
    runner = CliRunner()
    cfg_path = _init_cfg_claude_fixture(runner, tmp_path)

    out = tmp_path / "dash.html"
    r = runner.invoke(
        app,
        ["dashboard", "--month", "2026-04", "--output", str(out), "--config", str(cfg_path)],
    )
    assert r.exit_code == 0, r.output
    assert "No usage events found" not in r.output
    # The fixture's tokens made it into the embedded payload via the auto-scan.
    data = json.loads(re.search(r'type="application/json">(.*?)</script>', out.read_text(), re.S).group(1).replace("<\\/", "</"))
    assert data["sessions"], "auto-scan should have ingested the Claude fixture"


def test_cli_dashboard_no_scan_warns_when_empty(tmp_path):
    runner = CliRunner()
    cfg_path = _init_cfg(runner, tmp_path)

    out = tmp_path / "dash.html"
    r = runner.invoke(
        app,
        ["dashboard", "--month", "2026-04", "--output", str(out), "--config", str(cfg_path), "--no-scan"],
    )
    assert r.exit_code == 0, r.output
    assert out.exists()
    assert "No usage events found" in r.output
    assert "Sources checked" in r.output
