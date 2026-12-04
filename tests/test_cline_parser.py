from __future__ import annotations

import json
from datetime import date
from pathlib import Path

from tokenburn.adapters.cline import ClineAdapter
from tokenburn.config import ProviderConfig
from tokenburn.models import Confidence, DateRange

TS = 1_780_000_000_000  # 2026-05-28 UTC, epoch ms
RANGE = DateRange(start=date(2026, 1, 1), end=date(2026, 12, 31))


def _asst(msg_id, ts, inp, out, cr, cw=0, provider="openai-codex", model="gpt-test"):
    return {
        "id": msg_id,
        "role": "assistant",
        "ts": ts,
        "content": [{"type": "text", "text": "synthetic"}],
        "modelInfo": {"id": model, "provider": provider},
        "metrics": {
            "inputTokens": inp,
            "outputTokens": out,
            "cacheReadTokens": cr,
            "cacheWriteTokens": cw,
            "cost": 9.99,
        },
    }


def _write(path: Path, data: dict) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(json.dumps(data))


def _session(root: Path, sid: str, *, imported: bool = False, cwd: str = "/tmp/demo-proj"):
    meta = {"session_id": sid, "cwd": cwd, "provider": "openai-codex", "model": "gpt-test"}
    meta["metadata"] = {"importedFrom": {"tool": "claude-code"}} if imported else {}
    _write(root / sid / f"{sid}.json", meta)
    return root / sid


def _messages(path: Path, session_id: str, messages: list, parent: str | None = None) -> None:
    origin = {"source": "desktop", "mode": "team" if parent else "user"}
    if parent:
        origin["parentThreadId"] = parent
    doc = {"version": 1, "agent": "teammate" if parent else "lead", "sessionId": session_id}
    _write(path, {**doc, "origin": origin, "messages": messages})


def _adapter(cfg, root: Path) -> tuple[ClineAdapter, object]:
    adapter = ClineAdapter(cfg, ProviderConfig(enabled=True, source="local", paths=[str(root)]))
    (source,) = adapter.discover()
    return adapter, source


