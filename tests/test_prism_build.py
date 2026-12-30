from __future__ import annotations

import importlib.util
import json
import sqlite3
import sys
from datetime import date
from pathlib import Path

ROOT = Path(__file__).parent.parent
spec = importlib.util.spec_from_file_location("prism_build_data", ROOT / "prism" / "build_data.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)


def test_example_subscriptions_load():
    subs = mod.load_subscriptions(ROOT / "examples" / "subscriptions.example.yaml")
    assert [p["id"] for p in subs["plans"]] == ["claude", "claude-work", "chatgpt"]
    assert subs["charges"][0] == {
        "date": "2026-01-09", "vendor": "OpenAI", "plan": "ChatGPT subscription",
        "usd": 0.0, "note": "free trial",
    }
    assert subs["api_credits"]["grants"][1]["expires"] == "2026-03-15"
    assert subs["container_dirs"] == ["clients"]
    assert subs["remote_homes"] == {"/home/dev": "server"}


def test_missing_subscriptions_file_is_fine(tmp_path):
    subs = mod.load_subscriptions(tmp_path / "none.yaml")
    assert not any(subs.values())


def test_container_dirs_name_projects_by_two_segments(monkeypatch):
    monkeypatch.setattr(mod, "HOME", "/Users/dev")
    path = "/Users/dev/clients/acme/src"
    assert mod.normalize_project(path)[0] == "clients"
    monkeypatch.setattr(mod, "CONTAINER_DIRS", mod.CONTAINER_DIRS | {"clients"})
    assert mod.normalize_project(path)[0] == "clients/acme"


def test_project_names_for_linux_and_remote_homes(monkeypatch):
    monkeypatch.setattr(mod, "HOME", "/home/dev")
    monkeypatch.setattr(mod, "REMOTE_HOMES", {"/home/a/al/alice": "server"})
    assert mod.normalize_project("/home/dev/app/src")[0] == "app"
    assert mod.normalize_project("/home/dev")[0] == "~ home"
    assert mod.normalize_project("/home/a/al/alice/app/x")[0] == "app · server"
    assert mod.normalize_project("/home/a/al/alice")[0] == "~ · server"
    assert mod.normalize_project("/home/bob/app/x")[0] == "app · remote"


def test_daily_rows_carry_the_account_but_not_its_id(tmp_path, monkeypatch):
    from tokenburn.db import open_db

    db_path = tmp_path / "ledger.sqlite"
    open_db(db_path).conn.close()
    con = sqlite3.connect(db_path)
    for i, account in enumerate(["org-work", "org-other", None]):
        con.execute(
            "INSERT INTO usage_events (id, provider, tool, account_id, model, session_id, timestamp_start,"
            " timezone, local_date, input_tokens, total_tokens, source_type, source_parser, confidence, created_at)"
            " VALUES (?, 'claude_code', 'claude_code', ?, 'claude-x', 's', '2026-05-10T12:00:00+00:00',"
            " 'UTC', '2026-05-10', 1, 1, 'x', 'x', 'x', 'x')",
            (str(i), account),
        )
    con.commit()
    con.close()
    subs = tmp_path / "subs.json"
    subs.write_text(json.dumps({"plans": [{"id": "work", "accounts": ["org-work"]}]}))
    out = tmp_path / "data.json"
    monkeypatch.setattr(sys, "argv", ["x", "--db", str(db_path), "--out", str(out), "--subs", str(subs)])
    mod.main()
    data = json.loads(out.read_text())
    assert data["plans"][0]["accounts"] == [0]
    assert sorted(r[10] for r in data["daily"]) == [-2, -1, 0]
    assert "org-" not in out.read_text()


OWN = {"id": "own", "name": "Own", "vendor": "V", "usd_per_month": 30, "renew_day": 10, "paid_by": "you",
       "providers": ["claude_code"], "accounts": [0], "exclude_projects": "^work"}
WORK = {"id": "work", "name": "Work", "vendor": "V", "usd_per_month": 25, "renew_day": 1, "paid_by": "Corp",
        "providers": ["claude_code"], "accounts": [1], "projects": "^work"}


def _row(cost, tokens=0):
    return [tokens, 0, 0, 0, cost, 1]


def _split(daily, charges, today, plans=(OWN, WORK)):
    fees, periods = mod.split_fees(daily, ["game", "work-app"], list(plans), charges, today)
    return {k: [round(x, 4) for x in v] for k, v in fees.items()}, periods


def test_fee_is_split_by_usage_within_each_period():
    game, app = ("2026-05-12", "claude_code", "m", 0, 0), ("2026-05-20", "claude_code", "m", 1, 0)
    later = ("2026-06-10", "claude_code", "m", 0, 0)
    charges = [{"date": "2026-05-10", "vendor": "V", "plan": "Old name", "usd": 20.0},
               {"date": "2026-06-10", "vendor": "V", "plan": "Own", "usd": 30.0}]
    fees, _ = _split({game: _row(3.0), app: _row(1.0), later: _row(9.0)}, charges, date(2026, 7, 9))
    assert fees == {game: [15.0, 0], app: [5.0, 0], later: [30.0, 0]}


def test_running_period_counts_days_so_far_and_missing_renewal_uses_the_price():
    key = ("2026-06-12", "claude_code", "m", 0, 0)
    charges = [{"date": "2026-05-10", "vendor": "V", "plan": "Own", "usd": 20.0}]
    fees, periods = _split({key: _row(1.0)}, charges, date(2026, 6, 12))
    assert fees == {key: [3.0, 0]}  # 3 of 30 days of $30
    assert [(p["start"], p["est"], p["used"]) for p in periods] == [
        ("2026-05-10", False, False), ("2026-06-10", True, True),
    ]


def test_plan_change_ends_the_period_and_free_months_do_not():
    charges = [{"date": "2026-05-10", "vendor": "V", "plan": "Own", "usd": 20.0},
               {"date": "2026-05-15", "vendor": "V", "plan": "Trial", "usd": 0.0},
               {"date": "2026-05-25", "vendor": "V", "plan": "Own", "usd": 100.0},
               {"date": "2026-05-26", "vendor": "V", "plan": "Credits", "usd": 5.0, "covers": None}]
    periods = mod.fee_periods(OWN, [OWN, WORK], charges, date(2026, 5, 10), date(2026, 6, 1))
    assert [(str(p["start"]), str(p["end"]), p["usd"]) for p in periods] == [
        ("2026-05-10", "2026-05-24", 20.0), ("2026-05-25", "2026-06-24", 100.0),
    ]


def test_plans_paid_by_others_are_kept_apart():
    known = ("2026-05-31", "claude_code", "m", 0, 1)  # work account, own project
    guessed = ("2026-05-31", "claude_code", "m", 1, -1)  # no account, work project
    other = ("2026-05-31", "claude_code", "m", 1, -2)  # an account on no plan
    fees, _ = _split({known: _row(1.0), guessed: _row(4.0), other: _row(9.0)}, [], date(2026, 5, 31), [WORK])
    assert fees == {known: [0, 5.0], guessed: [0, 20.0]}


def test_unpriced_usage_is_split_by_tokens():
    a, b = ("2026-05-31", "claude_code", "m", 0, 1), ("2026-05-31", "claude_code", "m", 1, 1)
    fees, _ = _split({a: _row(0.0, 100), b: _row(0.0, 400)}, [], date(2026, 5, 31), [WORK])
    assert fees == {a: [0, 5.0], b: [0, 20.0]}


def test_unpriced_model_beside_priced_ones_uses_the_average_price():
    a, b = ("2026-05-31", "claude_code", "m", 0, 1), ("2026-05-31", "claude_code", "new", 0, 1)
    fees, _ = _split({a: _row(8.0, 400), b: _row(0.0, 100)}, [], date(2026, 5, 31), [WORK])
    assert fees == {a: [0, 20.0], b: [0, 5.0]}


def test_cycles_report_their_usage_and_sessions():
    a, b, late = [(d, "claude_code", "m", 0, 0) for d in ("2026-05-12", "2026-05-13", "2026-06-11")]
    charges = [{"date": "2026-05-10", "vendor": "V", "plan": "Old name", "usd": 20.0}]
    seen = {a: {"s1", "s2"}, b: {"s2"}, late: {"s3"}}
    _, cycles = mod.split_fees({a: _row(3.0, 10), b: _row(1.0, 5), late: _row(9.0, 7)}, ["game"],
                               [OWN], charges, date(2026, 6, 12), seen)
    assert [(c["id"], c["label"], c["cost"], c["tokens"], c["sessions"]) for c in cycles] == [
        ("own", "Old name", 4.0, 15, 2), ("own", "Own", 9.0, 7, 1),
    ]


def test_free_months_are_cycles_of_their_own_when_nothing_was_paid():
    charges = [{"date": "2026-04-10", "vendor": "V", "plan": "Trial", "usd": 0.0, "list_usd": 20.0},
               {"date": "2026-05-05", "vendor": "V", "plan": "Own", "usd": 30.0}]
    cycles = mod.fee_periods(OWN, [OWN], charges, date(2026, 4, 10), date(2026, 5, 6))
    assert [(str(c["start"]), str(c["end"]), c["usd"], c["list_usd"]) for c in cycles] == [
        ("2026-04-10", "2026-05-04", 0.0, 20.0), ("2026-05-05", "2026-06-04", 30.0, 0.0),
    ]


def test_unbilled_plan_gets_free_cycles():
    plan = {**WORK, "paid_by": "not billed"}
    key = ("2026-05-31", "claude_code", "m", 0, 1)
    fees, cycles = _split({key: _row(1.0)}, [], date(2026, 5, 31), [plan])
    assert fees == {} and [(c["usd"], c["list_usd"], c["cost"]) for c in cycles] == [(0.0, 25, 1.0)]
