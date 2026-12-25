"""The hooks installed for each host are ones the host loads, and no adapter's
fault reaches a session (docs/adr/0078, amendment of 2026-12-19).

The tests of these defects were seen failing on c5c2a6f9, where:

- ``agy`` refused the whole hooks file: the events sat at its top level, where
  the host expects the name of a hook (``agy plugin validate --strict``, 1.5.32);
- Gemini CLI would have killed every hook after 5 to 30 ms, the timeouts being
  seconds where the host reads milliseconds (``hookRunner.ts``, rev. 5285d2a);
- an adapter failing at import made the hook of every host exit 1, or 2 when
  it raised ``SystemExit``, and 2 blocks the session that ran it;
- ``agy`` answered a turn that ended with no text with the reply of the turn
  before, and lost a prompt repeated in a new turn;
- Codex was configured for events it does not have, and not for ``Interrupt``.

The others (the subagent filter, the bounded tail, ``KeyboardInterrupt``, a
turn cut short with text, ``wake`` without a relay) describe behaviour that was
right and that no test held: the first three and the last were each seen
failing on the code with that behaviour taken out.
"""

from __future__ import annotations

import io
import json
import os
import shutil
import subprocess
import sys
from pathlib import Path
from typing import Any

import pytest
from typer.testing import CliRunner

import agent_harness_adapters
import mycelium_cli
from agent_harness_adapters import discovery
from agent_harness_adapters.vocabulary import HookEventKind, HostId
from mycelium_cli import agent_host, session_hook
from mycelium_cli import session_sync as sync
from mycelium_cli.agent_host import HookState
from mycelium_cli.cmds import session as session_cmd
from mycelium_core.models.agent_session import HostCapability, missing_capabilities

_PACKAGE = Path(mycelium_cli.__file__).resolve().parent
_ADAPTERS = Path(agent_harness_adapters.__file__).resolve().parent


@pytest.fixture(autouse=True)
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    return tmp_path / "state"


# ---------------------------------------------------------------------------
# What install-hooks writes
# ---------------------------------------------------------------------------


def _install(host: str, settings: Path) -> dict[str, Any]:
    result = CliRunner().invoke(
        session_cmd.app,
        ["install-hooks", "--host", host, "--settings", str(settings), "--apply"],
    )
    assert result.exit_code == 0, result.output
    written = json.loads(settings.read_text(encoding="utf-8"))
    assert isinstance(written, dict)
    return written


#: The events each host has and the attribute its handlers sit under, read in
#: the source or the installed documentation the adapter cites.
_AGY_FLAT = {"SessionStart", "PreInvocation", "PostInvocation", "Stop"}
_AGY_GROUPED = {"PreToolUse", "PostToolUse"}
_CODEX_EVENTS = {
    "PreModelRequest",
    "PostModelRequest",
    "PreToolUse",
    "PermissionRequest",
    "PostToolUse",
    "PreCompact",
    "PostCompact",
    "SessionStart",
    "SessionEnd",
    "UserPromptSubmit",
    "SubagentStart",
    "SubagentStop",
    "Stop",
    "Interrupt",
}
_GEMINI_EVENTS = {
    "BeforeTool",
    "AfterTool",
    "BeforeAgent",
    "Notification",
    "AfterAgent",
    "SessionStart",
    "SessionEnd",
    "PreCompress",
    "BeforeModel",
    "AfterModel",
    "BeforeToolSelection",
}


def test_the_agy_hooks_sit_under_a_hook_name_beside_the_persons_own(tmp_path: Path) -> None:
    """The shape only: no pipeline has the ``agy`` binary. Its own validator,
    run by hand on 2026-12-19 (1.5.32) on files ``install-hooks`` wrote,
    refused the one of c5c2a6f9 and accepted this one."""
    settings = tmp_path / "hooks.json"
    theirs = {"lint": {"PostToolUse": [{"matcher": "x", "hooks": [{"command": "./lint.sh"}]}]}}
    settings.write_text(json.dumps(theirs), encoding="utf-8")

    written = _install("agy", settings)

    assert written["lint"] == theirs["lint"]
    assert set(written) == {"lint", "mycelium"}
    ours = written["mycelium"]
    assert set(ours) == discovery.get_host("agy").hook_events
    for event, entries in ours.items():
        assert event in _AGY_FLAT | _AGY_GROUPED
        handlers = entries[0]["hooks"] if event in _AGY_GROUPED else entries
        assert handlers[0]["command"].endswith("--host agy")
        assert 5 <= handlers[0]["timeout"] <= 60  # seconds

    assert _install("agy", settings) == written  # run again: nothing added


def test_the_gemini_timeouts_are_milliseconds(tmp_path: Path) -> None:
    hooks = _install("gemini_cli", tmp_path / "settings.json")["hooks"]
    assert set(hooks) == discovery.get_host("gemini_cli").hook_events
    assert set(hooks) <= _GEMINI_EVENTS
    for event, entries in hooks.items():
        assert 5_000 <= entries[0]["hooks"][0]["timeout"] <= 60_000, event


