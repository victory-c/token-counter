from __future__ import annotations

import importlib.util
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
