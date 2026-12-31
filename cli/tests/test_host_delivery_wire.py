"""What a host's payload is as an event, what an answer is in the host's own
words, and what its record says arrived (docs/adr/0134, decisions 2, 3 and 6).

Claude Code's part reads one recorded session: the real 2.1.358, in an empty
home and with no network but loopback, against a scripted model that asked for
three calls at once, one that a hook refused and a subagent, and whose first end
and whose subagent's first end a hook refused. ``recorded/`` holds the payloads
its hooks were given, with long texts cut, and the hook and message entries of
its two transcripts. The texts the hooks gave are named TEXT-…; two were made as
long as the limit and one character over it."""

from __future__ import annotations

import json
import os
import time
from pathlib import Path
from typing import Any

import pytest

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import DeliveringHost
from agent_harness_adapters.delivery import (
    Event,
    EventKind,
    Outcome,
    Output,
    OutputError,
    OutputKind,
    Reader,
    StartCause,
    ToolKind,
)
from agent_harness_adapters.files import Basis, Kept, TouchedFile
from agent_harness_adapters.kit import Named, asked
from agent_harness_adapters.records import (
    Arrived,
    Cancelled,
    Compacted,
    News,
    Seen,
    Stepped,
    digest,
)

RECORDED = Path(__file__).parent / "recorded"
START, STEP = OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT
CALL, END = OutputKind.REFUSE_CALL, OutputKind.REFUSE_END
SESSION = "6f979be9-e8eb-4fab-8293-43b98e0bba0f"
SUB = "aaf8a857a5452928c"


def _host(name: str) -> DeliveringHost:
    adapter = discovery.get_host(name)
    assert isinstance(adapter, DeliveringHost)
    return adapter


def _payloads() -> list[dict[str, Any]]:
    text = (RECORDED / "claude_code_2_1_358_payloads.jsonl").read_text(encoding="utf-8")
    return [json.loads(line) for line in text.splitlines()]


