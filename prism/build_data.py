#!/usr/bin/env python3
"""Export aggregated token usage from the TokenCounter SQLite DB to prism/data.json.

Stdlib only. Reads ~/.tokenburn/tokenburn.sqlite (override with TOKENBURN_DB),
never reads prompts or code — only the numeric usage_events rows plus the
session task classifications. Output is aggregated per day/model, per
day/hour, and per session so the dashboard can filter client-side.

Usage:
    python3 prism/build_data.py            # writes prism/data.json
    python3 prism/build_data.py --out x.json
"""
from __future__ import annotations

import argparse
import calendar
import json
import os
import re
import sqlite3
from collections import defaultdict
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from zoneinfo import ZoneInfo

HERE = Path(__file__).resolve().parent
DEFAULT_DB = Path(os.environ.get("TOKENBURN_DB", "~/.tokenburn/tokenburn.sqlite")).expanduser()
HOME = str(Path.home())

# Subscriptions and billing records live in a private file outside the repo
# (this repo is public): ~/.tokenburn/subscriptions.yaml, or TOKENBURN_SUBSCRIPTIONS.
# Every key is optional (docs/dashboard.md, examples/subscriptions.example.yaml):
#   plans    which ledger rows each subscription covers. Each plan claims the
#            daily rows that match all of its filters:
#              providers  ledger providers it covers
#              models     regex the model id must match (e.g. only Claude models)
#              accounts   account ids (Claude: organization ids) it covers. Decides
#                         alone for usage whose account is known; the project
#                         filters below then only sort usage with no known account.
#              projects / exclude_projects  regex on the dashboard project name
#            plus usd_per_month, renew_day (1 = calendar month), paid_by
#            ("you" counts toward your own spend) and optional note.
#   charges  one row per invoice actually billed: date, vendor, plan, usd. Optional
#            list_usd: the normal price of a free month; covers: the
#            plan id whose usage it paid for, or none (default: your plan from
#            the same vendor, see fee_periods).
#   pending  subscriptions known to exist but not yet backed by receipts.
#   api_credits  {vendor, grants: [{granted, expires, usd, name, remaining?}],
#            daily: [{date, product, usd}]}: Console credits and what drew on them.
#   container_dirs  extra folders under ~ that hold several projects (see CONTAINER_DIRS).
#   remote_homes    {home path on another machine: label}, for logs synced from it.
DEFAULT_SUBS = Path(os.environ.get("TOKENBURN_SUBSCRIPTIONS", "~/.tokenburn/subscriptions.yaml")).expanduser()


def load_subscriptions(path: Path) -> dict:
    """Read the private subscriptions file; an absent file means no plans."""
    if not path.exists():
        return {"plans": [], "charges": [], "pending": [], "container_dirs": [], "remote_homes": {}}
    text = path.read_text()
    if path.suffix == ".json":
        raw = json.loads(text)
    else:
        import yaml  # PyYAML ships with tokenburn; only needed for the YAML form

        raw = yaml.safe_load(text) or {}
    out = {k: list(raw.get(k) or []) for k in ("plans", "charges", "pending", "container_dirs")}
    out["remote_homes"] = {str(k).rstrip("/"): str(v) for k, v in (raw.get("remote_homes") or {}).items()}
    for p in out["plans"]:
        p["usd_per_month"] = p.get("usd_per_month") or 0
    for c in out["charges"]:
        c["date"] = str(c["date"])
        c["usd"] = float(c.get("usd") or 0)
        if c.get("list_usd") is not None:
            c["list_usd"] = float(c["list_usd"])
    out["charges"].sort(key=lambda c: (c["date"], c.get("vendor", "")))
    # API credits (e.g. the monthly Console credit bundled with Claude Ultra):
    # grants plus the daily list cost drawn against them.
    credits = raw.get("api_credits") or {}
    out["api_credits"] = {
        "vendor": credits.get("vendor"),
        "grants": [{k: str(v) if k in ("granted", "expires") else v for k, v in g.items()}
                   for g in credits.get("grants") or []],
        "daily": [{"date": str(d["date"]), "product": d.get("product"), "usd": float(d.get("usd") or 0)}
                  for d in credits.get("daily") or []],
    }
    return out


