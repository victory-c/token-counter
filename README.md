# TokenCounter

Local-first CLI that audits monthly AI coding-agent token usage across Claude Code, OpenAI Codex CLI, Cursor, and Gemini (including Google Antigravity). Built to answer one question: **where is my AI spend actually going, and where am I paying for the wrong model?**

![Right-sizing savings report](https://raw.githubusercontent.com/victory-c/token-counter/main/assets/screenshot-savings.svg)

- **Per-task spend breakdown** — extraction, code review, feature work, debugging, … not just per-model totals.
- **Right-sizing recommendations** — flags the Opus runs that would have been fine on Sonnet, the Sonnet runs that would have been fine on Haiku, and prices the delta against real list prices.
- **No API keys, no proxy, no cloud** — the costed report reads only the JSONL logs the CLIs already write to disk. Cursor and Gemini come in via dropped CSV/JSONL. (The one exception is the opt-in [`codex-usage`](#cross-device-codex-usage) command, which reads account-wide totals through the Codex CLI's own authenticated app-server — still no API key of ours.)

## Install

```bash
pipx install tokencounter
```

Or with `pip` / `uv`:

```bash
pip install tokencounter
# or
uv pip install tokencounter
```

> The legacy binary name `tokenburn` is kept as an alias — either command works.

## Quick start

```bash
tokencounter init
tokencounter doctor
tokencounter report --month 2026-04
tokencounter export --month 2026-04 --format markdown --output report.md
```

## Reports & interactive dashboard

The Markdown report stays the canonical, version-controllable document. Alongside
it, `dashboard` generates a **standalone interactive HTML dashboard** — same data,
visual and explorable. It is a single self-contained file: works offline, no
backend, no external requests, and never embeds raw prompts/code.

```bash
# Markdown report (stdout, or --output FILE)
tokencounter export --month 2026-04 --format markdown --output report.md

# Interactive HTML dashboard → ~/Downloads/tokenburn-dashboard-2026-04.html
tokencounter dashboard --month 2026-04
tokencounter dashboard --month 2026-04 --open          # also open in browser
tokencounter dashboard --month 2026-04 --output ~/my-dash.html

# Both at once → ~/Downloads/ (override with --output-dir)
tokencounter export-month --month 2026-04
tokencounter export-month --month 2026-04 --open-dashboard
```

The dashboard has client-side filters (provider / model / project / confidence /
metric), donut + bar + daily-trend charts, a sortable / searchable / paginated
session table with CSV export and column toggles, a token-black-holes ranking,
data-quality (confidence) breakdown, pricing assumptions, subscription
value-multiples, and provider caveats. All dollar figures are labelled
**API-equivalent estimates**, not vendor cost. The default output directory
(`~/Downloads`) and filename patterns are configurable under `exports:` /
`dashboard:` in the config.

## Prism Ledger: all-time dashboard, subscriptions and spend

`prism/` is a second dashboard that covers the whole database instead of one
month. It shows usage by model, project and session, how much each subscription
is used in its billing cycle, what you actually paid, and API credits before
they expire. It runs from a clone of this repo:

```bash
uv sync --frozen
uv run tokencounter init          # first time only
uv run prism/serve.sh --scan      # scan the last 35 days, then http://localhost:5191
```

Subscriptions and charges come from a private file outside the repo. See the
[Prism Ledger guide](docs/dashboard.md) for that file, daily refreshes and backups.

## Task classification & right-sizing

Dollar totals hide the real waste: most token spend goes to jobs that didn't need
the strongest model. TokenCounter classifies each session into a task category
(extraction, summarization, code-review, feature-implementation, debugging, …)
and tells you which categories are over-served.

```bash
# Classify Claude + Codex sessions (heuristic, no API calls). --month skips
# transcripts last modified before that month; omit it to classify everything.
tokencounter classify --month 2026-04

# By-task breakdown alongside the regular report.
tokencounter report --month 2026-04 --by-task

# Right-sizing recommendations: where Opus runs do work Sonnet would handle, etc.
tokencounter savings --month 2026-04

# Classifier health dashboard: coverage, confidence, override patterns.
tokencounter classifier-stats

# Explain how one session was classified.
tokencounter task-detail --session SESS_ID

# Override a misclassified session.
tokencounter override --session SESS_ID --provider claude_code --category extraction
```

The classifier is a heuristic decision tree (no LLM calls, no API keys, fully
local). It reads the same `~/.claude/projects/**/*.jsonl` and `~/.codex/sessions`
files the parsers do, extracts session-level signals (tool-call counts, file
extensions touched, message patterns), and scores each task category. Ties
break in favor of explainability — when a session looks misclassified, run
`tokencounter task-detail` to see the exact signals and rules that fired, edit
`src/tokenburn/classifier/heuristic.py`, and re-run.

Cursor and Gemini events stay `unclassified` because their dashboard CSV
and API metadata don't carry conversation content; without that signal,
classification would be guessing.

## Providers

| Provider | Mode | Source |
|---|---|---|
| Claude Code | automatic | `~/.claude/projects/**/*.jsonl` |
| Codex CLI | automatic | `${CODEX_HOME:-~/.codex}/sessions/**/rollout-*.jsonl` |
| Cursor | manual import | CSV/JSON dropped under `~/.tokenburn/imports/cursor/` |
| Gemini | manual import | JSONL dropped under `~/.tokenburn/imports/gemini/` |
| Cline | automatic | `~/.cline/data/sessions` |
| Qwen Code | automatic | `~/.qwen/usage` |
| GitHub Copilot | automatic | VS Code-family chat session logs |
| Continue | automatic | `~/.continue/dev_data` |
| OpenCode | automatic | `~/.local/share/opencode/opencode.db` |
| Grok (xAI) | manual import | JSON under `~/.tokenburn/imports/grok/`, [exported from the grok.com Usage page](docs/grok-export.md) |
| Antigravity (as `gemini`) | automatic | `~/.gemini/antigravity-cli/conversations/*.db` (CLI) and `~/.gemini/antigravity/conversations/*.db` (IDE) |

### Cursor CSV schema

Required columns: `timestamp,model`. Recognized optional columns: `request_type, input_tokens, output_tokens, cache_read_tokens, cache_write_tokens, cost_usd, source, session_id, project_path`. If `model == "Auto"` the row is stored as `cursor-auto` with no underlying-model inference.

### Antigravity

Antigravity keeps one SQLite file per conversation. Every API response is a
`steps` row carrying exact input / output / cache / thinking token counts,
and each `gen_metadata` row records which model a generation used. A
generation's usage is the sum of the response steps since the previous
generation (usually one, more when it retried), so steps are counted and
inherit their generation's model, and any part of a generation no step
accounts for (a turn interrupted before its response was stored) is counted
once as a residual. Routing labels such as `gemini-pro-default` are
resolved to the real model from the display name Antigravity records
("Gemini 3.1 Pro (High)" → `gemini-3.1-pro`). Workspace paths come from
`conversation_summaries.db` where present. The protobuf layout is
undocumented, so the field map in `src/tokenburn/adapters/gemini.py` may
need updating when Antigravity changes it.

### Gemini JSONL schema

One record per line with `timestamp`, `model`, and `usageMetadata` shaped like the Gemini API response: `promptTokenCount`, `candidatesTokenCount`, `cachedContentTokenCount`, `totalTokenCount`. See `examples/gemini_sample.jsonl`.

## Pricing

`pricing.yaml` ships with public list prices keyed by `(provider, model, effective_date)`. Lookup picks the latest row whose `effective_date <= event timestamp`. Update this file when a vendor changes prices; each row carries a `source_url` for auditability. See [pricing maintenance notes](docs/pricing.md) for the latest source review, date policy, and context-tier limitations.

## Privacy

Default posture: local-only, no raw prompts/code stored, home-dir redaction in displayed paths, log files read-only. See `privacy:` in the generated config.

During `tokencounter classify`, user-message text is read into memory for keyword scanning; only set-membership results (`keywords_present`) are persisted, never the text itself.

## Reconcile against ccusage

If `ccusage` is on PATH:

```bash
tokencounter reconcile --month 2026-04
```

Compares native-parser totals to `ccusage daily --json` and warns if delta > 5%.

## Cross-device Codex usage

Local logs only see the machine they were written on. Codex's own `/usage`
reports account-wide totals aggregated server-side across every device and
platform (local CLI, Codex Cloud, web). `codex-usage` reads the same data via
the Codex CLI app-server and shows how much of your Codex usage happened
off this machine:

```bash
tokencounter codex-usage --month 2026-07
tokencounter codex-usage --month 2026-07 --json      # raw account payload
```

```
Codex account usage — 2026-07
  Account-wide (all devices)  : 300,000,000   100%
  Parsed from local logs      : 120,000,000    40%
  Off-device (Cloud/web/other): 180,000,000    60%   ⚠ not in cost report
rate window used: 3% (7d)  resets 2026-08-15 00:00 UTC  plan: plus  credits: $4,321.12
```

Notes:

- This is the **one command that makes a live network call**. It goes through
  `codex app-server`, which supplies its own authentication from your existing
  `codex login` — TokenCounter never reads, stores, or transmits any credential.
  Every other command stays fully offline.
- The account endpoint returns **token counts only** — no model, token-type, or
  cost breakdown — so it is shown as a coverage layer and is deliberately *not*
  folded into the priced report.
- Requires the Codex CLI on PATH and a logged-in account (`codex login`).

The same coverage can be baked into the HTML dashboard as a panel:

```bash
tokencounter dashboard --month 2026-07 --cross-device
tokencounter export-month --month 2026-07 --cross-device
```

`--cross-device` is the only dashboard path that makes a network call, and it
degrades gracefully — if Codex isn't installed or logged in, the dashboard is
still written, just without the panel. The embedded block is **share-safe**: it
carries the token coverage split, rate-limit percentage, and plan tier, but
deliberately **not** the account credit balance, so the file stays safe to hand
to someone else. The panel is account-level and does not respond to the
dashboard's filters.

## Development

```bash
git clone https://github.com/victory-c/token-counter
cd token-counter
uv sync --frozen --extra dev
uv run --frozen ruff check .
uv run --frozen pytest
uv run tokencounter --help
```

The internal Python package name is still `tokenburn` (no breaking refactor) — the CLI command and PyPI distribution are `tokencounter`.

## License

MIT. See [LICENSE](LICENSE).