def _long(tag: str, length: int) -> str:
    """The texts of the run: a tag, then digits, then a mark at the end."""
    return (tag + " " + "0123456789" * (length // 10 + 1))[: length - 4] + "-END"


# ---------------------------------------------------------------------------
# Claude Code: payloads
# ---------------------------------------------------------------------------


def test_the_recorded_session_as_events() -> None:
    claude = _host("claude_code")
    told = [
        (e.kind, e.reader.agent, e.carries, [(c.tool, c.outcome) for c in e.calls])
        for p in _payloads()
        for e in claude.events(p)
    ]
    unknown = Outcome.UNKNOWN
    # PostToolUse, PostToolUseFailure and SessionEnd are the observer's, and
    # are nothing here: the batch has told the calls, the failed one included.
    assert told == [
        (EventKind.STARTED, None, {START}, []),
        (EventKind.PROMPTED, None, {STEP}, []),
        (EventKind.CALL_ASKED, None, {STEP, CALL}, [("Read", unknown)]),
        (EventKind.CALL_ASKED, None, {STEP, CALL}, [("Bash", unknown)]),
        (EventKind.CALL_ASKED, None, {STEP, CALL}, [("Write", unknown)]),
        (
            EventKind.CALLS_SETTLED,
            None,
            {STEP},
            [("Read", unknown), ("Bash", unknown), ("Write", unknown)],
        ),
        (EventKind.CALL_ASKED, None, {STEP, CALL}, [("Bash", unknown)]),
        (EventKind.CALLS_SETTLED, None, {STEP}, [("Bash", unknown)]),
        (EventKind.STARTED, SUB, {START}, []),
        (EventKind.CALLS_SETTLED, None, {STEP}, [("Agent", unknown)]),
        (EventKind.ENDING, None, {END}, []),
        (EventKind.CALL_ASKED, SUB, {STEP, CALL}, [("Bash", unknown)]),
        # The second end of the turn, after the first was refused: nothing can
        # hold it again.
        (EventKind.ENDING, None, frozenset(), []),
        (EventKind.CALLS_SETTLED, SUB, {STEP}, [("Bash", unknown)]),
        (EventKind.ENDING, SUB, {END}, []),
        (EventKind.ENDING, SUB, frozenset(), []),
        (EventKind.PROMPTED, None, {STEP}, []),
        (EventKind.ENDING, None, {END}, []),
    ]


def test_an_event_names_its_readers_own_record() -> None:
    claude = _host("claude_code")
    records = {e.reader.agent: e.transcript for p in _payloads() for e in claude.events(p)}
    base = f"/home/person/.claude/projects/-work-project/{SESSION}"
    assert records == {None: f"{base}.jsonl", SUB: f"{base}/subagents/agent-{SUB}.jsonl"}


@pytest.mark.parametrize("agent", ["../../x", "a/b", "a.b"])
def test_an_agent_whose_name_is_no_file_has_no_record(agent: str) -> None:
    payload = {**_payloads()[3], "hook_event_name": "PostToolBatch", "agent_id": agent}
    (event, *_) = _host("claude_code").events(payload)
    assert event.reader.agent == agent
    assert event.transcript is None


def test_a_payload_that_names_no_transcript_has_no_news() -> None:
    claude = _host("claude_code")
    payload = {k: v for k, v in _payloads()[0].items() if k != "transcript_path"}
    (event,) = claude.events(payload)
    assert event.transcript is None
    assert claude.news(event, None) is None


@pytest.mark.parametrize(
    ("source", "cause"),
    [
        ("startup", StartCause.STARTUP),
        ("resume", StartCause.RESUME),
        ("clear", StartCause.CLEAR),
        ("compact", StartCause.COMPACTION),
        ("fork", StartCause.FORK),
        ("something new", None),
        (None, None),
    ],
)
def test_a_start_says_why_or_says_nothing(source: str | None, cause: StartCause | None) -> None:
    payload = {"hook_event_name": "SessionStart", "session_id": "s", "source": source}
    (event,) = _host("claude_code").events(payload)
    assert event.cause is cause


def test_a_subagents_compaction_is_its_own_start() -> None:
    payload = {**_payloads()[0], "source": "compact", "agent_id": SUB}
    (event,) = _host("claude_code").events(payload)
    assert (event.reader, event.cause) == (Reader(SESSION, SUB), StartCause.COMPACTION)


def test_a_payload_that_is_not_of_this_host_is_no_event() -> None:
    for name in ("claude_code", "codex", "gemini_cli", "agy"):
        host = _host(name)
        assert host.events({}) == ()
        assert host.events({"hook_event_name": "Nothing", "session_id": "s"}) == ()


# ---------------------------------------------------------------------------
# Files
# ---------------------------------------------------------------------------


def test_file_tools_name_their_files_and_a_shell_command_does_not_pass_for_none() -> None:
    claude = _host("claude_code")
    batch = next(p for p in _payloads() if p["hook_event_name"] == "PostToolBatch")
    read, shell, write = claude.events(batch)[0].calls
    assert read.files.files == (TouchedFile("/work/project/a.py", False),)
    assert write.files.files == (TouchedFile("/work/project/c.txt", True),)
    assert read.files.basis is Basis.ARGUMENTS
    assert read.files.unread == ()
    assert shell.files.unread, "a command whose files are not known says so"


@pytest.mark.parametrize(
    ("host", "payload", "files"),
    [
        (
            "claude_code",
            {"tool_name": "NotebookEdit", "tool_input": {"notebook_path": "/w/n.ipynb"}},
            [("/w/n.ipynb", True)],
        ),
        (
            "codex",
            {
                "tool_name": "apply_patch",
                "tool_input": {
                    "command": "*** Begin Patch\n*** Add File: new.py\n+x\n*** Update File: "
                    "a.py\n*** Move to: b.py\n@@\n-*** Delete File: no.py\n*** Delete File: "
                    "old.py\n*** End Patch"
                },
            },
            [("/w/new.py", True), ("/w/a.py", True), ("/w/b.py", True), ("/w/old.py", True)],
        ),
        (
            "gemini_cli",
            {"tool_name": "replace", "tool_input": {"file_path": "sub/../a.py"}},
            [("/w/a.py", True)],
        ),
        (
            "agy",
            {"toolCall": {"name": "read_file", "args": {"Path": "/w/a.py", "StartLine": 1}}},
            [("/w/a.py", False)],
        ),
    ],
)
def test_each_hosts_file_tools(
    host: str, payload: dict[str, Any], files: list[tuple[str, bool]]
) -> None:
    named = {"codex": "PostToolUse", "gemini_cli": "AfterTool", "agy": "PostToolUse"}
    body = {"session_id": "s", "conversationId": "s", "cwd": "/w", **payload}
    name = named.get(host, "PreToolUse")
    (event,) = _host(host).events({**body, "hook_event_name": name})
    (call,) = event.calls
    assert [(f.path, f.written) for f in call.files.files] == files
    assert call.files.unread == ()


def test_a_call_of_the_record_is_read_from_where_it_was_asked(tmp_path: Path) -> None:
    call = {"type": "tool_use", "id": "t", "name": "Read", "input": {"file_path": "a.py"}}
    entries = [
        {"type": "assistant", "cwd": "/w/there", "message": {"id": "m", "content": [call]}},
        {"type": "user", "message": {"content": [{"type": "tool_result", "tool_use_id": "t"}]}},
    ]
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))
    (seen,) = [f for f in _read("claude_code", path, 0).facts if isinstance(f, Seen)]
    assert seen.call.files.files == (TouchedFile("/w/there/a.py", False),)