def index_accounts(plans: list[dict]) -> dict[str, int]:
    """Number the accounts plans name, and swap the ids for those numbers.

    The page only has to tell accounts apart, so it does not get the ids.
    """
    idx: dict[str, int] = {}
    for p in plans:
        if p.get("accounts"):
            p["accounts"] = [idx.setdefault(str(a), len(idx)) for a in p["accounts"]]
    return idx


def add_month(d: date, day: int) -> date:
    """The `day`th of the month after d, or that month's last day if it is shorter."""
    y, m = (d.year + 1, 1) if d.month == 12 else (d.year, d.month + 1)
    return date(y, m, min(day, calendar.monthrange(y, m)[1]))


def plan_covers(plan: dict, prov: str, model: str, project: str, acct: int) -> bool:
    """Whether a plan covers a daily row. Same rules as planMatcher in index.html."""
    def hit(key: str, text: str) -> bool:
        return bool(re.search(plan[key], text, re.I))

    if prov not in (plan.get("providers") or []) or (plan.get("models") and not hit("models", model)):
        return False
    if plan.get("accounts") and acct != -1:
        return acct in plan["accounts"]
    if plan.get("projects") and not hit("projects", project):
        return False
    return not (plan.get("exclude_projects") and hit("exclude_projects", project))


def fee_periods(plan: dict, plans: list[dict], charges: list[dict], first_use: date, today: date) -> list[dict]:
    """What was paid for a plan, and for which days.

    A charge pays for the month from its date, or until the next charge if that
    comes sooner. Renewals since the last charge, and plans with no charges on
    record, use the plan's price and are marked `est`.
    """
    mine = [p for p in plans if p.get("paid_by") == "you"]
    paid: dict[date, float] = {}
    label: dict[date, str] = {}
    listed: dict[date, float] = {}  # normal price of a free month
    if plan in mine:
        for c in charges:
            if "covers" in c:
                covered = c["covers"]
            else:
                same = [p for p in mine if p.get("vendor") == c.get("vendor")]
                named = [p for p in same if p.get("name") == c.get("plan")]
                covered = (named or same or [{}])[0].get("id")
            if covered is not None and covered == plan.get("id"):
                day = date.fromisoformat(c["date"])
                if day not in paid or c["usd"] > paid[day]:
                    label[day] = c.get("plan")
                    listed[day] = c.get("list_usd") or 0.0
                paid[day] = paid.get(day, 0) + c["usd"]

    def period(start: date, end: date, usd: float, est: bool) -> dict:
        free = 0.0 if usd else listed.get(start, (plan.get("usd_per_month") or 0.0) if est else 0.0)
        return {"start": start, "end": end - timedelta(days=1), "usd": usd, "est": est, "list_usd": free,
                "label": label.get(start, plan.get("name"))}

    renew = plan.get("renew_day") or 1
    out = []
    # Free months pay for nothing, so they never cut a paid month short.
    starts = sorted(d for d, usd in paid.items() if usd)
    for i, start in enumerate(starts):
        end = min([add_month(start, start.day), *starts[i + 1 : i + 2]])
        out.append(period(start, end, paid[start], False))
    # A free month counts where no paid one was running.
    for start in (d for d, usd in paid.items() if not usd):
        if not any(p["start"] <= start <= p["end"] for p in out if p["usd"]):
            end = min([add_month(start, start.day), *(d for d in paid if d > start)])
            out.append(period(start, end, 0.0, False))
    out.sort(key=lambda p: p["start"])
    if paid:
        start = add_month(max(paid), renew if abs(max(paid).day - renew) <= 3 else max(paid).day)
    else:
        start = first_use.replace(day=min(renew, calendar.monthrange(first_use.year, first_use.month)[1]))
        if start > first_use:
            prev = first_use.replace(day=1) - timedelta(days=1)
            start = prev.replace(day=min(renew, prev.day))
    usd = 0.0 if plan.get("paid_by") == "not billed" else plan.get("usd_per_month") or 0.0
    while start <= today:
        end = add_month(start, renew)
        out.append(period(start, end, usd, True))
        start = end
    return out


