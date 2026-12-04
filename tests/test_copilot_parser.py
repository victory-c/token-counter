from __future__ import annotations

import json
from datetime import UTC, date, datetime
from pathlib import Path

from tokenburn.adapters.copilot import CopilotAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

T0 = int(datetime(2026, 8, 26, 17, 0, tzinfo=UTC).timestamp() * 1000)
RANGE = DateRange(start=date(2026, 8, 1), end=date(2026, 8, 31))


def _request(request_id: str, ts: int) -> dict:
    return {
        "requestId": request_id,
        "timestamp": ts,
        "modelId": "copilot/auto",
        "message": {"text": "SECRET-PROMPT-TEXT"},
    }


def _result(*rounds: tuple[str, int | None]) -> dict:
    return {
        "metadata": {
            "promptTokens": 999,
            "resolvedModel": "fallback-model",
            "toolCallRounds": [
                {"modelId": m, **({"thinking": {"tokens": t}} if t is not None else {})}
                for m, t in rounds
            ],
        }
    }


def _write_oplog(path: Path, session_id: str) -> None:
    ops = [
        {"kind": 0, "v": {"version": 3, "sessionId": session_id, "requests": []}},
        {"kind": 2, "k": ["requests"], "v": [_request("req-a", T0)]},
        {"kind": 1, "k": ["requests", 0, "promptTokens"], "v": 1000},
        {"kind": 1, "k": ["requests", 0, "completionTokens"], "v": 50},
        # A later patch overwrites earlier values: last write wins.
        {"kind": 1, "k": ["requests", 0, "promptTokens"], "v": 4000},
        {"kind": 1, "k": ["requests", 0, "completionTokens"], "v": 300},
        {
            "kind": 1,
            "k": ["requests", 0, "result"],
            "v": _result(("model-x", 10), ("model-x", 20), ("model-y", None)),
        },
        # A request that was pushed, then removed by a truncating splice.
        {"kind": 2, "k": ["requests"], "v": [_request("req-dropped", T0 + 1000)]},
        {"kind": 2, "k": ["requests"], "v": [_request("req-b", T0 + 2000)], "i": 1},
        {"kind": 1, "k": ["requests", 1, "promptTokens"], "v": 7000},
        {"kind": 1, "k": ["requests", 1, "completionTokens"], "v": 80},
        {"kind": 1, "k": ["requests", 1, "result"], "v": _result()},
        # Out-of-range request.
        {"kind": 2, "k": ["requests"], "v": [_request("req-old", T0 - 40 * 86_400_000)]},
        {"kind": 1, "k": ["requests", 2, "promptTokens"], "v": 5},
    ]
    path.write_text("\n".join(json.dumps(op) for op in ops) + "\n")


def _user_dir(tmp_path: Path) -> Path:
    user = tmp_path / "Code" / "User"
    chat = user / "workspaceStorage" / "abc123" / "chatSessions"
    chat.mkdir(parents=True)
    (chat.parent / "workspace.json").write_text(json.dumps({"folder": "file:///tmp/my%20proj"}))
    _write_oplog(chat / "sess-1.jsonl", "sess-1")
    # Empty shell session: no requests.
    (chat / "sess-empty.jsonl").write_text(
        json.dumps({"kind": 0, "v": {"sessionId": "e", "requests": []}}) + "\n"
    )
    return user


def _adapter(cfg, user: Path) -> CopilotAdapter:
    return CopilotAdapter(cfg, ProviderConfig(enabled=True, source="local_logs", paths=[str(user)]))