def test_every_host_says_what_its_tools_are_for() -> None:
    payload = {"hook_event_name": "PreToolUse", "session_id": "s", "tool_name": "Grep"}
    assert _host("claude_code").events(payload)[0].calls[0].kind is ToolKind.OTHER
    batch = next(p for p in _payloads() if p["hook_event_name"] == "PostToolBatch")
    calls = _host("claude_code").events(batch)[0].calls
    assert [c.kind for c in calls] == [ToolKind.READ, ToolKind.SHELL, ToolKind.WRITE]
    assert [c.command for c in calls] == [None, "cat nofile; exit 3", None]
    agy = _event(
        "agy", "PreToolUse", toolCall={"name": "run_command", "args": {"CommandLine": "l"}}
    )
    assert (agy.calls[0].kind, agy.calls[0].command) == (ToolKind.SHELL, "l")


def test_a_file_tool_with_no_path_says_so() -> None:
    payload = {
        "hook_event_name": "PreToolUse",
        "session_id": "s",
        "tool_name": "Read",
        "tool_input": "not an object",
    }
    (event,) = _host("claude_code").events(payload)
    assert event.calls[0].files.files == ()
    assert event.calls[0].files.unread


def test_what_is_kept_of_a_call_is_taken_once_and_swept(tmp_path: Path) -> None:
    kept = Kept(str(tmp_path / "calls"))
    assert kept.take("s/1") is None
    kept.sweep()  # nothing there yet, nothing raised
    kept.put("s/1", "/where")
    assert ((tmp_path / "calls").stat().st_mode & 0o777) == 0o700
    (file,) = (tmp_path / "calls").iterdir()
    assert (file.stat().st_mode & 0o777) == 0o600
    assert kept.take("s/2") is None
    assert kept.take("s/1") == {"cwd": "/where", "tree": None}
    assert kept.take("s/1") is None
    for key in ("old", "new"):
        kept.put(key, "/x")
    os.utime(kept._path("old"), (time.time() - 90_000,) * 2)
    kept.put("newer", "/x")  # which sweeps: nobody else has to remember to
    assert kept.take("old") is None
    assert kept.take("new") is not None
    Path(kept._path("cut")).write_text('{"cwd": ')
    assert kept.take("cut") is None


def test_only_a_shell_call_that_was_asked_keeps_something(tmp_path: Path) -> None:
    claude, kept = _host("claude_code"), Kept(str(tmp_path))
    for payload in _payloads():
        for event in claude.events(payload, keep=kept):
            for call in event.calls:
                call.remember()
    shells = {
        p["tool_use_id"]
        for p in _payloads()
        if p["hook_event_name"] == "PreToolUse" and p["tool_name"] == "Bash"
    }
    assert len(shells) == 3
    assert len(list(tmp_path.iterdir())) == len(shells)
    for payload in _payloads():
        for event in claude.events(payload, keep=kept):
            if event.kind is EventKind.CALLS_SETTLED:
                assert [c.files for c in event.calls]
    assert list(tmp_path.iterdir()) == [], "the call that settled takes what was kept"


# ---------------------------------------------------------------------------
# Answers
# ---------------------------------------------------------------------------


def _event(host: str, name: str, **extra: Any) -> Event:
    body = {
        "hook_event_name": name,
        "session_id": "s",
        "conversationId": "s",
        "rootConversationId": "s",
        "cwd": "/w",
        **extra,
    }
    return _host(host).events({**body, "hook_event_name": name})[0]


def _context(event: str) -> dict[str, Any]:
    return {"hookSpecificOutput": {"hookEventName": event, "additionalContext": "T"}}


def _denied(**more: str) -> dict[str, Any]:
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": "deny",
            "permissionDecisionReason": "T",
            **more,
        }
    }


_INJECTED = {"injectSteps": [{"systemMessage": {"systemMessage": "T"}}]}