def split_fees(daily: dict, projects: list[str], plans: list[dict], charges: list[dict], today: date,
               key_sessions: dict | None = None):
    """Split each subscription payment over the usage it paid for.

    Every payment goes to its period's rows in proportion to API-equivalent cost.
    Rows whose model has no price yet count at the period's average price per
    token, so a new model is not shown as free. A period still running counts only the
    days passed so far. Returns {daily key: [paid by you, paid by others]} and
    one summary per period, with what the period's usage came to.
    """
    fees: dict[tuple, list[float]] = defaultdict(lambda: [0.0, 0.0])
    summary = []
    for plan in plans:
        payer = plan.get("paid_by")
        rows = [(k, v) for k, v in daily.items() if plan_covers(plan, k[1], k[2], projects[k[3]], k[4])]
        if not rows:
            continue
        first_use = date.fromisoformat(min(k[0] for k, _ in rows))
        for per in fee_periods(plan, plans, charges, first_use, today):
            days = (per["end"] - per["start"]).days + 1
            elapsed = min(days, (today - per["start"]).days + 1)
            usd = per["usd"] * elapsed / days
            a, b = per["start"].isoformat(), per["end"].isoformat()
            used = [(k, v) for k, v in rows if a <= k[0] <= b]
            priced = [(v[4], sum(v[:4])) for _, v in used if v[4]]
            tokens = sum(t for _, t in priced)
            avg = sum(c for c, _ in priced) / tokens if tokens else 1.0
            weights = [(k, v[4] or sum(v[:4]) * avg) for k, v in used]
            total = sum(w for _, w in weights)
            for k, w in weights:
                if total and usd:
                    fees[k][0 if payer == "you" else 1] += usd * w / total
            summary.append({
                "id": plan.get("id"), "plan": plan.get("name"), "label": per["label"], "paid_by": payer,
                "start": a, "end": b, "usd": per["usd"], "list_usd": per["list_usd"], "counted": round(usd, 4), "est": per["est"],
                "used": bool(total), "cost": round(sum(v[4] for _, v in used), 4),
                "tokens": sum(sum(v[:4]) for _, v in used),
                "unpriced": sum(sum(v[:4]) for _, v in used if not v[4]),
                "sessions": len(set().union(*((key_sessions or {}).get(k, ()) for k, _ in used))),
            })
    return fees, summary


def family_of(model: str | None) -> str:
    m = (model or "").lower()
    for key in ("opus", "fable", "sonnet", "haiku"):
        if key in m:
            return key
    if "gemini" in m:
        return "gemini"
    if any(k in m for k in ("qwen3.", "qwen-max", "qwen-plus", "glm", "deepseek", "kimi", "minimax")) and "coder:" not in m:
        return "open"
    if "gpt-oss" in m or ":" in m or "qwen" in m:
        return "local"
    if m.startswith("gpt") or "codex" in m or m.startswith("o3") or m.startswith("o4"):
        return "gpt"
    if "cursor" in m or "grok" in m:  # Cursor is now Grok Build (xAI)
        return "cursor"
    return "other"


# Top-level folders that hold several projects: name those by two segments.
# Add your own with container_dirs in subscriptions.yaml.
CONTAINER_DIRS = {"Documents", "Desktop", "Projects", "code"}

# Home folders on other machines -> label shown after the project name.
REMOTE_HOMES: dict[str, str] = {}

_WT = re.compile(r"/(?:\.claude/worktrees|\.worktrees|worktrees)/[^/]+.*$")


def normalize_project(path: str | None) -> tuple[str, str, bool]:
    """Return (display name, canonical path, is_worktree)."""
    if not path:
        return ("(unknown)", "", False)
    p = path.rstrip("/")
    is_wt = bool(_WT.search(p))
    p = _WT.sub("", p)
    for home, label in REMOTE_HOMES.items():
        if p == home or p.startswith(home + "/"):
            return ((p[len(home) + 1 :].split("/")[0] or "~") + f" · {label}", p, is_wt)
    if p == HOME:
        return ("~ home", p, is_wt)
    m = re.search(r"/Documents/Codex/[^/]+/([^/]+)(?:/([^/]+))?", p)
    if m:
        slug = m.group(2) or m.group(1)
        return (slug + " · codex", p, is_wt)
    if p.startswith(HOME + "/"):
        rel = p[len(HOME) + 1 :]
        if rel.startswith("Library/Application Support/Claude"):
            return ("claude scratch", p, is_wt)
        if rel.startswith("Downloads/"):
            return ("downloads/" + rel.split("/")[1], p, is_wt)
        segs = rel.split("/")
        name = f"{segs[0]}/{segs[1]}" if segs[0] in CONTAINER_DIRS and len(segs) > 1 else segs[0]
        return (name, p, is_wt)
    m = re.match(r"/(?:home|Users)/[^/]+(?:/([^/]+))?", p)
    if m:  # another user's or machine's home folder
        return ((m.group(1) or "~") + " · remote", p, is_wt)
    return (p.rsplit("/", 1)[-1], p, is_wt)


