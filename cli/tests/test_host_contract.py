"""Contract tests for the multi-harness host interface, presence-based
adapter discovery, and ``mycelium-hook --host <h>`` payload mapping
(docs/adr/0078, amendment of 2026-12-17).

Pins:
- Every built-in host adapter (Claude Code, Codex, Gemini CLI, Antigravity
  ``agy``) maps recorded lifecycle payloads onto Mycelium attention states.
- ``agy`` live-measured invariants: strict protojson camelCase ``injectSteps``,
  subagent filtering via ``rootConversationId``, ``PreInvocation`` prompt
  deduplication, ``Stop`` ``fullyIdle`` guard, and bounded tail transcript reply
  extraction.
- Presence-based discovery loads healthy adapters even when another adapter
  module raises at import time or violates the contract.
- A fake host implementing the real :class:`AgentHostAdapter` protocol (with
  failure modes) exercises the full hook and registry collection seams.
- Core and CLI agree on the closed set of hosts, capabilities, and per-host
  capability declarations.
"""

from __future__ import annotations

import datetime as dt
import io
import json
import textwrap
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter, HostRegistryError, LastSent
from agent_harness_adapters.discovery import (
    DiscoveryResult,
    UnknownHostError,
    collect_live_sessions,
)
from agent_harness_adapters.vocabulary import (
    HookEvent,
    HookEventKind,
    HostCapabilities,
    HostCapability,
    HostId,
    LiveSession,
    StartOutput,
)
from mycelium_cli import agent_host, session_hook, session_sync
from mycelium_cli import session_sync as sync
from mycelium_cli.agent_host import HookState
from mycelium_core.models.agent_session import (
    HostCapability as CoreHostCapability,
)
from mycelium_core.operations.sessions import SessionOpenIn


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


def _run_hook(
    payload: dict[str, Any],
    monkeypatch: pytest.MonkeyPatch,
    *,
    argv: list[str],
) -> tuple[int, str]:
    monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
    buf = io.StringIO()
    monkeypatch.setattr("sys.stdout", buf)
    code = session_hook.main(argv)
    return code, buf.getvalue()


# ---------------------------------------------------------------------------
# Core <-> CLI parity (the capabilities; the hosts are the adapters' own)
# ---------------------------------------------------------------------------


def test_core_and_cli_agree_on_the_capabilities() -> None:
    discovered = discovery.discover_hosts(entry_points_group=None)
    assert discovered.errors == []
    assert [c.value for c in HostCapability] == [c.value for c in CoreHostCapability]
    for adapter in discovered.adapters.values():
        assert set(adapter.capabilities.as_dict()) == {c.value for c in CoreHostCapability}


def test_every_adapter_declares_what_the_server_accepts() -> None:
    """The server keeps no list of hosts, so what an adapter says of itself
    has to pass the opening's own checks."""
    for key, adapter in discovery.discover_hosts(entry_points_group=None).adapters.items():
        said = SessionOpenIn(agent=key, host_ref="r", **session_sync._declaration(key))
        assert said.agent_name == adapter.display_name
        assert [c.value for c in said.capabilities or []] == adapter.capabilities.declared()


def test_unknown_host_fails_explicitly() -> None:
    with pytest.raises(UnknownHostError) as exc:
        discovery.get_host("nonexistent_harness")
    assert "nonexistent_harness" in str(exc.value)
    assert "agy" in str(exc.value)


# ---------------------------------------------------------------------------
# Presence-based discovery and isolated failure
# ---------------------------------------------------------------------------