@pytest.mark.parametrize(
    ("host", "name", "kind", "answer"),
    [
        ("claude_code", "SessionStart", START, _context("SessionStart")),
        ("claude_code", "SubagentStart", START, _context("SubagentStart")),
        ("claude_code", "UserPromptSubmit", STEP, _context("UserPromptSubmit")),
        ("claude_code", "PreToolUse", STEP, _context("PreToolUse")),
        ("claude_code", "PreToolUse", CALL, _denied()),
        ("claude_code", "PostToolBatch", STEP, _context("PostToolBatch")),
        ("claude_code", "Stop", END, {"decision": "block", "reason": "T"}),
        ("claude_code", "SubagentStop", END, {"decision": "block", "reason": "T"}),
        ("codex", "SessionStart", START, _context("SessionStart")),
        ("codex", "PostToolUse", STEP, _context("PostToolUse")),
        ("codex", "PreToolUse", CALL, _denied()),
        ("codex", "Stop", END, {"decision": "block", "reason": "T"}),
        ("agy", "SessionStart", START, _INJECTED),
        ("agy", "PreInvocation", STEP, _INJECTED),
        ("agy", "PreToolUse", CALL, {"decision": "deny", "reason": "T"}),
        ("agy", "Stop", END, {"decision": "continue", "reason": "T"}),
        ("gemini_cli", "SessionStart", START, _context("SessionStart")),
        ("gemini_cli", "BeforeAgent", STEP, _context("BeforeAgent")),
        ("gemini_cli", "BeforeTool", CALL, {"decision": "deny", "reason": "T"}),
        ("gemini_cli", "AfterTool", STEP, _context("AfterTool")),
        ("gemini_cli", "AfterAgent", END, {"decision": "deny", "reason": "T"}),
    ],
)
def test_an_answer_in_the_hosts_own_words(
    host: str, name: str, kind: OutputKind, answer: dict[str, Any]
) -> None:
    assert _host(host).answer(_event(host, name), [Output(kind, "T")]) == answer
    assert _host(host).answer(_event(host, name), []) is None


def test_a_refused_call_can_carry_a_text_beside_the_reason() -> None:
    outputs = [Output(STEP, "beside"), Output(CALL, "T")]
    for host in ("claude_code", "codex"):
        said = _host(host).answer(_event(host, "PreToolUse"), outputs)
        assert said == _denied(additionalContext="beside")


def test_an_answer_the_host_would_not_take_is_refused_here() -> None:
    claude = _host("claude_code")
    batch, stop = _event("claude_code", "PostToolBatch"), _event("claude_code", "Stop")
    again = _event("claude_code", "Stop", stop_hook_active=True)
    assert claude.answer(batch, [Output(STEP, "x" * 10_000)])
    for event, outputs, words in (
        (batch, [Output(STEP, "x" * 10_001)], "10001 characters"),
        (batch, [Output(CALL, "T")], "no refuse_call at PostToolBatch"),
        (batch, [Output(STEP, "a"), Output(STEP, "b")], "two texts"),
        (batch, [Output(STEP, " \n")], "empty"),
        (again, [Output(END, "T")], "no refuse_end at Stop"),
        (_event("agy", "PostToolUse", toolCall={}), [Output(STEP, "T")], "no step_context"),
    ):
        with pytest.raises(OutputError, match=words):
            _host(event.host).answer(event, outputs)
    # A refusal has no limit there: the run gave one of 12,000 characters.
    assert claude.answer(stop, [Output(END, "x" * 12_000)])


# ---------------------------------------------------------------------------
# agy: one step is two processes
# ---------------------------------------------------------------------------


def test_agy_hands_a_text_over_at_the_step_after_the_call() -> None:
    call = {"name": "run_command", "args": {"CommandLine": "ls"}}
    settled = _event("agy", "PostToolUse", toolCall=call)
    assert (settled.kind, settled.carries) == (EventKind.CALLS_SETTLED, frozenset())
    assert [c.tool for c in settled.calls] == ["run_command"]
    after = _event("agy", "PreInvocation", invocationNum=1, lastUserInput="go")
    assert (after.kind, after.carries, after.calls) == (EventKind.CALLS_SETTLED, {STEP}, ())
    assert after.said is None
    first = _event("agy", "PreInvocation", invocationNum=0, lastUserInput="go")
    assert (first.kind, first.said) == (EventKind.PROMPTED, "go")


def test_agy_tells_a_call_asked_from_one_settled_by_the_entry_that_ran() -> None:
    payload = {"conversationId": "s", "toolCall": {"name": "run_command", "args": {}}}
    kinds = [
        _host("agy").events({**payload, "hook_event_name": n})[0].kind
        for n in ("PreToolUse", "PostToolUse")
    ]
    assert kinds == [EventKind.CALL_ASKED, EventKind.CALLS_SETTLED]


def test_agy_names_a_subagent_by_its_own_conversation() -> None:
    event = _event("agy", "SessionStart", conversationId="sub", rootConversationId="root")
    assert event.reader == Reader("root", "sub")
    assert event.cause is None