def main() -> None:
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", type=Path, default=DEFAULT_DB)
    ap.add_argument("--out", type=Path, default=HERE / "data.json")
    ap.add_argument("--tz", default=os.environ.get("TOKENBURN_TZ", "America/Los_Angeles"))
    ap.add_argument("--subs", type=Path, default=DEFAULT_SUBS)
    args = ap.parse_args()

    tz = ZoneInfo(args.tz)
    subs = load_subscriptions(args.subs)
    CONTAINER_DIRS.update(map(str, subs.pop("container_dirs")))
    REMOTE_HOMES.update(subs.pop("remote_homes"))
    acct_idx = index_accounts(subs["plans"])
    con = sqlite3.connect(f"file:{args.db}?mode=ro", uri=True)
    con.row_factory = sqlite3.Row

    tasks: dict[tuple[str, str], str] = {}
    try:
        for r in con.execute("SELECT session_id, provider, task_category FROM session_classifications"):
            tasks[(r["session_id"], r["provider"])] = r["task_category"]
        for r in con.execute("SELECT session_id, provider, task_category FROM session_overrides"):
            tasks[(r["session_id"], r["provider"])] = r["task_category"]
    except sqlite3.OperationalError:
        pass

    daily = defaultdict(lambda: [0, 0, 0, 0, 0.0, 0])  # in, out, cw, cr, cost, req
    hourly = defaultdict(lambda: [0, 0.0, 0])  # tokens, cost, req
    sessions: dict[tuple[str, str], dict] = {}
    key_sessions: dict[tuple, set] = defaultdict(set)
    models: dict[str, dict] = {}
    proj_idx: dict[str, int] = {}
    proj_cache: dict[str | None, tuple[str, str, bool]] = {}
    fixed_inclusive = 0

    # A ledger last written by an older version has no account_id column yet.
    cols = {r["name"] for r in con.execute("PRAGMA table_info(usage_events)")}
    acct_col = "account_id" if "account_id" in cols else "NULL AS account_id"
    q = f"""SELECT provider, {acct_col}, model, session_id, project_path, timestamp_start, timestamp_end,
                  local_date, input_tokens, output_tokens, cache_creation_tokens,
                  cache_read_tokens, reasoning_tokens, total_tokens, request_count,
                  estimated_cost_usd
           FROM usage_events ORDER BY timestamp_start, id"""
    n = 0
    for r in con.execute(q):
        n += 1
        prov = r["provider"]
        model = r["model"] or "unknown"
        fam = family_of(model)
        i = r["input_tokens"] or 0
        o = r["output_tokens"] or 0
        cw = r["cache_creation_tokens"] or 0
        cr = r["cache_read_tokens"] or 0
        rt = r["reasoning_tokens"] or 0
        # Older Codex rows were stored with OpenAI semantics: cached tokens are a
        # subset of input (total = input + output). Make input exclusive so that
        # input + output + cache_write + cache_read never double counts.
        if cr and cr <= i and r["total_tokens"] in (i + o, i + o + rt):
            i -= cr
            fixed_inclusive += 1
        tot = i + o + cw + cr
        cost = r["estimated_cost_usd"] or 0.0
        req = r["request_count"] or 1
        date = r["local_date"]

        try:
            ts = datetime.fromisoformat(r["timestamp_start"].replace("Z", "+00:00"))
            if ts.tzinfo is None:
                ts = ts.replace(tzinfo=UTC)
            lt = ts.astimezone(tz)
            hour_key = (lt.date().isoformat(), lt.hour)
            iso_local = lt.isoformat(timespec="minutes")
        except (ValueError, AttributeError):
            hour_key = None
            iso_local = None

        models.setdefault(model, {"model": model, "family": fam})
        if r["project_path"] not in proj_cache:
            proj_cache[r["project_path"]] = normalize_project(r["project_path"])
        pname, cpath, is_wt = proj_cache[r["project_path"]]
        pi = proj_idx.setdefault(pname, len(proj_idx))

        sid = r["session_id"] or f"nosession:{prov}:{date}"
        s = sessions.get((sid, prov))
        if s is None:
            s = sessions[(sid, prov)] = {
                "id": sid, "provider": prov, "worktree": False,
                "start": iso_local, "end": iso_local, "date": date,
                "in": 0, "out": 0, "cw": 0, "cr": 0, "cost": 0.0, "req": 0, "unpriced": 0,
                "_keys": defaultdict(lambda: [0.0, 0]), "_models": defaultdict(float), "_proj": defaultdict(float), "_fams": defaultdict(float),
                "task": tasks.get((sid, prov), "unclassified"),
            }
        weight = cost or tot * 1e-9  # unpriced rows still count, just lightly
        s["in"] += i
        s["out"] += o
        s["cw"] += cw
        s["cr"] += cr
        s["cost"] += cost
        s["req"] += req
        if not cost and tot:
            s["unpriced"] += tot
        s["_models"][model] += weight
        s["_proj"][(pi, cpath)] += weight
        s["_fams"][fam] += cost
        s["worktree"] = s["worktree"] or is_wt
        if iso_local:
            if not s["start"] or iso_local < s["start"]:
                s["start"] = iso_local
                s["date"] = date
            if not s["end"] or iso_local > s["end"]:
                s["end"] = iso_local

        # Each event keeps its own project, so per-project totals are exact.
        # Account: -1 when unknown, -2 when known but on none of the plans.
        acct = acct_idx.get(r["account_id"], -2) if r["account_id"] else -1
        key = (date, prov, model, pi, acct)
        key_sessions[key].add((sid, prov))
        s["_keys"][key][0] += cost
        s["_keys"][key][1] += tot
        d = daily[key]
        for k, v in enumerate((i, o, cw, cr, cost, req)):
            d[k] += v
        if hour_key:
            h = hourly[(*hour_key, prov, pi, fam)]
            for k, v in enumerate((tot, cost, req)):
                h[k] += v

    now = datetime.now(tz)
    last_day = max([now.date().isoformat(), *(k[0] for k in daily)])
    fees, periods = split_fees(
        daily, list(proj_idx), subs["plans"], subs["charges"], datetime.fromisoformat(last_day).date(),
        key_sessions,
    )

    sess_out = []
    for s in sessions.values():
        ms = s.pop("_models")
        top = max(ms.items(), key=lambda kv: kv[1])[0]
        projs = s.pop("_proj")
        (main_pi, main_path) = max(projs.items(), key=lambda kv: kv[1])[0]
        fams = s.pop("_fams")
        s["model"] = top
        s["family"] = family_of(top)
        s["models"] = len(ms)
        s["project"] = main_pi
        s["path"] = main_path
        s["projects"] = sorted({k[0] for k in projs})
        s["fams"] = {f: round(c, 4) for f, c in fams.items()}
        s["cost"] = round(s["cost"], 4)
        # A session's part of each daily row carries the same part of its fee.
        fee = [0.0, 0.0]
        for key, (cost, tok) in s.pop("_keys").items():
            d = daily[key]
            part = cost / d[4] if d[4] else tok / (sum(d[:4]) or 1)
            for j in (0, 1):
                fee[j] += fees[key][j] * part if key in fees else 0
        s["fee"], s["fee_other"] = round(fee[0], 5), round(fee[1], 5)
        sess_out.append(s)
    sess_out.sort(key=lambda s: s["start"] or "")

    out = {
        "generated_at": now.isoformat(timespec="seconds"),
        "timezone": args.tz,
        "events": n,
        **subs,
        "models": sorted(models.values(), key=lambda m: m["model"]),
        "projects": list(proj_idx),
        # [date, provider, model, project_idx, in, out, cw, cr, cost, req, account,
        #  subscription fee paid by you, fee paid by others]
        "daily": [[*k[:4], *v[:4], round(v[4], 4), v[5], k[4],
                   *(round(f, 5) for f in fees.get(k, (0, 0)))] for k, v in sorted(daily.items())],
        # [date, hour, provider, project_idx, family, tokens, cost, req]
        "hourly": [[*k, v[0], round(v[1], 4), v[2]] for k, v in sorted(hourly.items())],
        "sessions": sess_out,
        "fees": periods,
    }
    args.out.write_text(json.dumps(out, separators=(",", ":")))
    print(f"wrote {args.out} — {n} events ({fixed_inclusive} codex rows de-duplicated), "
          f"{len(sess_out)} sessions, {len(out['daily'])} day×model rows, "
          f"{len(subs['plans'])} plans, {len(subs['charges'])} charges")


if __name__ == "__main__":
    main()