def test_a_broken_adapter_fails_alone_and_does_not_stop_other_adapters(
    tmp_path: Path,
) -> None:
    (tmp_path / "broken_import.py").write_text(
        "import module_that_does_not_exist_anywhere_xyz\n",
        encoding="utf-8",
    )
    (tmp_path / "broken_syntax.py").write_text(
        "def oops(:\n",
        encoding="utf-8",
    )
    (tmp_path / "broken_contract.py").write_text(
        "ADAPTER = object()\n",
        encoding="utf-8",
    )
    (tmp_path / "healthy_host.py").write_text(
        textwrap.dedent(
            """
            import shutil
            from agent_harness_adapters.vocabulary import (
                HookEvent, HookEventKind, HostCapabilities, StartOutput
            )

            class HealthyHost:
                host_id = "healthy"
                display_name = "Healthy"
                binary_name = "healthy-bin"
                capabilities = HostCapabilities(
                    live_registry=False,
                    lifecycle_events=True,
                    context_injection=True,
                    wake=False,
                    usage_export=False,
                    hub_session_id=False,
                )
                hook_events = frozenset({"SessionStart"})
                hooks_key = "hooks"
                def is_present(self, *, which=shutil.which):
                    return which(self.binary_name) is not None
                def parse_hook(self, payload, *, state=None):
                    return HookEvent(host=self.host_id, kind=HookEventKind.NOOP, host_ref="h1")
                def format_start_output(self, context):
                    return StartOutput(stdout_payload={"context": context})
                def live_sessions(self):
                    return []
                def hooks_config(self, command, *, relay=None, boundary=None):
                    return {}

            ADAPTER = HealthyHost()
            """
        ),
        encoding="utf-8",
    )

    found = discovery.discover_hosts(
        hosts_dir=tmp_path,
        entry_points_group=None,
        which=lambda name: "/usr/bin/healthy-bin" if name == "healthy-bin" else None,
    )

    assert set(found.adapters) == {"healthy"}
    assert set(found.present) == {"healthy"}
    failed_sources = {Path(e.source).name for e in found.errors}
    assert failed_sources == {"broken_import.py", "broken_syntax.py", "broken_contract.py"}