def test_agy_an_end_that_is_none_and_one_nobody_can_refuse() -> None:
    agy = _host("agy")
    base = {"conversationId": "s", "terminationReason": "NO_TOOL_CALL", "fullyIdle": True}
    waiting = {**base, "fullyIdle": False}
    assert agy.events({**waiting, "hook_event_name": "Stop"}) == ()
    (ended,) = agy.events({**base, "hook_event_name": "Stop"})
    (stopped,) = agy.events(
        {**base, "hook_event_name": "Stop", "terminationReason": "USER_CANCELLED"}
    )
    (again,) = agy.events({**base, "hook_event_name": "Stop", "continuationActive": True})
    assert (ended.carries, ended.already_refused) == ({END}, False)
    assert (stopped.carries, stopped.already_refused) == (frozenset(), False)
    assert (again.carries, again.already_refused) == (frozenset(), True)


def test_gemini_says_a_compaction_before_it_and_a_call_that_failed() -> None:
    compacting = _event("gemini_cli", "PreCompress", trigger="auto")
    assert (compacting.kind, compacting.cause) == (EventKind.STARTED, StartCause.COMPACTION)
    assert compacting.carries == frozenset()
    outcomes = [
        _event("gemini_cli", "AfterTool", tool_name="read_file", tool_response=r).calls[0].outcome
        for r in ({"error": {"message": "no"}}, {"llmContent": "x"}, "text")
    ]
    assert outcomes == [Outcome.FAILED, Outcome.UNKNOWN, Outcome.UNKNOWN]


# ---------------------------------------------------------------------------
# The kit's own command
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("command", "parts"),
    [
        ("mycelium methods ask --facets a,b --stacks c", Named((), ("a", "b"), ("c",))),
        ("/opt/bin/mycelium methods ask --facets=a --facets 'b, a'", Named((), ("a", "b"))),
        ("cd x && A=1 mycelium methods ask --registers c | cat", Named(("c",))),
        ("true # not this\nmycelium methods ask --facets a", Named((), ("a",))),
        ("mycelium methods ask", Named()),
        ("echo mycelium methods ask --facets a", None),
        ("# mycelium methods ask --facets a", None),
        ("mycelium methods list", None),
        ("mycelium methods ask --facets 'a", None),
        ("mycelium-other methods ask", None),
    ],
)
def test_the_kits_command_is_found_where_it_runs(command: str, parts: Named | None) -> None:
    assert asked([command]) == parts


def test_two_of_the_kits_commands_in_a_step_ask_for_both() -> None:
    both = ["mycelium methods ask --facets a", "ls", "mycelium methods ask --facets b,a --stacks c"]
    assert asked(both) == Named((), ("a", "b"), ("c",))
    assert asked([]) is None


@pytest.mark.parametrize(
    ("host", "name", "payload"),
    [
        ("codex", "PostToolUse", {"tool_name": "Bash", "tool_input": {"command": "{}"}}),
        (
            "gemini_cli",
            "AfterTool",
            {"tool_name": "run_shell_command", "tool_input": {"command": "{}"}},
        ),
        (
            "agy",
            "PostToolUse",
            {"toolCall": {"name": "run_command", "args": {"CommandLine": "{}"}}},
        ),
        (
            "claude_code",
            "PostToolBatch",
            {
                "agent_id": "sub",
                "tool_calls": [
                    {"tool_name": "Bash", "tool_input": {"command": "ls"}},
                    {"tool_name": "Bash", "tool_input": {"command": "{}"}},
                ],
            },
        ),
    ],
)
def test_a_settled_call_of_the_kit_is_two_events_of_one_reader(
    host: str, name: str, payload: dict[str, Any]
) -> None:
    command = "mycelium methods ask --registers r --facets a --stacks c"
    body = json.loads(json.dumps(payload).replace("{}", command))
    body |= {"hook_event_name": name, "session_id": "s", "conversationId": "s", "cwd": "/w"}
    settled, ask = _host(host).events({**body, "hook_event_name": name})
    assert (settled.kind, ask.kind) == (EventKind.CALLS_SETTLED, EventKind.ASKED)
    assert (ask.registers, ask.facets, ask.stacks, ask.calls) == (("r",), ("a",), ("c",), ())
    assert (ask.reader, ask.carries) == (settled.reader, settled.carries)
    # Asked and not run yet, it asks for nothing.
    if host != "claude_code":
        before = {"codex": "PreToolUse", "gemini_cli": "BeforeTool", "agy": "PreToolUse"}[host]
        body["hook_event_name"] = before
        assert len(_host(host).events({**body, "hook_event_name": before})) == 1