def test_copilot_oplog_replay(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    adapter = _adapter(cfg, _user_dir(tmp_path))
    [src] = adapter.discover()
    assert src.exists and src.kind == "vscode_chat_sessions"

    events = sorted(adapter.parse(src, RANGE), key=lambda e: e.timestamp_start)
    assert len(events) == 2
    a, b = events

    assert a.model == "model-x"  # most frequent round model behind copilot/auto
    assert a.model_alias == "copilot/auto"
    assert a.input_tokens == 4000 and a.output_tokens == 300
    assert a.reasoning_tokens == 30
    assert a.total_tokens == 4300
    assert a.cache_read_tokens is None and a.cache_creation_tokens is None
    assert a.request_count == 3
    assert a.session_id == "sess-1"
    assert a.project_path == "/tmp/my proj"
    assert a.confidence is Confidence.ESTIMATED_FROM_SESSION_SUMMARY

    assert b.model == "fallback-model"  # no rounds: metadata.resolvedModel
    assert b.request_count == 1 and b.reasoning_tokens is None
    assert b.input_tokens == 7000 and b.output_tokens == 80


def test_copilot_ids_stable_and_deduped_across_files(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    user = _user_dir(tmp_path)
    adapter = _adapter(cfg, user)
    [src] = adapter.discover()
    first = {e.id for e in adapter.parse(src, RANGE)}

    # An older JSON snapshot of the same session in an empty-window store.
    snap_dir = user / "globalStorage" / "emptyWindowChatSessions"
    snap_dir.mkdir(parents=True)
    req = {**_request("req-a", T0), "promptTokens": 1, "completionTokens": 1}  # stale
    (snap_dir / "sess-1.json").write_text(json.dumps({"sessionId": "sess-1", "requests": [req]}))

    second = list(adapter.parse(src, RANGE))
    assert len(second) == len({e.id for e in second}) == 2
    assert {e.id for e in second} == first
    # The live op-log wins over the stale snapshot.
    assert sorted(e.input_tokens for e in second) == [4000, 7000]


def test_copilot_privacy_redacts_project(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    cfg.privacy.hash_project_paths = True
    adapter = _adapter(cfg, _user_dir(tmp_path))
    [src] = adapter.discover()
    events = list(adapter.parse(src, RANGE))
    assert all(e.project_path is None and e.project_hash for e in events)
    assert not any("SECRET-PROMPT-TEXT" in json.dumps(e.to_row(), default=str) for e in events)


def _single_session(tmp_path: Path, name: str, lines: list[str]) -> Path:
    user = tmp_path / "Code" / "User"
    chat = user / "globalStorage" / "emptyWindowChatSessions"
    chat.mkdir(parents=True, exist_ok=True)
    (chat / name).write_text("\n".join(lines) + "\n")
    return user


def test_copilot_truncated_oplog_keeps_state(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    ops = [
        {"kind": 0, "v": {"sessionId": "s", "requests": []}},
        {"kind": 2, "k": ["requests"], "v": [_request("req-a", T0)]},
        {"kind": 1, "k": ["requests", 0, "promptTokens"], "v": 100},
        {"kind": 1, "k": ["requests", 0, "completionTokens"], "v": 10},
    ]
    lines = [json.dumps(op) for op in ops]
    lines.insert(3, "not json at all")  # malformed line in the middle
    lines.insert(4, json.dumps({"kind": 1, "k": ["requests", 9, "x"], "v": 1}))  # bad path
    lines.append('{"kind": 1, "k": ["requests", 0, "completionTo')  # truncated tail
    adapter = _adapter(cfg, _single_session(tmp_path, "s.jsonl", lines))
    [src] = adapter.discover()
    [ev] = list(adapter.parse(src, RANGE))
    assert ev.input_tokens == 100 and ev.output_tokens == 10


def test_copilot_bad_request_shapes_are_skipped(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    good = {**_request("req-good", T0), "promptTokens": 5, "completionTokens": 1}
    bad = [
        {**_request("r1", T0), "promptTokens": 5, "result": "oops"},
        {**_request("r2", T0), "promptTokens": 5, "result": {"metadata": ["x"]}},
        {
            **_request("r3", T0),
            "promptTokens": 5,
            "modelId": ["not", "a", "string"],
            "result": {"metadata": {"toolCallRounds": {"a": 1}, "resolvedModel": 7}},
        },
        {
            **_request("r4", T0),
            "promptTokens": 5,
            "result": {
                "metadata": {
                    "toolCallRounds": [{"modelId": ["x"], "thinking": "lots"}, "junk"],
                }
            },
        },
        {**_request("r5", T0), "requestId": {"x": 1}, "promptTokens": True},
    ]
    state = {"sessionId": ["bad"], "requests": [good, *bad]}
    user = _single_session(tmp_path, "s.json", [json.dumps(state)])
    adapter = _adapter(cfg, user)
    [src] = adapter.discover()
    events = list(adapter.parse(src, RANGE))
    # good + r1..r4; r5 has no usable usage (a bool is not a token count).
    assert [e.input_tokens for e in events] == [5] * 5
    assert all(e.session_id == "s" for e in events)  # non-string sessionId -> file stem
    assert all(e.model in {"copilot/auto", None} for e in events)

    # A non-list "requests" yields nothing rather than raising.
    (user / "globalStorage" / "emptyWindowChatSessions" / "s.json").write_text(
        json.dumps({"sessionId": "s", "requests": 42})
    )
    assert list(adapter.parse(src, RANGE)) == []


def test_copilot_null_prompt_tokens_falls_back_to_metadata(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    req = {
        **_request("req-a", T0),
        "promptTokens": None,
        "completionTokens": None,
        "result": {"metadata": {"promptTokens": 321, "outputTokens": 12}},
    }
    user = _single_session(tmp_path, "s.json", [json.dumps({"sessionId": "s", "requests": [req]})])
    adapter = _adapter(cfg, user)
    [src] = adapter.discover()
    [ev] = list(adapter.parse(src, RANGE))
    assert ev.input_tokens == 321 and ev.output_tokens == 12