# ---------------------------------------------------------------------------
# Recorded hook payloads across Claude Code, Codex, Gemini CLI, and agy
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("host", "payload", "expected_attention"),
    [
        # Claude Code
        (
            HostId.CLAUDE_CODE.value,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "cc-1",
                "cwd": "/w/mycelium",
                "prompt": "Fix the bug",
                "prompt_id": "p-1",
            },
            ("working", None),
        ),
        (
            HostId.CLAUDE_CODE.value,
            {
                "hook_event_name": "Notification",
                "session_id": "cc-1",
                "notification_type": "permission_prompt",
            },
            ("blocked", "permission"),
        ),
        (
            HostId.CLAUDE_CODE.value,
            {
                "hook_event_name": "Stop",
                "session_id": "cc-1",
                "prompt_id": "p-1",
                "last_assistant_message": "Done.",
            },
            ("your_turn", None),
        ),
        (
            HostId.CLAUDE_CODE.value,
            {
                "hook_event_name": "StopFailure",
                "session_id": "cc-1",
                "prompt_id": "p-1",
            },
            ("your_turn", None),
        ),
        # Codex (PermissionRequest replaces Claude Code's Notification)
        (
            HostId.CODEX.value,
            {
                "hook_event_name": "UserPromptSubmit",
                "session_id": "cx-1",
                "cwd": "/w/mycelium",
                "prompt": "Run tests",
                "turn_id": "t-1",
                "model": "gpt-5-codex",
            },
            ("working", None),
        ),
        (
            HostId.CODEX.value,
            {
                "hook_event_name": "PermissionRequest",
                "session_id": "cx-1",
                "cwd": "/w/mycelium",
                "tool_name": "shell",
            },
            ("blocked", "permission"),
        ),
        (
            HostId.CODEX.value,
            {
                "hook_event_name": "Stop",
                "session_id": "cx-1",
                "turn_id": "t-1",
                "last_assistant_message": "Tests passed.",
            },
            ("your_turn", None),
        ),
        (
            HostId.CODEX.value,
            {
                "hook_event_name": "Interrupt",
                "session_id": "cx-1",
                "turn_id": "t-1",
            },
            ("your_turn", None),
        ),
        # Gemini CLI (BeforeAgent / AfterTool / Notification:ToolPermission / AfterAgent)
        (
            HostId.GEMINI_CLI.value,
            {
                "hook_event_name": "BeforeAgent",
                "session_id": "gm-1",
                "cwd": "/w/mycelium",
                "prompt": "Explain the module",
                "model": "gemini-2.5-pro",
            },
            ("working", None),
        ),
        (
            HostId.GEMINI_CLI.value,
            {
                "hook_event_name": "AfterTool",
                "session_id": "gm-1",
                "cwd": "/w/mycelium",
                "tool_name": "read_file",
            },
            ("working", None),
        ),
        (
            HostId.GEMINI_CLI.value,
            {
                "hook_event_name": "Notification",
                "session_id": "gm-1",
                "notification_type": "ToolPermission",
            },
            ("blocked", "permission"),
        ),
        (
            HostId.GEMINI_CLI.value,
            {
                "hook_event_name": "AfterAgent",
                "session_id": "gm-1",
                "prompt_response": "Here is the summary.",
            },
            ("your_turn", None),
        ),
        # Antigravity (agy 1.5.32 strict protojson camelCase)
        (
            HostId.AGY.value,
            {
                "hookEventName": "PreInvocation",
                "conversationId": "agy-root-1",
                "rootConversationId": "agy-root-1",
                "cwd": "/w/mycelium",
                "invocationNum": 0,
                "lastUserInput": "Check the tests",
                "modelName": "gemini-4-neon-high",
            },
            ("working", None),
        ),
        (
            HostId.AGY.value,
            {
                "hookEventName": "PostToolUse",
                "conversationId": "agy-root-1",
                "rootConversationId": "agy-root-1",
                "cwd": "/w/mycelium",
                "toolCall": {"id": "c1", "name": "read_file", "args": {"Path": "/w/mycelium/a.py"}},
            },
            ("working", None),
        ),
        (
            HostId.AGY.value,
            {
                "hookEventName": "Stop",
                "conversationId": "agy-root-1",
                "rootConversationId": "agy-root-1",
                "cwd": "/w/mycelium",
                "terminationReason": "NO_TOOL_CALL",
                "fullyIdle": True,
                "continuationActive": False,
            },
            ("your_turn", None),
        ),
    ],
)
def test_recorded_payloads_map_to_expected_mycelium_state(
    monkeypatch: pytest.MonkeyPatch,
    host: str,
    payload: dict[str, Any],
    expected_attention: tuple[str, str | None],
) -> None:
    sent: list[tuple[str, str | None, str | None]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(
        sync,
        "report",
        lambda _ref, _cwd, att, blk, **kw: sent.append((att, blk, kw.get("agent"))),
    )
    monkeypatch.setattr(sync, "reconcile", lambda **_k: False)

    code, _ = _run_hook(payload, monkeypatch, argv=["--host", host])

    assert code == 0
    assert sent == [(expected_attention[0], expected_attention[1], host)]


def test_agy_session_start_emits_strict_protojson_inject_steps_and_model(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[dict[str, Any]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)

    def fake_open(ref: str, cwd: str, **kw: Any) -> tuple[dict[str, Any], str, None]:
        opened.append({"ref": ref, "cwd": cwd, **kw})
        return {"id": "sid-agy", "project": "mycelium"}, "agy-join-key", None

    monkeypatch.setattr(sync, "open_session", fake_open)
    monkeypatch.setattr(session_hook, "_detached", lambda *_a, **_k: None)

    code, out = _run_hook(
        {
            "hookEventName": "SessionStart",
            "conversationId": "conv-123",
            "rootConversationId": "conv-123",
            "workspacePaths": ["/w/mycelium"],
            "modelName": "gemini-4-neon-high",
            "cwd": "/w/mycelium",
        },
        monkeypatch,
        argv=["--host", "agy"],
    )

    assert code == 0
    assert opened == [
        {
            "ref": "conv-123",
            "cwd": "/w/mycelium",
            "agent": "agy",
            "model": "gemini-4-neon-high",
            "accepts_messages": False,
            "succeeds": None,
            "succeeds_prompt": None,
            # agy's start names no source, and its waits carry no prompt time.
            "start": None,
            "reports_person_prompts": False,
        }
    ]
    parsed = json.loads(out)
    # Strict protojson camelCase: only injectSteps is allowed on agy SessionStart.
    assert list(parsed.keys()) == ["injectSteps"]
    msg = parsed["injectSteps"][0]["systemMessage"]["systemMessage"]
    assert "Antigravity (agy)" in msg
    assert "join_key='agy-join-key'" in msg


def test_agy_subagent_and_preinvocation_dedupe_and_fully_idle_and_transcript_reply(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    reports: list[dict[str, Any]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)

    def fake_report(ref: str, cwd: str, att: str, blk: str | None, **kw: Any) -> None:
        reports.append({"ref": ref, "att": att, "blk": blk, **kw})
        st = agent_host.load_state(ref) or HookState(ref, "sid-1", "", agent="agy")
        st.sent = f"{att}:{blk or ''}"
        if kw.get("prompt_hash"):
            st.last_prompt_hash = kw["prompt_hash"]
        if kw.get("model"):
            st.model = kw["model"]
        agent_host.save_state(st)

    monkeypatch.setattr(sync, "report", fake_report)

    # 1. Subagent event is ignored (does not pollute sessions list).
    code, _ = _run_hook(
        {
            "hookEventName": "SessionStart",
            "conversationId": "sub-999",
            "rootConversationId": "root-111",
            "cwd": "/w/mycelium",
        },
        monkeypatch,
        argv=["--host", "agy"],
    )
    assert code == 0
    assert reports == []

    # 2. First PreInvocation(0) sends prompt; duplicate after subagent reply is skipped.
    pre_payload = {
        "hookEventName": "PreInvocation",
        "conversationId": "root-111",
        "rootConversationId": "root-111",
        "cwd": "/w/mycelium",
        "invocationNum": 0,
        "lastUserInput": "Run the migration",
        "modelName": "gemini-4-neon-high",
    }
    _run_hook(pre_payload, monkeypatch, argv=["--host", "agy"])
    _run_hook(pre_payload, monkeypatch, argv=["--host", "agy"])
    assert len(reports) == 1
    assert reports[0]["prompt"] == "Run the migration"

    # 3. Stop with fullyIdle=False (waiting on subagent) does not flip to your_turn.
    _run_hook(
        {
            "hookEventName": "Stop",
            "conversationId": "root-111",
            "rootConversationId": "root-111",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": False,
        },
        monkeypatch,
        argv=["--host", "agy"],
    )
    assert len(reports) == 1

    # 4. Stop with fullyIdle=True reads final PLANNER_RESPONSE from transcriptPath.
    transcript = tmp_path / "transcript_full.jsonl"
    transcript.write_text(
        "\n".join(
            [
                json.dumps({"type": "USER_INPUT", "content": "Run the migration"}),
                json.dumps(
                    {
                        "type": "PLANNER_RESPONSE",
                        "model": "gemini-4-neon-high",
                        "content": "Migration 0102 applied cleanly.",
                    }
                ),
            ]
        )
        + "\n",
        encoding="utf-8",
    )
    _run_hook(
        {
            "hookEventName": "Stop",
            "conversationId": "root-111",
            "rootConversationId": "root-111",
            "terminationReason": "NO_TOOL_CALL",
            "fullyIdle": True,
            "transcriptPath": str(transcript),
        },
        monkeypatch,
        argv=["--host", "agy"],
    )
    assert len(reports) == 2
    assert reports[1]["att"] == "your_turn"
    assert reports[1]["reply"] == "Migration 0102 applied cleanly."
    assert reports[1]["model"] == "gemini-4-neon-high"


#: Each host's start of a session, and what its payload carries besides when a
#: subagent is meant. Which hosts send one, 25 December 2026:
#: - Claude Code does, at a subagent's compaction (recorded).
#: - Codex does not: its start hook runs for a root thread alone, and the
#:   payload has no field for a subagent (``hook_runtime.rs`` and
#:   ``schema.rs``, rev. f8cc658d).
#: - Gemini CLI has no field for one in any payload, and starts nothing for a
#:   subagent (``hooks/types.ts`` and the callers of the start, rev. 65067659).
#: - agy names the subagent's own conversation beside its root (1.5.32).
#: The two that send none are held to the rule all the same: a release that
#: began to would otherwise bring the defect back.
_STARTS: dict[HostId, tuple[dict[str, Any], dict[str, Any]]] = {
    HostId.CLAUDE_CODE: (
        {"hook_event_name": "SessionStart", "session_id": "h-1", "source": "compact"},
        {"agent_id": "a-1", "agent_type": "general-purpose"},
    ),
    HostId.CODEX: (
        {"hook_event_name": "SessionStart", "session_id": "h-1", "source": "compact"},
        {"agent_id": "a-1", "agent_type": "default"},
    ),
    HostId.GEMINI_CLI: (
        {"hook_event_name": "SessionStart", "session_id": "h-1", "source": "startup"},
        {"agent_id": "a-1"},
    ),
    HostId.AGY: (
        {"hookEventName": "SessionStart", "conversationId": "h-1", "rootConversationId": "h-1"},
        {"conversationId": "a-1"},
    ),
}


@pytest.fixture
def opened(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """The sessions the hook opens, on a server that opens every one."""
    refs: list[str] = []

    def fake_open(ref: str, _cwd: str, **_k: Any) -> tuple[dict[str, Any], str, None]:
        refs.append(ref)
        return {"id": "sid", "project": "mycelium"}, "k3y", None

    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(sync, "open_session", fake_open)
    monkeypatch.setattr(sync, "start_context", lambda _sid: "composed")
    monkeypatch.setattr(session_hook, "_detached", lambda *_a, **_k: None)
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    return refs


@pytest.mark.parametrize("host", list(HostId))
def test_a_start_that_names_a_subagent_opens_nothing_on_any_host(
    host: HostId, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Seen failing on 95126e42 for every host but agy, whose adapter answers
    no event of a subagent."""
    own, of_a_subagent = _STARTS[host]

    _, told = _run_hook(own, monkeypatch, argv=["--host", host.value])
    assert opened == ["h-1"] and "k3y" in told

    code, out = _run_hook({**own, **of_a_subagent}, monkeypatch, argv=["--host", host.value])
    assert (code, out, opened) == (0, "", ["h-1"])


#: What a payload can hold where a subagent's id would be, and name nobody.
_NOBODY = ["", "  ", None]


@pytest.mark.parametrize("nobody", _NOBODY)
@pytest.mark.parametrize("host", [HostId.CLAUDE_CODE, HostId.CODEX, HostId.GEMINI_CLI])
def test_a_start_whose_agent_id_names_nobody_is_the_sessions_own(
    host: HostId, nobody: str | None, opened: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """Dropped for a subagent's, it would leave the session without its text
    and its key, and nothing would say so. agy is not here: it names a
    subagent by its conversation and reads no ``agent_id``.

    Seen failing for each host, empty and blank, with the guard on the key of
    the payload in place of the event's id; and with the event keeping a
    blank id, or an empty one."""
    own, _ = _STARTS[host]

    _, told = _run_hook({**own, "agent_id": nobody}, monkeypatch, argv=["--host", host.value])

    assert opened == ["h-1"] and "k3y" in told


def test_unknown_host_flag_in_hook_logs_and_never_fails_session(
    monkeypatch: pytest.MonkeyPatch, _state: Path
) -> None:
    code, out = _run_hook(
        {"hook_event_name": "Stop", "session_id": "s-1"},
        monkeypatch,
        argv=["--host", "does_not_exist"],
    )
    assert code == 0
    assert out == ""
    assert "does_not_exist" in (_state / "hooks.log").read_text(encoding="utf-8")


# ---------------------------------------------------------------------------
# Fake host implementing the real AgentHostAdapter contract (failures included)
# ---------------------------------------------------------------------------


class FakeAgentHost:
    """Test double implementing the real :class:`AgentHostAdapter` contract,
    including registry failure and malformed payload modes."""

    def __init__(
        self,
        host_id: str,
        *,
        present: bool = True,
        live_registry: bool = True,
        sessions: list[LiveSession] | None = None,
        registry_error: HostRegistryError | None = None,
        parse_error: Exception | None = None,
    ) -> None:
        self.host_id = host_id
        self.display_name = f"Fake ({host_id})"
        self.binary_name = f"{host_id}-bin"
        self.capabilities = HostCapabilities(
            live_registry=live_registry,
            lifecycle_events=True,
            context_injection=True,
            wake=False,
            usage_export=False,
            hub_session_id=False,
        )
        self.hook_events = frozenset({"Start", "Wait", "Done"})
        self.hooks_key = "hooks"
        self._present = present
        self._sessions = sessions or []
        self._registry_error = registry_error
        self._parse_error = parse_error

    def is_present(self, *, which: Callable[[str], str | None] = lambda _: None) -> bool:
        del which
        return self._present

    def parse_hook(self, payload: dict[str, Any], *, state: LastSent | None = None) -> HookEvent:
        del state
        if self._parse_error is not None:
            raise self._parse_error
        ev = str(payload.get("ev") or "")
        ref = str(payload.get("id") or "")
        if ev == "Start":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.START,
                host_ref=ref,
                cwd=str(payload.get("cwd") or ""),
                model=payload.get("model"),
                agent_id=payload.get("agent_id"),
                raw_event=ev,
            )
        if ev == "Wait":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                attention="blocked",
                blocked_on="permission",
                raw_event=ev,
            )
        if ev == "Done":
            return HookEvent(
                host=self.host_id,
                kind=HookEventKind.ATTENTION,
                host_ref=ref,
                attention="your_turn",
                is_turn_end=True,
                raw_event=ev,
            )
        return HookEvent(host=self.host_id, kind=HookEventKind.NOOP, host_ref=ref, raw_event=ev)

    def format_start_output(self, context: str) -> StartOutput:
        return StartOutput(stdout_payload={"fakeContext": context})

    def live_sessions(self) -> list[LiveSession]:
        if not self.capabilities.live_registry:
            return []
        if self._registry_error is not None:
            raise self._registry_error
        return list(self._sessions)

    def hooks_config(
        self, command: str, *, relay: str | None = None, boundary: str | None = None
    ) -> dict[str, Any]:
        del relay
        return {"Start": [{"command": f"{command} --host {self.host_id}"}]}


@pytest.mark.parametrize("nobody", _NOBODY)
def test_an_adapter_may_pass_on_an_agent_id_that_names_nobody(
    nobody: str | None, opened: list[str], capsys: pytest.CaptureFixture[str]
) -> None:
    """An adapter of another package has no copy of the rule to forget. Seen
    failing, empty and blank, while each adapter here held its own."""
    host = FakeAgentHost("fake_ok")

    session_hook.handle({"ev": "Start", "id": "f-1", "agent_id": nobody}, adapter=host)
    assert opened == ["f-1"] and "k3y" in capsys.readouterr().out

    session_hook.handle({"ev": "Start", "id": "f-1", "agent_id": "a-1"}, adapter=host)
    assert opened == ["f-1"] and capsys.readouterr().out == ""


def test_fake_host_exercises_contract_and_isolated_registry_failures(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    good = FakeAgentHost(
        "fake_ok",
        sessions=[
            LiveSession(
                host_ref="f-1",
                pid=42,
                cwd="/w/mycelium",
                kind="interactive",
                status="waiting",
                waiting_for="permission prompt",
                name="demo",
                agent="fake_ok",
            )
        ],
    )
    failing = FakeAgentHost(
        "fake_err",
        registry_error=HostRegistryError("malformed JSON", "fake_err list --json"),
    )
    no_reg = FakeAgentHost("fake_noreg", live_registry=False)
    assert isinstance(good, AgentHostAdapter)
    assert isinstance(failing, AgentHostAdapter)
    assert isinstance(no_reg, AgentHostAdapter)

    discovery = DiscoveryResult(
        adapters={"fake_ok": good, "fake_err": failing, "fake_noreg": no_reg},
        present={"fake_ok": good, "fake_err": failing, "fake_noreg": no_reg},
    )
    sessions, notes = collect_live_sessions(discovery=discovery)
    assert [s.host_ref for s in sessions] == ["f-1"]
    assert any("fake_err list --json" in n for n in notes)

    # Hook execution against the fake host works without touching Claude Code.
    sent: list[tuple[str, str | None, str | None]] = []
    monkeypatch.setattr(sync, "logged_in", lambda: True)
    monkeypatch.setattr(
        sync, "report", lambda _r, _c, att, blk, **kw: sent.append((att, blk, kw.get("agent")))
    )
    assert session_hook.handle({"ev": "Wait", "id": "f-1"}, adapter=good) == 0
    assert sent == [("blocked", "permission", "fake_ok")]

    # A fake host that raises during parse_hook surfaces cleanly when called directly.
    exploding = FakeAgentHost("fake_boom", parse_error=RuntimeError("bad wire shape"))
    with pytest.raises(RuntimeError, match="bad wire shape"):
        session_hook.handle({"ev": "Wait", "id": "f-2"}, adapter=exploding)


def _drawn(rows: list[dict[str, Any]], width: int = 100) -> str:
    from rich.console import Console

    from mycelium_cli.cmds import session as cmd

    now = dt.datetime.now(dt.UTC)
    said = {"attention": "working", "group": "working", "held": [], "heard_at": now.isoformat()}
    console = Console(width=width, record=True, file=io.StringIO())
    view = cmd.View(rows=[{**said, **r} for r in rows], now=now, panes={}, notes=[])
    console.print(cmd.render(view, keys=False))
    return console.export_text()


def test_the_terminal_says_what_each_session_lacks() -> None:
    """At 18317230 it said only that wake was missing, on a wide terminal: a
    service that cannot ask for a permission looked like one lacking nothing."""
    row = {"agent": "nobody", "agent_name": "Nobody"}
    drawn = _drawn(
        [
            {**row, "session_id": "1", "title": "one", "missing_capabilities": ["resume", "wake"]},
            {**row, "session_id": "2", "title": "two", "missing_capabilities": ["resume", "wake"]},
            {**row, "session_id": "3", "title": "three", "missing_capabilities": ["resume"]},
            {**row, "session_id": "4", "title": "four", "missing_capabilities": None},
            {**row, "session_id": "5", "title": "five", "missing_capabilities": []},
            {"session_id": None, "agent": "unknown", "label": "w", "missing_capabilities": None},
            {"session_id": "local:1", "agent": "nobody", "title": "seen here"},
            {**row, "session_id": "6", "title": "[b]six[/b]", "missing_capabilities": ["later"]},
        ]
    )
    assert [line.strip() for line in drawn.splitlines() if "): " in line] == [
        "Nobody (one, two): cannot be resumed, wake unavailable",
        "Nobody (three): cannot be resumed",
        "Nobody (four): capabilities not declared",
        "Nobody ([b]six[/b]): later",
    ]


def test_the_terminal_has_words_for_every_capability_at_any_width() -> None:
    every = [c.value for c in HostCapability]
    row = {"session_id": "1", "agent": "nobody", "title": "t", "missing_capabilities": every}
    drawn = " ".join(_drawn([row], width=60).split())
    assert "cannot ask for a permission, takes messages only between turns" in drawn
    assert not [c for c in every if "_" in c and c in drawn]


def test_a_services_name_and_a_sessions_name_are_drawn_as_text() -> None:
    """Both are words from outside. As plain strings in the table they were
    read as markup: the brackets vanished and the style applied."""
    row = {
        "session_id": "s-1",
        "agent": "nobody",
        "agent_name": "[b]No[/b]",
        "title": "[b]t[/b]",
        "missing_capabilities": [],
    }
    drawn = _drawn([row], width=200)
    assert "[b]No[/b]" in drawn
    assert "[b]t[/b]" in drawn
