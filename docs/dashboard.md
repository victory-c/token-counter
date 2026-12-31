# Prism Ledger

Prism Ledger is a local dashboard over everything in
`~/.tokenburn/tokenburn.sqlite`. Scanning, building and serving are plain
scripts. Nothing calls an AI model or uploads your data.

```
tool logs + manual imports
        │  tokencounter report        (scan)
        ▼
~/.tokenburn/tokenburn.sqlite   +   ~/.tokenburn/subscriptions.yaml
        │  prism/build_data.py        (aggregate)
        ▼
prism/data.json  →  prism/index.html
```

## Run it

You need a clone of this repo, [uv](https://docs.astral.sh/uv/), and macOS or Linux.

```bash
uv sync --frozen
uv run tokencounter init                              # first time only
uv run tokencounter report --from 2026-01-01 --to "$(date +%F)"   # load history once
uv run prism/serve.sh                                 # http://localhost:5191
```

`uv run prism/serve.sh --scan` also scans the last 35 days first. Set `PORT` to
use another port. Days and hours use `America/Los_Angeles`; to change that, set
`TOKENBURN_TZ` (for example `Europe/Berlin`) and the same `timezone` in
`~/.tokenburn/config.yaml`.

**`prism/data.json` is private.** It holds project names, file paths and your
charges. It is git-ignored; if you host the dashboard, host it somewhere only
you can open.

## Subscriptions and spend

Copy [the example](../examples/subscriptions.example.yaml) and edit it:

```bash
cp -n examples/subscriptions.example.yaml ~/.tokenburn/subscriptions.yaml
```

Set `TOKENBURN_SUBSCRIPTIONS` to read another path; a `.json` file works too.
Every section is optional.

### `plans`: the Subscriptions panel

A plan claims the usage rows that match **all** of its filters. Make the filters
of different plans exclusive, or the same usage counts in both.

| Key | Meaning |
|---|---|
| `name`, `vendor` | Labels |
| `usd_per_month` | Price per month; 0 if free |
| `list_usd_per_month` | List price, if it differs from what is paid |
| `renew_day` | Day of the month the billing cycle starts (default 1) |
| `paid_by` | `you` counts toward your spend. Use `not billed`, or the payer's name, otherwise |
| `providers` | **Required.** Provider ids, such as `claude_code`, `codex`, `gemini`, `grok` |
| `models` | Regex the model id must match |
| `accounts` | Account ids the plan covers: Claude organization ids, or `chatgpt:<plan type>` for Codex, such as `chatgpt:plus`. See below |
| `projects`, `exclude_projects` | Regex on the project name the dashboard shows |
| `note` | Free text |

Use `accounts` when you have two Claude plans, such as your own and a work seat,
and use both in the same projects. The scan records the organization each Claude
Code request ran under when the logs name it, and a session resumed under another
login is split at the switch. For those requests `accounts` decides alone;
`projects` and `exclude_projects` only sort requests with no known account, such
as terminal sessions from older Claude Code versions. List the ids in your ledger:

```bash
sqlite3 ~/.tokenburn/tokenburn.sqlite "SELECT account_id, project_path, COUNT(*) FROM usage_events WHERE provider = 'claude_code' GROUP BY 1, 2"
```

`data.json` refers to these accounts by number, not by id.

The multiple is API-equivalent usage divided by the price: what you pay for your
own plans, the list price for the others. Plans whose models have no public API
price show tokens instead.

### `charges` and `pending`: the Spend tab

Add one `charges` row per invoice: `date`, `vendor`, `plan`, `usd`, and an
optional `note`. Use `usd: 0` for a free month, with its
normal price in `list_usd` to show it as "$20 (free)", and `source: user` when you have
no receipt. The month-by-month view needs at least one charge. `pending` lists subscriptions you know about but have no receipts
for.

Charges also feed **Sub cost** in the Projects, Models and Sessions tables: your
subscription fees, split over the usage they paid for.

- A charge pays for the month from its date, or until the next charge for that
  plan if it comes sooner. It is split by each row's share of the plan's
  API-equivalent usage in that period. Models with no price yet count at the
  period's average price per token.
- A period still running counts only the days passed so far.
- Renewals after the last recorded charge use the plan's `usd_per_month`.
- Plans someone else pays appear separately, after a `+`. `not billed` plans cost $0.
- A charge goes to your plan from the same `vendor`. Add `covers: <plan id>` to
  pick another plan, or `covers: null` for a charge that is not a subscription.

The Spend tab compares each charge only with the usage in the billing cycle it
paid for, so a month never counts tools you have no charge for. Plans someone else pays
are included, labelled with who pays, but stay out of what you paid. Click a
subscription there, or on the Overview, for what each project used of it (fee,
API-equivalent value and tokens), and for every past cycle: fee, tokens,
API-equivalent value, multiple, and the models and projects behind them.

### `api_credits`: credits that expire

`grants` are credits you received: `name`, `usd`, `granted`, `expires`, and
optionally `remaining`. `daily` is API spend per day, copied from the vendor's
console. Grants with "Ultra", "Max" or "Team" in the name get a usage meter;
other grants are listed while they have a `remaining` amount.

### `container_dirs`: folders with several projects

Projects are named after their folder under your home folder. For folders that
hold several projects, such as `~/clients/acme`, list the parent here to get
`clients/acme` instead of `clients`. `Documents`, `Desktop`, `Projects` and
`code` are built in.

### `remote_homes`: logs from other machines

If you sync logs from another machine, map its home folder to a label:
`remote_homes: {/home/dev: server}` shows `/home/dev/acme` as `acme · server`.
Other home folders that are not yours are tagged `· remote`.

## Refresh every day

`cron` example, at 07:30, with the repo in `~/token-counter` (`cron` needs `%` escaped):

```cron
30 7 * * * cd "$HOME/token-counter" && .venv/bin/tokencounter report --from "$(date -v-35d +\%F 2>/dev/null || date -d '-35 days' +\%F)" --to "$(date +\%F)" >/dev/null && .venv/bin/python prism/build_data.py
```

Grok and Cursor usage is only as fresh as your last manual export, and charges
and credits only change when you edit the file.

## Back up

Some tools delete old logs, so the database can be the only copy of your
history. [`scripts/backup.py`](../scripts/backup.py) packs a consistent snapshot
of the database with your config, prices, subscriptions and imports:

```bash
mkdir -p "$HOME/Backups/tokenburn"
python3 scripts/backup.py "$HOME/Backups/tokenburn" --keep 4
```

Point it at a folder that a cloud drive syncs to get an off-site copy. It keeps
the newest `--keep` archives and deletes no other files. Do not put the live
database itself in a synced folder: syncing it during a write can corrupt it.

**Archives are not encrypted.** Keep the folder private.

Weekly with `cron`, Sundays at 12:00:

```cron
0 12 * * 0 cd "$HOME/token-counter" && .venv/bin/python scripts/backup.py "$HOME/Backups/tokenburn" >> "$HOME/.tokenburn/backup.log" 2>&1
```

If your config sets a custom `db_path`, the script follows it. After a restore,
put the database back at that path.

On a Mac that sleeps, use a `launchd` agent with `StartCalendarInterval`
instead: it runs a missed job after wake, and `cron` does not.

To restore, stop any running scan, unpack an archive into an empty folder, move
the current data aside, and copy the files in. Do not copy over an existing
database: a leftover `-journal` or `-wal` file can corrupt the restored one.

```bash
mkdir restore
tar -xzf tokenburn-YYYYMMDD-HHMMSS.tar.gz -C restore
mv ~/.tokenburn ~/.tokenburn.old
cp -R restore/tokenburn ~/.tokenburn
```