# ---------------------------------------------------------------------------
# The record
# ---------------------------------------------------------------------------


def _read(host: str, path: Path, since: int | None, agent: str | None = None) -> News:
    event = Event(
        EventKind.CALLS_SETTLED, host, "x", Reader("s", agent), "/w", transcript=str(path)
    )
    news = _host(host).news(event, since)
    assert news is not None
    return news


def test_the_recorded_transcript_says_what_arrived() -> None:
    path = RECORDED / "claude_code_2_1_358_session.jsonl"
    news = _read("claude_code", path, 0)
    assert news.read_to == path.stat().st_size
    found = {(f.output, f.sha256) for f in news.facts if isinstance(f, Arrived)}
    # The text at the limit is there whole. The one a character longer is not:
    # what is there is the preview, which is no text anybody sent.
    assert (STEP, digest(_long("TEXT-STEP", 10_000))) in found
    assert (STEP, digest(_long("TEXT-STEP-LONG", 10_001))) not in found
    assert (START, digest("TEXT-START main")) in found
    assert (STEP, digest("TEXT-PROMPT main")) in found
    assert len(found) == 4
    seen = [(f.call.tool, f.call.outcome) for f in news.facts if isinstance(f, Seen)]
    assert seen == [
        ("Read", Outcome.OK),
        ("Bash", Outcome.UNKNOWN),  # it failed
        ("Write", Outcome.OK),
        ("Bash", Outcome.UNKNOWN),  # a hook refused it
        ("Agent", Outcome.OK),
    ]
    answers = [f.message for f in news.facts if isinstance(f, Stepped)]
    assert len(answers) == len(set(answers)) == 6, "one for each answer, not for each block"
    # A run that was stopped finds there what its calls touched, as it would
    # have found it in the payload it lost.
    touched = [f.call.files for f in news.facts if isinstance(f, Seen)]
    assert touched[0].files == (TouchedFile("/work/project/a.py", False),)
    assert touched[2].files == (TouchedFile("/work/project/c.txt", True),)
    assert touched[1].unread and touched[3].unread
    # A text is in the record before the answer that had it in its context.
    kinds = [type(f).__name__ for f in news.facts]
    assert kinds.index("Arrived") < kinds.index("Stepped")


def test_a_subagents_record_is_its_own() -> None:
    news = _read("claude_code", RECORDED / "claude_code_2_1_358_subagent.jsonl", 0, agent=SUB)
    assert [f.sha256 for f in news.facts if isinstance(f, Arrived)] == [
        digest("TEXT-START sub"),
        digest("TEXT-STEP sub"),
    ]
    # Its entries are a side chain, which is nothing to the session's reader.
    same = _read("claude_code", RECORDED / "claude_code_2_1_358_subagent.jsonl", 0)
    assert same.facts == ()


def test_only_what_was_added_is_read(tmp_path: Path) -> None:
    lines = (RECORDED / "claude_code_2_1_358_session.jsonl").read_bytes().splitlines(True)
    path = tmp_path / "t.jsonl"
    whole = _read("claude_code", RECORDED / "claude_code_2_1_358_session.jsonl", 0).facts
    # Read after every line, the facts are those of one reading, and a call
    # whose result came alone still has what it was asked with.
    facts, since = [], 0
    for line in lines:
        with path.open("ab") as f:
            f.write(line)
        news = _read("claude_code", path, since)
        facts += news.facts
        since = news.read_to
    assert [f for f in facts if not isinstance(f, Stepped)] == [
        f for f in whole if not isinstance(f, Stepped)
    ]
    first = next(f for f in facts if isinstance(f, Seen))
    assert first.call.arguments == {"file_path": "/work/project/a.py"}


