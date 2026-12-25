"""The Claude Code hook says when the person last prompted (task 8559f395).

A background task's notification fires ``UserPromptSubmit`` like a prompt
of the person (measured on Claude Code 2.1.353, 21 December 2026), so the
server cannot take every prompt as the person's. The hook reads the turn's
origin from the transcript when the turn ends, and sends the time of the
person's last prompt with the wait. The transcript lines below are cut from
real ones of that release, with their text replaced.
"""

from __future__ import annotations

import io
import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from pydantic import BaseModel

from agent_harness_adapters.hosts import claude_code
from agent_harness_adapters.hosts.claude_code import ADAPTER, person_prompt_at
from agent_harness_adapters.vocabulary import StartSource
from mycelium_cli import agent_host, session_hook
from mycelium_cli import session_sync as sync
from mycelium_core.operations.sessions import SessionOpenIn, SessionReportIn


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))


def _prompt(at: str, *, turn: str | None, kind: str | None, **extra: Any) -> dict[str, Any]:
    entry: dict[str, Any] = {
        "type": "user",
        "promptId": f"p-{at}",
        "timestamp": at,
        "message": {"role": "user", "content": "text"},
        "entrypoint": "cli",
        **extra,
    }
    if turn is not None:
        entry["turnOrigin"] = turn
    if kind is not None:
        entry["origin"] = {"kind": kind}
    return entry


def _transcript(tmp_path: Path, *entries: dict[str, Any]) -> str:
    p = tmp_path / "t.jsonl"
    p.write_text(
        "".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries), encoding="utf-8"
    )
    return str(p)


def test_the_last_prompt_of_the_person_wins_over_later_notifications(tmp_path: Path) -> None:
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"),
        _prompt("2026-12-21T05:10:00.000Z", turn="human", kind="human"),
        {"type": "assistant", "message": {"content": "ok"}},
        _prompt("2026-12-21T05:20:00.000Z", turn="task_notification", kind="task-notification"),
        _prompt("2026-12-21T05:25:00.000Z", turn="peer", kind="peer", isMeta=True),
    )
    assert person_prompt_at(path) == "2026-12-21T05:10:00.000Z"


def test_either_field_says_it_is_the_person(tmp_path: Path) -> None:
    older = _transcript(tmp_path, _prompt("2026-12-21T05:00:00.000Z", turn="human", kind=None))
    assert person_prompt_at(older) == "2026-12-21T05:00:00.000Z"
    newer = _transcript(tmp_path, _prompt("2026-12-21T06:00:00.000Z", turn=None, kind="human"))
    assert person_prompt_at(newer) == "2026-12-21T06:00:00.000Z"


def test_a_subagent_and_a_summary_are_not_the_person(tmp_path: Path) -> None:
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"),
        _prompt("2026-12-21T05:30:00.000Z", turn="human", kind="human", isSidechain=True),
        # A compaction's summary: a user entry with no origin and no prompt id.
        {"type": "user", "timestamp": "2026-12-21T05:40:00.000Z", "message": {"content": "s"}},
    )
    assert person_prompt_at(path) == "2026-12-21T05:00:00.000Z"


def test_only_notifications_in_reach_say_nothing(tmp_path: Path) -> None:
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:20:00.000Z", turn="task_notification", kind="task-notification"),
    )
    assert person_prompt_at(path) is None


def test_a_transcript_without_origins_takes_its_last_prompt_for_the_person(
    tmp_path: Path,
) -> None:
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:00:00.000Z", turn=None, kind=None),
        _prompt("2026-12-21T05:10:00.000Z", turn=None, kind=None),
    )
    assert person_prompt_at(path) == "2026-12-21T05:10:00.000Z"


def test_a_missing_or_cut_transcript_says_nothing(tmp_path: Path) -> None:
    assert person_prompt_at(str(tmp_path / "absent.jsonl")) is None
    assert person_prompt_at(None) is None
    p = tmp_path / "cut.jsonl"
    p.write_text('{"type":"user","timestamp":"2026-12-', encoding="utf-8")
    assert person_prompt_at(str(p)) is None