def test_codex_is_configured_for_the_events_it_has(tmp_path: Path) -> None:
    hooks = _install("codex", tmp_path / "hooks.json")["hooks"]
    assert set(hooks) == discovery.get_host("codex").hook_events
    assert set(hooks) <= _CODEX_EVENTS
    for event, entries in hooks.items():
        assert 5 <= entries[0]["hooks"][0]["timeout"] <= 60, event  # seconds


def test_an_interrupted_codex_turn_is_the_persons() -> None:
    parsed = discovery.get_host("codex").parse_hook(
        {"hook_event_name": "Interrupt", "session_id": "cx-1", "turn_id": "t-1", "cwd": "/w"}
    )
    assert (parsed.kind, parsed.attention) == (HookEventKind.ATTENTION, "your_turn")
    assert parsed.is_turn_end
    assert parsed.turn_key == "t-1"


# ---------------------------------------------------------------------------
# A faulty adapter
# ---------------------------------------------------------------------------


def _hook_with_adapter(
    tmp_path: Path, broken: str, body: str, *, host: str
) -> subprocess.CompletedProcess[str]:
    """The real entry point in its own interpreter, on a copy of the two
    packages in which the ``broken`` adapter is ``body``."""
    root = tmp_path / "pkg"
    for package in (_PACKAGE, _ADAPTERS):
        shutil.copytree(package, root / package.name, ignore=shutil.ignore_patterns("__pycache__"))
    adapter = root / _ADAPTERS.name / "hosts" / f"{broken}.py"
    adapter.write_text(f"{body}\n", encoding="utf-8")
    payload = {"hook_event_name": "Notification", "session_id": "s-1", "cwd": str(tmp_path)}
    return subprocess.run(  # noqa: S603 - this interpreter, on a copy of our own package
        [sys.executable, "-m", "mycelium_cli.session_hook", "--host", host],
        input=json.dumps(payload),
        env={
            **os.environ,
            "PYTHONPATH": str(root),
            "MYCELIUM_STATE_DIR": str(tmp_path / "state"),
            "HOME": str(tmp_path),
        },
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )


@pytest.mark.parametrize(
    "body",
    ["raise RuntimeError('broken')", "import sys\nsys.exit(2)", "def oops(:"],
    ids=["raises", "exits", "does-not-parse"],
)
@pytest.mark.parametrize(
    ("broken", "host"),
    [("claude_code", "codex"), ("codex", "claude_code"), ("claude_code", "claude_code")],
)
def test_the_hook_exits_0_whatever_an_adapter_does(
    tmp_path: Path, broken: str, host: str, body: str
) -> None:
    r = _hook_with_adapter(tmp_path, broken, body, host=host)
    assert (r.returncode, r.stdout, r.stderr) == (0, "", "")
    log = tmp_path / "state" / "hooks.log"
    if broken == host:
        # The host that is asked for is missing, and the log says what broke.
        assert (
            "broken" in log.read_text()
            or "SystemExit" in log.read_text()
            or ("SyntaxError" in log.read_text())
        )
    else:
        assert not log.exists(), log.read_text()


def test_a_host_does_not_wait_for_the_adapter_of_another(tmp_path: Path) -> None:
    """Seen failing on c5c2a6f9: every adapter was imported for every hook,
    so one that took its time held the turn of every session."""
    r = _hook_with_adapter(
        tmp_path, "codex", "open(__file__ + '.loaded', 'w').close()", host="claude_code"
    )
    assert r.returncode == 0
    assert not list((tmp_path / "pkg").rglob("*.loaded"))


def test_an_adapter_that_exits_is_recorded_and_the_others_load(tmp_path: Path) -> None:
    (tmp_path / "quits.py").write_text("raise SystemExit(2)\n", encoding="utf-8")
    shutil.copy(_ADAPTERS / "hosts" / "agy.py", tmp_path / "agy.py")
    found = discovery.discover_hosts(hosts_dir=tmp_path, entry_points_group=None)
    assert set(found.adapters) == {"agy"}
    assert [Path(e.source).name for e in found.errors] == ["quits.py"]


def test_a_keyboard_interrupt_is_not_an_adapters_fault(tmp_path: Path) -> None:
    (tmp_path / "ctrl_c.py").write_text("raise KeyboardInterrupt\n", encoding="utf-8")
    with pytest.raises(KeyboardInterrupt):
        discovery.discover_hosts(hosts_dir=tmp_path, entry_points_group=None)


# ---------------------------------------------------------------------------
# agy: turns
# ---------------------------------------------------------------------------