def test_what_a_record_says_is_told_in_the_order_it_stands_in_and_not_by_its_times(
    tmp_path: Path,
) -> None:
    """Whoever reads it tells by the place alone which texts a compaction took:
    those of the start after it stand after it, some with an earlier time."""

    def text(name: str, at: str, event: str = "PostToolBatch") -> dict[str, Any]:
        said = {
            "type": "hook_additional_context",
            "hookEvent": event,
            "content": [name, name + "2"],
        }
        return {"type": "attachment", "timestamp": at, "attachment": said}

    def answer(name: str) -> dict[str, Any]:
        block = {"type": "tool_use", "id": f"c-{name}", "name": "Read", "input": {}}
        return {"type": "assistant", "message": {"id": name, "content": [block]}}

    result = {"type": "tool_result", "tool_use_id": "c-m1", "content": "x"}
    entries = [
        text("before", "2026-12-26T04:00:05Z"),
        answer("m1"),
        {"type": "user", "message": {"content": [result]}},
        {"type": "system", "subtype": "compact_boundary", "timestamp": "2026-12-26T04:00:09Z"},
        text("after", "2026-12-26T04:00:07Z", "SessionStart"),
        {"type": "attachment", "attachment": _cancelled("UserPromptSubmit", "a-hook --deliver")},
        answer("m2"),
    ]
    path = tmp_path / "t.jsonl"
    path.write_text("".join(json.dumps(e) + "\n" for e in entries), encoding="utf-8")
    told = [
        (type(f).__name__, f.sha256 if isinstance(f, Arrived) else None)
        for f in _read("claude_code", path, 0).facts
    ]
    assert told == [
        ("Arrived", digest("before")),
        ("Arrived", digest("before2")),
        ("Stepped", None),
        ("Seen", None),
        ("Compacted", None),
        ("Arrived", digest("after")),
        ("Arrived", digest("after2")),
        ("Cancelled", None),
        ("Stepped", None),
    ]


def _cancelled(event: str, command: str | None) -> dict[str, Any]:
    """As 2.1.358 wrote it of a hook stopped at its limit; it names no
    command where it was stopped for another reason."""
    said: dict[str, Any] = {"type": "hook_cancelled", "hookEvent": event, "hookName": event}
    if command is not None:
        said |= {"command": command, "durationMs": 10634, "timedOut": True, "timeoutMs": 10000}
    return said