def test_cline_dedupes_teammate_snapshots_and_splits_cache(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_1_aaaaa"
    d = _session(root, sid)
    _messages(
        d / f"{sid}.messages.json",
        sid,
        [
            {"id": "u1", "role": "user", "ts": TS, "content": "synthetic"},
            _asst("msg_lead1", TS, 1000, 50, 800),
        ],
    )
    shared = _asst("msg_team1", TS + 1000, 500, 20, 0, provider="zhipuai", model="glm-test")
    _messages(d / "worker__aaa.messages.json", f"{sid}__worker", [shared], parent=sid)
    later = _asst("msg_team2", TS + 2000, 300, 10, 100)
    _messages(d / "worker__bbb.messages.json", f"{sid}__worker", [shared, later], parent=sid)

    adapter, source = _adapter(cfg, root)
    events = list(adapter.parse(source, RANGE))

    assert len(events) == 3
    by_id = {e.conversation_id: e for e in events if e.conversation_id != sid}
    lead = next(e for e in events if e.conversation_id == sid)
    assert lead.input_tokens == 200
    assert lead.cache_read_tokens == 800
    assert lead.cache_creation_tokens == 0
    assert lead.output_tokens == 50
    assert lead.total_tokens == 1050
    assert lead.model == "gpt-test"
    assert lead.model_alias == "openai-codex/gpt-test"
    assert lead.estimated_cost_usd is None
    assert lead.confidence is Confidence.EXACT_FROM_PROVIDER_LOG
    assert lead.project_path == "/tmp/demo-proj"
    assert {e.session_id for e in events} == {sid}
    assert set(by_id) == {f"{sid}__worker"}
    assert sum(e.input_tokens for e in events) == 200 + 500 + 200
    assert any(e.model_alias == "zhipuai/glm-test" for e in events)

    # Ids are stable across rescans.
    assert [e.id for e in adapter.parse(source, RANGE)] == [e.id for e in events]


def test_cline_exclusive_cache_records_keep_input(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_2_bbbbb"
    d = _session(root, sid)
    _messages(d / f"{sid}.messages.json", sid, [_asst("msg_x", TS, 10, 5, 4000, cw=200)])

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    assert event.input_tokens == 10
    assert event.cache_read_tokens == 4000
    assert event.cache_creation_tokens == 200
    assert event.total_tokens == 4215


def test_cline_skips_imported_sessions_and_out_of_range(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    imported = _session(root, "1700000000000_ccccc", imported=True)
    _messages(imported / "1700000000000_ccccc.messages.json", "x", [_asst("m1", TS, 9, 9, 0)])
    sid = "session_3_ddddd"
    d = _session(root, sid)
    _messages(d / f"{sid}.messages.json", sid, [_asst("m2", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    assert [e.session_id for e in adapter.parse(source, RANGE)] == [sid]
    june = DateRange(start=date(2026, 6, 1), end=date(2026, 6, 30))
    assert list(adapter.parse(source, june)) == []


def test_cline_redacts_project_paths(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    cfg.privacy.hash_project_paths = True
    root = tmp_path / "sessions"
    sid = "session_4_eeeee"
    d = _session(root, sid)
    _messages(d / f"{sid}.messages.json", sid, [_asst("m1", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    assert event.project_path is None
    assert event.project_hash


def test_cline_skips_non_list_messages_file(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_5_fffff"
    d = _session(root, sid)
    _write(d / f"{sid}.messages.json", {"sessionId": sid, "messages": 5})
    _messages(d / "worker__a.messages.json", "w", [_asst("m1", TS, 9, 9, 0)], parent=sid)
    _write(d / "worker__b.messages.json", {"sessionId": "w", "messages": {"a": 1}})

    adapter, source = _adapter(cfg, root)
    assert [e.conversation_id for e in adapter.parse(source, RANGE)] == ["w"]


def test_cline_non_dict_metadata_skips_only_that_session(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    bad = "session_6_aaaaa"
    _write(root / bad / f"{bad}.json", {"session_id": bad, "metadata": ["importedFrom"]})
    _messages(root / bad / f"{bad}.messages.json", bad, [_asst("m1", TS, 9, 9, 0)])
    good = "session_6_bbbbb"
    d = _session(root, good)
    _messages(d / f"{good}.messages.json", good, [_asst("m1", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    assert [e.session_id for e in adapter.parse(source, RANGE)] == [good]


def test_cline_non_dict_model_info_and_origin(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_7_ccccc"
    d = _session(root, sid)
    msg = _asst("m1", TS, 9, 9, 0)
    msg["modelInfo"] = "gpt-x"
    _write(d / f"{sid}.messages.json", {"sessionId": sid, "origin": 7, "messages": [msg]})

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    # Falls back to the session metadata's model and provider.
    assert event.model == "gpt-test"
    assert event.model_alias == "openai-codex/gpt-test"


def test_cline_non_dict_metrics_record_skipped(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_8_ddddd"
    d = _session(root, sid)
    bad = _asst("m1", TS, 9, 9, 0)
    bad["metrics"] = [1, 2]
    _messages(d / f"{sid}.messages.json", sid, [bad, _asst("m2", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    assert [e.output_tokens for e in adapter.parse(source, RANGE)] == [9]


def test_cline_non_str_cwd_is_ignored(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_9_eeeee"
    d = _session(root, sid, cwd=5)
    _messages(d / f"{sid}.messages.json", sid, [_asst("m1", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    assert event.project_path is None
    assert event.project_hash is None


def test_cline_bad_token_values_skip_only_that_record(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_10_fffff"
    d = _session(root, sid)
    bad_values = [float("inf"), float("-inf"), float("nan"), 1e400, 1e300, 10**30, True, "x"]
    msgs = [_asst(f"bad{i}", TS, v, 9, 0) for i, v in enumerate(bad_values)]
    msgs.append(_asst("bad_out", TS, 9, float("inf"), 0))
    msgs.append(_asst("bad_cache", TS, 9, 9, float("nan")))
    msgs.append(_asst("good", TS, 12.0, 3, 0))
    _messages(d / f"{sid}.messages.json", sid, msgs)

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    assert (event.input_tokens, event.output_tokens, event.total_tokens) == (12, 3, 15)


def test_cline_bad_timestamps_skipped(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_11_aaaaa"
    d = _session(root, sid)
    msgs = [
        _asst(f"t{i}", ts, 9, 9, 0)
        for i, ts in enumerate([float("inf"), float("nan"), 1e400, 10**30, True, "123"])
    ]
    msgs.append(_asst("ok", TS, 9, 9, 0))
    _messages(d / f"{sid}.messages.json", sid, msgs)

    adapter, source = _adapter(cfg, root)
    assert len(list(adapter.parse(source, RANGE))) == 1


def test_cline_marks_seen_only_after_accepting(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    sid = "session_12_bbbbb"
    d = _session(root, sid)
    # The lead copy is unusable (bad ts, then out of range, then bad tokens);
    # the teammate snapshots carry the valid copy, which must still count.
    _messages(
        d / f"{sid}.messages.json",
        sid,
        [
            _asst("dup", "not-a-ts", 9, 9, 0),
            _asst("dup", 1_000_000_000_000, 9, 9, 0),
            _asst("dup", TS, float("inf"), 9, 0),
        ],
    )
    _messages(d / "worker__a.messages.json", "w", [_asst("dup", TS, 7, 2, 0)], parent=sid)
    _messages(d / "worker__b.messages.json", "w", [_asst("dup", TS, 7, 2, 0)], parent=sid)

    adapter, source = _adapter(cfg, root)
    (event,) = adapter.parse(source, RANGE)
    assert (event.input_tokens, event.output_tokens, event.conversation_id) == (7, 2, "w")


def test_cline_one_bad_session_does_not_abort_scan(tmp_app_config, tmp_path):
    cfg, _ = tmp_app_config
    root = tmp_path / "sessions"
    bad = "session_13_aaaaa"
    _write(root / bad / f"{bad}.json", {"session_id": {"x": 1}, "cwd": ["a"], "metadata": None})
    (root / bad / f"{bad}.messages.json").write_text("[1, 2, 3]")
    _write(
        root / bad / "w.messages.json",
        {"sessionId": 3, "messages": [None, 1, "x", {"role": "assistant", "id": {"a": 1}}]},
    )
    good = "session_13_bbbbb"
    d = _session(root, good)
    _messages(d / f"{good}.messages.json", good, [_asst("m1", TS, 9, 9, 0)])

    adapter, source = _adapter(cfg, root)
    assert [e.session_id for e in adapter.parse(source, RANGE)] == [good]