class _Agy:
    """Runs agy hooks through the entry point, keeping the state a report
    leaves as ``session_sync.report`` does."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, transcript: Path) -> None:
        self._mp = monkeypatch
        self.transcript = transcript
        self.reports: list[dict[str, Any]] = []
        monkeypatch.setattr(sync, "logged_in", lambda: True)
        monkeypatch.setattr(sync, "report", self._report)

    def _report(self, ref: str, cwd: str, att: str, blk: str | None, **kw: Any) -> None:
        self.reports.append({"ref": ref, "att": att, **kw})
        st = agent_host.load_state(ref) or HookState(ref, "sid-1", "", agent="agy")
        st.sent = f"{att}:{blk or ''}"
        st.last_prompt_hash = kw.get("prompt_hash") or st.last_prompt_hash
        agent_host.save_state(st)

    def write(self, *entries: tuple[str, str]) -> None:
        with self.transcript.open("a", encoding="utf-8") as f:
            for kind, content in entries:
                f.write(json.dumps({"type": kind, "content": content}) + "\n")

    def fire(self, event: str, *, conversation: str = "root", **extra: Any) -> None:
        payload = {
            "hookEventName": event,
            "conversationId": conversation,
            "rootConversationId": "root",
            "cwd": "/w",
            "transcriptPath": str(self.transcript),
            **extra,
        }
        self._mp.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
        assert session_hook.main(["--host", "agy"]) == 0

    def prompt(self, text: str) -> None:
        self.fire("PreInvocation", invocationNum=0, lastUserInput=text)

    def stop(self, reason: str = "NO_TOOL_CALL", *, idle: bool = True) -> None:
        self.fire("Stop", terminationReason=reason, fullyIdle=idle)


@pytest.fixture
def agy(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> _Agy:
    return _Agy(monkeypatch, tmp_path / "transcript_full.jsonl")


@pytest.mark.parametrize("reason", ["ERROR", "USER_CANCELED"])
def test_a_turn_that_ends_with_no_text_has_no_reply(agy: _Agy, reason: str) -> None:
    agy.write(("USER_INPUT", "first"), ("PLANNER_RESPONSE", "answer ONE"))
    agy.prompt("first")
    agy.stop()
    assert agy.reports[-1]["reply"] == "answer ONE"

    agy.write(("USER_INPUT", "second"), ("PLANNER_RESPONSE", ""))
    agy.prompt("second")
    agy.stop(reason)
    assert agy.reports[-1]["att"] == "your_turn"
    assert "reply" not in agy.reports[-1]


def test_a_turn_cut_short_keeps_the_text_it_wrote(agy: _Agy) -> None:
    agy.write(("USER_INPUT", "go"), ("PLANNER_RESPONSE", "half an answer"))
    agy.write(("ERROR_MESSAGE", "quota"))
    agy.prompt("go")
    agy.stop("ERROR")
    assert agy.reports[-1]["reply"] == "half an answer"


def test_the_same_prompt_in_a_new_turn_is_sent_again(agy: _Agy) -> None:
    """The hook fires again with the same prompt inside one turn, when a
    subagent returns, and that one is dropped. After the turn ended it is the
    person saying it twice."""
    agy.prompt("continue")
    agy.stop(idle=False)  # waits for a subagent: the turn goes on
    agy.prompt("continue")
    assert [r.get("prompt") for r in agy.reports] == ["continue"]
    agy.stop()
    agy.prompt("continue")
    assert [r.get("prompt") for r in agy.reports] == ["continue", None, "continue"]


def test_a_subagent_reports_nothing(agy: _Agy) -> None:
    agy.fire("PreInvocation", conversation="sub", invocationNum=0, lastUserInput="inner")
    agy.fire("PostToolUse", conversation="sub", toolCall={"name": "read_file"})
    agy.fire("Stop", conversation="sub", terminationReason="NO_TOOL_CALL", fullyIdle=True)
    assert agy.reports == []


def test_only_the_tail_of_a_transcript_is_read(agy: _Agy) -> None:
    """A hook runs at every turn's end: a megabyte of tool output must not be
    read for the reply. The size is written here, not taken from the adapter,
    or the test would follow the limit wherever it went."""
    agy.write(("USER_INPUT", "go"), ("PLANNER_RESPONSE", "early text"))
    agy.write(("GENERIC", "x" * 1_048_576))
    agy.prompt("go")
    agy.stop()
    assert "reply" not in agy.reports[-1]
    agy.write(("PLANNER_RESPONSE", "final text"))
    agy.prompt("go")
    agy.stop()
    assert agy.reports[-1]["reply"] == "final text"


# ---------------------------------------------------------------------------
# Wake
# ---------------------------------------------------------------------------


@pytest.mark.parametrize("host", [h.value for h in HostId])
def test_wake_is_missing_without_a_relay(host: str) -> None:
    declared = discovery.get_host(host).capabilities
    for accepts in (True, False):
        lacks = missing_capabilities(declared.declared(), accepts_messages=accepts) or []
        assert (HostCapability.WAKE in lacks) is (accepts is False or not declared.wake)