def test_a_hook_the_host_stopped_is_told_with_its_command_or_not_at_all(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    rows = [_cancelled("SessionStart", "/x/a-hook --deliver"), _cancelled("PostToolUse", None)]
    path.write_text(
        "".join(json.dumps({"type": "attachment", "attachment": r}) + "\n" for r in rows),
        encoding="utf-8",
    )
    assert _read("claude_code", path, 0).facts == (
        Cancelled("SessionStart", "/x/a-hook --deliver"),
    )


def test_a_line_still_being_written_waits_and_another_file_is_not_news(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    entry = {
        "type": "attachment",
        "attachment": {
            "type": "hook_additional_context",
            "hookEvent": "PostToolBatch",
            "content": ["one", "two"],
        },
    }
    line = json.dumps(entry, separators=(",", ":"))
    path.write_text(line + "\n" + line)
    first = _read("claude_code", path, 0)
    assert [f.sha256 for f in first.facts if isinstance(f, Arrived)] == [
        digest("one"),
        digest("two"),
    ]
    assert first.read_to == len(line) + 1
    with path.open("a") as f:
        f.write('\nnot json "assistant"\n')
    assert len(_read("claude_code", path, first.read_to).facts) == 2
    size = path.stat().st_size
    assert _read("claude_code", path, None) == News(size)
    assert _read("claude_code", path, size + 1) == News(size), "a shorter file is another one"
    unreadable = Event(EventKind.PROMPTED, "claude_code", "x", Reader("s"), "", transcript="/")
    assert _host("claude_code").news(unreadable, 0) is None


@pytest.mark.parametrize("host", ["claude_code", "agy"])
def test_a_record_that_has_not_begun_was_read_to_its_start(host: str, tmp_path: Path) -> None:
    """The real client begins a session's file after the hooks of its start:
    1.2 seconds after, in the recorded run. What they handed over is the first
    thing in it, so whoever asked before has to be told to read from there."""
    path = tmp_path / "t.jsonl"
    before = _read(host, path, None)
    assert before == _read(host, path, 0) == News(0)
    if host == "claude_code":
        path.write_bytes((RECORDED / "claude_code_2_1_358_session.jsonl").read_bytes())
        found = {
            f.sha256 for f in _read(host, path, before.read_to).facts if isinstance(f, Arrived)
        }
        assert digest("TEXT-START main") in found


def test_a_compaction_says_which_texts_it_kept(tmp_path: Path) -> None:
    def context(uuid: str, text: str) -> dict[str, Any]:
        said = {"type": "hook_additional_context", "hookEvent": "PostToolBatch", "content": [text]}
        return {"type": "attachment", "uuid": uuid, "attachment": said}

    boundary = {
        "type": "system",
        "subtype": "compact_boundary",
        "compactMetadata": {"preservedMessages": {"uuids": ["u2", "u9"], "allUuids": ["u2"]}},
    }
    bare = {"type": "system", "subtype": "compact_boundary"}
    path = tmp_path / "t.jsonl"
    entries = [context("u1", "gone"), context("u2", "kept"), boundary, context("u3", "after"), bare]
    path.write_text("".join(json.dumps(e, separators=(",", ":")) + "\n" for e in entries))
    since = len(json.dumps(entries[0], separators=(",", ":"))) + 1
    facts = _read("claude_code", path, since).facts
    assert [f for f in facts if isinstance(f, Compacted)] == [
        Compacted((digest("kept"),)),
        Compacted(()),
    ]


def _agy_line(**entry: Any) -> str:
    return json.dumps(entry, separators=(",", ":")) + "\n"


def test_agys_record_gives_back_the_text_without_its_wrapper(tmp_path: Path) -> None:
    head = (
        "The following is a <SYSTEM_MESSAGE> not actually sent by the user. It is provided by "
        "the system as important information to pay attention to.\n\n<SYSTEM_MESSAGE>\nThe "
        "following system message was injected by a "
    )
    tail = "\n</SYSTEM_MESSAGE>"

    def said(hook: str, text: str, source: str = "SYSTEM_SDK") -> str:
        content = f"{head}{hook} hook:\n{text}{tail}"
        return _agy_line(type="SYSTEM_MESSAGE", source=source, status="DONE", content=content)

    calls = [
        {"name": "run_command", "args": {"CommandLine": "a"}},
        {"name": "run_command", "args": {"CommandLine": "b"}},
        {"name": "read_file", "args": {"Path": "/w/x"}},
    ]
    path = tmp_path / "t.jsonl"
    path.write_text(
        said("SessionStart", "start\nof two lines")
        + said("PreInvocation", "step hook:\n text")
        + said("PostSomething", "other")
        + said("PreInvocation", "not a hook's", source="SYSTEM")
        + _agy_line(type="SYSTEM_MESSAGE", source="SYSTEM_SDK", content="another wrapper")
        + _agy_line(type="PLANNER_RESPONSE", source="MODEL", step_index=4, tool_calls=calls)
        + _agy_line(type="GENERIC", source="MODEL", status="DONE", exit_code=0, content="")
        + _agy_line(type="GENERIC", source="MODEL", status="DONE", exit_code=2, content="")
        + _agy_line(type="GENERIC", source="MODEL", status="ERROR", content="")
        + _agy_line(type="GENERIC", source="MODEL", status="DONE", content="one more")
    )
    facts = _read("agy", path, 0).facts
    assert [f for f in facts if isinstance(f, Arrived)] == [
        Arrived(START, digest("start\nof two lines"), 18),
        Arrived(STEP, digest("step hook:\n text"), 16),
        Arrived(None, digest("other"), 5),
    ]
    assert [f.message for f in facts if isinstance(f, Stepped)] == ["4"]
    assert [
        (f.call.tool, f.call.arguments, f.call.outcome) for f in facts if isinstance(f, Seen)
    ] == [
        ("run_command", {"CommandLine": "a"}, Outcome.OK),
        ("run_command", {"CommandLine": "b"}, Outcome.FAILED),
        ("read_file", {"Path": "/w/x"}, Outcome.UNKNOWN),
    ]
    assert [f.call.files.files for f in facts if isinstance(f, Seen)][2] == (
        TouchedFile("/w/x", False),
    )


def test_the_recorded_agy_transcript_says_what_arrived() -> None:
    """Recorded on agy 1.6.7 with a PreInvocation step_context answer and a
    PreToolUse refuse_call answer from AgyHost."""
    path = RECORDED / "agy_1_6_7_session.jsonl"
    news = _read("agy", path, 0)
    assert news.read_to == path.stat().st_size
    arrived = [f for f in news.facts if isinstance(f, Arrived)]
    assert arrived == [
        Arrived(STEP, digest("ADAPTER-STEP-538A8BAA"), 21),
        Arrived(STEP, digest("ADAPTER-STEP-538A8BAA"), 21),
    ]
    assert [f.message for f in news.facts if isinstance(f, Stepped)] == ["2", "5"]
    seen = [f.call for f in news.facts if isinstance(f, Seen)]
    assert [(c.tool, c.outcome) for c in seen] == [("run_command", Outcome.UNKNOWN)]
    # The transcript carries both the refusal reason and the step token back to the model.
    last = json.loads(path.read_text(encoding="utf-8").splitlines()[-1])
    assert "ADAPTER-REFUSE-538A8BAA" in last["content"]
    assert "ADAPTER-STEP-538A8BAA" in last["content"]


def test_a_host_whose_record_is_not_known_has_no_news(tmp_path: Path) -> None:
    path = tmp_path / "t.jsonl"
    path.write_text("{}\n")
    for host, name in (("codex", "Stop"), ("gemini_cli", "AfterAgent")):
        event = _event(host, name, transcript_path=str(path))
        assert event.transcript == str(path)
        assert _host(host).news(event, 0) is None