def test_the_waits_carry_it_and_the_start_says_so(tmp_path: Path) -> None:
    path = _transcript(tmp_path, _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"))
    base = {"session_id": "cc-1", "cwd": "/w", "transcript_path": path}
    stop = ADAPTER.parse_hook({**base, "hook_event_name": "Stop"})
    failed = ADAPTER.parse_hook({**base, "hook_event_name": "StopFailure"})
    blocked = ADAPTER.parse_hook(
        {**base, "hook_event_name": "Notification", "notification_type": "permission_prompt"}
    )
    assert {e.person_prompt_at for e in (stop, failed, blocked)} == {"2026-12-21T05:00:00.000Z"}
    working = ADAPTER.parse_hook({**base, "hook_event_name": "UserPromptSubmit", "prompt": "x"})
    assert working.person_prompt_at is None
    start = ADAPTER.parse_hook({**base, "hook_event_name": "SessionStart", "source": "compact"})
    assert start.reports_person_prompts and start.source == "compact"


def _run(payload: dict[str, Any], monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    monkeypatch.setattr("sys.stdout", io.StringIO())
    assert session_hook.main([]) == 0


def test_the_hook_sends_the_start_and_the_prompt_time(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    opened: list[dict[str, Any]] = []
    reports: list[dict[str, Any]] = []

    def fake_open(ref: str, cwd: str, **kw: Any) -> tuple[dict[str, Any], str, None]:
        opened.append(kw)
        agent_host.save_state(agent_host.HookState(ref, "sid-1", "your_turn:"))
        return {"id": "sid-1", "project": "w"}, "key", None

    def fake_report(ref: str, cwd: str, att: str, blk: str | None, **kw: Any) -> None:
        reports.append({"att": att, **kw})

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "open_session", fake_open)
    monkeypatch.setattr(sync, "report", fake_report)
    monkeypatch.setattr(sync, "start_context", lambda _sid: "ctx")
    monkeypatch.setattr(sync, "reconcile", lambda **_k: None)
    monkeypatch.setattr(session_hook, "_detached", lambda *_a, **_k: None)
    path = _transcript(tmp_path, _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"))
    base = {"session_id": "cc-1", "cwd": "/w", "transcript_path": path}

    _run({**base, "hook_event_name": "SessionStart", "source": "compact"}, monkeypatch)
    _run({**base, "hook_event_name": "SessionStart", "source": "something-new"}, monkeypatch)
    _run({**base, "hook_event_name": "Stop", "last_assistant_message": "done"}, monkeypatch)

    assert [(o["start"], o["reports_person_prompts"]) for o in opened] == [
        (StartSource.COMPACT, True),
        (None, True),
    ]
    assert reports[-1]["att"] == "your_turn"
    assert reports[-1]["person_prompt_at"] == "2026-12-21T05:00:00.000Z"


@pytest.mark.parametrize(
    ("model", "said"),
    [
        (SessionOpenIn, {"agent": "claude_code", "host_ref": "cc-1"}),
        (SessionReportIn, {"session_id": str(uuid.uuid4()), "attention": "your_turn"}),
    ],
)
def test_the_server_reads_past_a_field_it_does_not_know(
    model: type[BaseModel], said: dict[str, Any]
) -> None:
    """What lets this CLI send each field to a server older than the field.
    Seen failing with extra fields forbidden on the two models."""
    known = model.model_validate(said)
    assert model.model_validate({**said, "of_a_later_release": True}) == known


@pytest.fixture
def sent(monkeypatch: pytest.MonkeyPatch) -> list[dict[str, Any]]:
    """The bodies the CLI posts, to a server that answers every one."""
    bodies: list[dict[str, Any]] = []

    class _Resp:
        status_code = 200

        def json(self) -> dict[str, Any]:
            return {"session": {"id": "s", "attention": "your_turn"}, "join_key": "k"}

    class _Client:
        def __enter__(self) -> _Client:
            return self

        def __exit__(self, *_a: object) -> None:
            return None

        def post(self, _path: str, json: dict[str, Any]) -> _Resp:
            bodies.append(json)
            return _Resp()

    monkeypatch.setattr(sync, "client", lambda **_k: _Client())
    monkeypatch.setattr(sync, "get_json", lambda r: r.json())
    return bodies


def test_an_opening_says_every_time_how_it_began_and_what_its_host_reports(
    sent: list[dict[str, Any]],
) -> None:
    """Seen failing on e0b92cb5: the two fields were left out when not set."""
    sync.open_session("cc-2", "/w", agent="codex")
    sync.open_session(
        "cc-3",
        "/w",
        start=StartSource.RESUME,
        reports_person_prompts=True,
    )
    assert sent[0]["start"] is None and sent[0]["person_prompts_reported"] is False
    assert sent[1]["start"] == "resume" and sent[1]["person_prompts_reported"] is True


def test_a_report_says_every_time_whether_its_person_is_idle(sent: list[dict[str, Any]]) -> None:
    """Seen failing on e0b92cb5: the field was left out when false."""
    sync.open_session("cc-4", "/w", agent="claude_code")
    sync.report("cc-4", "/w", "your_turn", None)
    sync.report("cc-4", "/w", "your_turn", None, person_idle=True)
    assert [body["person_idle"] for body in sent[1:]] == [False, True]


@pytest.mark.parametrize(
    "shape",
    [
        {"turnOrigin": {"kind": "human"}},
        {"turnOrigin": ["human"]},
        {"origin": {"kind": {"name": "human"}}},
        {"origin": {"kind": ["human"]}},
        {"message": None},
        {"message": "text"},
        {"origin": "human", "message": {"role": "user", "content": None}},
    ],
)
def test_an_entry_of_another_shape_is_read_past(tmp_path: Path, shape: dict[str, Any]) -> None:
    """Seen failing on a6e68cf4 for the first six: the reader raised, and the
    hook sent no report at all, so a session that had finished stayed shown
    as working. The fields are undocumented, so their shape can change."""
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"),
        {**_prompt("2026-12-21T05:10:00.000Z", turn=None, kind=None), **shape},
    )
    assert person_prompt_at(path) == "2026-12-21T05:00:00.000Z"


def test_a_line_nested_past_the_parser_is_read_past(tmp_path: Path) -> None:
    path = _transcript(tmp_path, _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"))
    with open(path, "a", encoding="utf-8") as f:
        f.write('{"type":"user","x":' + "[" * 200_000 + "\n")
    assert person_prompt_at(path) == "2026-12-21T05:00:00.000Z"


def test_a_prompt_before_a_long_turn_is_found(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A turn that writes more than the first window after its prompt."""
    monkeypatch.setattr(claude_code, "_TAIL_BYTES", (1_000, 1_000_000))
    path = _transcript(
        tmp_path,
        _prompt("2026-12-21T05:00:00.000Z", turn="human", kind="human"),
        *({"type": "assistant", "message": {"content": "x" * 100}} for _ in range(50)),
        _prompt("2026-12-21T05:20:00.000Z", turn="task_notification", kind="task-notification"),
    )
    assert person_prompt_at(path) == "2026-12-21T05:00:00.000Z"
