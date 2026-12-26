"""Which hooks a machine has that delivers a person's methods, and how it
comes to have them (docs/adr/0134, decisions 4 and 5): one process that the
session waits for at an event, none twice for one thing, and on every other
machine what there was before."""

from __future__ import annotations

import copy
import json
import re
import sys
import types
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest

from agent_harness_adapters import discovery
from agent_harness_adapters.adapter import AgentHostAdapter, DeliveringHost
from agent_harness_adapters.delivery import EventKind, OutputKind, ToolKind
from mycelium_cli import delivering, hook_entry, shadow_switches
from mycelium_cli.cmds import doctor
from mycelium_cli.cmds import session as session_cmd
from mycelium_cli.hook_entry import Asked, Mode
from mycelium_cli.http import CLIError

HOSTS = ("agy", "claude_code", "codex", "gemini_cli")
MINE = "/opt/mine/mycelium-hook"


class Small:
    """What is asked of a deliverer when hooks are installed."""

    def __init__(self) -> None:
        self.on = True
        self.refusable = frozenset({ToolKind.SHELL})

    def delivers(self) -> bool:
        return self.on


@pytest.fixture(autouse=True)
def _executables_exist(monkeypatch: pytest.MonkeyPatch) -> None:
    """Whether a path is there is another test's: these are of what runs."""
    monkeypatch.setattr("shutil.which", lambda name, **_k: str(name))


@pytest.fixture
def small(monkeypatch: pytest.MonkeyPatch) -> Small:
    deliverer = Small()
    module = types.ModuleType(delivering.MODULE)
    module.__dict__[delivering.NAME] = deliverer
    monkeypatch.setitem(sys.modules, delivering.MODULE, module)
    return deliverer


def _host(name: str) -> AgentHostAdapter:
    return discovery.get_host(name)


def _ours(block: dict[str, Any]) -> Iterator[tuple[str, Asked, dict[str, Any]]]:
    for event, entries in block.items():
        for entry in session_cmd.our_hooks(entries):
            read = hook_entry.read(entry, MINE)
            assert read is not None, entry
            yield event, read.asked, entry


def _table(block: dict[str, Any]) -> dict[str, list[str]]:
    """Each event's commands, without what they have in common."""
    return {
        event: [
            f"{e['command'].removeprefix(MINE).strip()}{' async' if e.get('async') else ''}"
            f" {e['timeout']}".strip()
            for e in session_cmd.our_hooks(entries)
        ]
        for event, entries in block.items()
    }


# ---------------------------------------------------------------------------
# What there is
# ---------------------------------------------------------------------------


def test_the_hooks_of_claude_code_on_a_machine_that_delivers(small: Small) -> None:
    del small
    assert _table(session_cmd.hooks_block(MINE, relay=True)) == {
        "SessionStart": ["--deliver --with-relay 10", "--deliver 1 30", "--deliver 2 30"],
        "SubagentStart": [f"--deliver {n} 30" for n in (1, 2, 3, 4)],
        "UserPromptSubmit": ["--deliver 30"],
        "PreToolUse": ["--deliver 30"],
        "PostToolBatch": ["--deliver 30"],
        "Stop": ["--deliver 30", "--boundary 15"],
        "SubagentStop": ["--deliver 30"],
        "PostToolUseFailure": ["async 15"],
        "Notification": ["async 15"],
        "StopFailure": ["async 15"],
        "PreCompact": ["async 5"],
        "SessionEnd": ["5"],
    }


@pytest.mark.parametrize("host", HOSTS)
@pytest.mark.parametrize("why", ["no deliverer", "it does not deliver"])
def test_any_other_machine_has_the_hooks_it_had(
    host: str, why: str, request: pytest.FixtureRequest
) -> None:
    """The same entries, so not one process more at any event: none of them
    has the option without which nobody looks for a deliverer."""
    if why != "no deliverer":
        request.getfixturevalue("small").on = False
    adapter = _host(host)
    block = session_cmd.wanted_hooks(adapter, MINE)
    assert block == adapter.hooks_config(MINE, boundary="--boundary")
    assert {asked.mode for _, asked, _ in _ours(block)} <= {Mode.ATTENTION, Mode.BOUNDARY}
    count = {"agy": 4, "claude_code": 10, "codex": 7, "gemini_cli": 6}[host]
    assert sum(1 for _ in _ours(block)) == count


@pytest.mark.parametrize("host", HOSTS)
def test_every_event_that_delivers_is_waited_for_and_none_is_reported_twice(
    host: str, small: Small
) -> None:
    del small
    adapter = _host(host)
    assert isinstance(adapter, DeliveringHost)
    block = session_cmd.wanted_hooks(adapter, MINE)
    unit = 1000 if host == "gemini_cli" else 1
    observing = set(adapter.hooks_config(MINE)) - {"PostToolUse"}
    assert set(block) == set(adapter.delivery.events) | observing
    for event in block:
        asked = [a for e, a, _ in _ours(block) if e == event]
        reports = [a for a in asked if a.mode is not Mode.BOUNDARY and a.copy is None]
        assert len(reports) == (0 if event == "SubagentStart" else 1), event
    for event, a, entry in _ours(block):
        assert (a.mode is Mode.DELIVER) == (
            event in adapter.delivery.events and a.mode is not Mode.BOUNDARY
        )
        if a.mode is Mode.DELIVER:
            assert "async" not in entry
            opens = event == "SessionStart" and a.copy is None
            assert entry["timeout"] == (10 if opens else 30) * unit
        # Whose payload may not name its event is told it.
        assert a.event == (event if host == "agy" else None)
    copies = adapter.delivery.start_copies
    numbered = [a.copy for e, a, _ in _ours(block) if e == "SessionStart" and a.copy]
    assert numbered == list(range(1, copies.session + 1))


@pytest.mark.parametrize("host", HOSTS)
def test_a_call_is_waited_for_only_where_it_may_be_refused_or_change_files(
    host: str, small: Small
) -> None:
    adapter = _host(host)
    assert isinstance(adapter, DeliveringHost)
    (event,) = adapter.delivery.host_events(EventKind.CALL_ASKED)
    every = (*adapter.delivery.tools, "WebSearch", "mcp__hub__read_file", "BashOutput")
    for kinds in (set(), {ToolKind.READ}, {ToolKind.WRITE, ToolKind.DELEGATE, ToolKind.OTHER}):
        small.refusable = frozenset(kinds)
        (group,) = session_cmd.wanted_hooks(adapter, MINE)[event]
        matcher = group["matcher"]
        if host == "claude_code":  # which compares a name of letters and bars whole
            matcher = f"^({matcher})$"
        run = {t for t in every if re.search(matcher, t)}
        assert run == set(adapter.delivery.tools_of({ToolKind.SHELL, *kinds}))
        assert run


def test_the_shadow_sees_on_such_a_machine_what_it_sees_on_another(small: Small) -> None:
    del small
    needed = shadow_switches.EVENTS - {"PostToolUse"} | {shadow_switches.STEP}
    assert needed <= set(session_cmd.hooks_block(MINE))
    assert needed <= shadow_switches.READ


def test_codex_takes_the_start_text_whole(small: Small) -> None:
    """Over 2,500 tokens it shows a preview unless the entry says otherwise."""
    codex = _host("codex")
    for on in (False, True):
        small.on = on
        block = session_cmd.wanted_hooks(codex, MINE)
        limits = {
            (event, asked.copy): entry.get("additionalContextLimit")
            for event, asked, entry in _ours(block)
        }
        assert limits.pop(("SessionStart", None)) == 5_000
        assert set(limits.values()) == {None}


# ---------------------------------------------------------------------------
# How a machine comes to have them, and to have them no more
# ---------------------------------------------------------------------------

THEIRS = {"type": "command", "command": "/home/x/bin/notify --deliver", "timeout": 3}


def _settings(adapter: AgentHostAdapter, *, relay: bool = False) -> dict[str, Any]:
    """The hooks of a machine that only observes, and beside each of them, in
    the same group where there is one, the person's own."""
    document: dict[str, Any] = {"theme": "dark"}
    session_cmd.merge_host_hooks(document, adapter, MINE, relay=relay or None)
    for entries in document[adapter.hooks_key].values():
        group = entries[0]
        (group["hooks"] if "hooks" in group else entries).append(dict(THEIRS))
    return document


def _count(document: Any) -> int:
    return json.dumps(document).count(json.dumps(THEIRS))


@pytest.mark.parametrize("host", HOSTS)
def test_the_hooks_change_kind_and_change_back(host: str, small: Small) -> None:
    adapter = _host(host)
    small.on = False
    before = _settings(adapter)
    document = copy.deepcopy(before)

    small.on = True
    changed = session_cmd.merge_host_hooks(document, adapter, MINE)
    assert isinstance(adapter, DeliveringHost)
    assert set(adapter.delivery.events) <= set(changed)
    wanted = [(e, a) for e, a, _ in _ours(session_cmd.wanted_hooks(adapter, MINE))]
    assert sorted(map(str, wanted)) == sorted(
        str((e, a)) for e, a, _ in _ours(document[adapter.hooks_key])
    )
    assert _count(document) == _count(before)
    assert session_cmd.merge_host_hooks(document, adapter, MINE) == []

    small.on = False
    assert session_cmd.merge_host_hooks(document, adapter, MINE)
    assert _count(document) == _count(before)
    left = document[adapter.hooks_key]
    assert {e: sorted(t) for e, t in _table(left).items()} == {
        e: sorted(t) for e, t in _table(before[adapter.hooks_key]).items()
    }
    assert session_cmd.merge_host_hooks(document, adapter, MINE) == []
    assert document["theme"] == "dark"


def test_a_change_of_kind_keeps_the_relay_and_the_installation(small: Small) -> None:
    """Both are the person's choices."""
    claude = _host("claude_code")
    small.on = False
    document = _settings(claude, relay=True)
    small.on = True
    session_cmd.merge_host_hooks(document, claude, "/opt/other/mycelium-hook")
    starts = [e["command"] for e in session_cmd.our_hooks(document["hooks"]["SessionStart"])]
    assert starts == [
        f"{MINE} --deliver --with-relay",
        f"{MINE} --deliver 1",
        f"{MINE} --deliver 2",
    ]
    session_cmd.merge_host_hooks(document, claude, MINE, relay=False)
    assert MINE + " --deliver" in json.dumps(document)
    assert "--with-relay" not in json.dumps(document)
    session_cmd.merge_host_hooks(document, claude, MINE, relay=True)
    assert json.dumps(document).count("--with-relay") == 1
    small.on = False
    session_cmd.merge_host_hooks(document, claude, MINE)
    starts = [e["command"] for e in session_cmd.our_hooks(document["hooks"]["SessionStart"])]
    assert starts == [f"{MINE} --with-relay"]


def test_methods_that_begin_to_refuse_a_kind_of_tool_change_one_entry(small: Small) -> None:
    claude = _host("claude_code")
    document: dict[str, Any] = {}
    session_cmd.merge_host_hooks(document, claude, MINE)
    small.refusable = frozenset({ToolKind.SHELL, ToolKind.READ})
    assert session_cmd.merge_host_hooks(document, claude, MINE) == ["PreToolUse"]
    (group,) = document["hooks"]["PreToolUse"]
    assert group["matcher"] == "Bash|Read"
    assert session_cmd.merge_host_hooks(document, claude, MINE) == []


def test_two_entries_that_only_observe_are_both_replaced(small: Small) -> None:
    claude = _host("claude_code")
    same = {"hooks": [{"type": "command", "command": MINE}]}
    document = {"hooks": {"UserPromptSubmit": [same, copy.deepcopy(same)]}}
    session_cmd.merge_host_hooks(document, claude, MINE)
    assert _table(document["hooks"])["UserPromptSubmit"] == ["--deliver 30"]


def test_an_entry_in_a_form_not_ours_is_left_and_nothing_is_put_beside_it(small: Small) -> None:
    claude = _host("claude_code")
    wrapped = [{"hooks": [{"type": "command", "command": f"nice {MINE}"}]}]
    document: dict[str, Any] = {"hooks": {"PostToolBatch": wrapped, "PostToolUse": wrapped}}
    changed = session_cmd.merge_host_hooks(document, claude, MINE)
    assert not {"PostToolBatch", "PostToolUse"} & set(changed)
    assert document["hooks"]["PostToolBatch"] == wrapped


def test_an_event_of_the_persons_choice_keeps_our_entry(small: Small) -> None:
    """Our command on an event neither kind of machine has it on."""
    claude = _host("claude_code")
    chosen = [{"hooks": [{"type": "command", "command": MINE}]}]
    document: dict[str, Any] = {"hooks": {"CwdChanged": copy.deepcopy(chosen)}}
    for on in (True, False):
        small.on = on
        session_cmd.merge_host_hooks(document, claude, MINE)
        assert document["hooks"]["CwdChanged"] == chosen


def test_hooks_that_do_not_deliver_fail_the_doctor_on_a_machine_that_does(
    small: Small, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    claude = _host("claude_code")
    path = tmp_path / "settings.json"
    monkeypatch.setattr(session_cmd, "host_settings_path", lambda _a: path)
    monkeypatch.setattr("os.path.samefile", lambda a, b: a == b)
    small.on = False
    document: dict[str, Any] = {}
    session_cmd.merge_host_hooks(document, claude, MINE)
    path.write_text(json.dumps(document))
    assert doctor.check_hooks(claude, MINE).status is doctor.Status.PASS
    small.on = True
    found = doctor.check_hooks(claude, MINE)
    assert found.status is doctor.Status.FAIL
    assert "PostToolBatch" in found.message
    session_cmd.merge_host_hooks(document, claude, MINE)
    path.write_text(json.dumps(document))
    assert doctor.check_hooks(claude, MINE).status is doctor.Status.PASS


def test_a_deliverer_that_does_not_answer_changes_no_settings(
    small: Small, monkeypatch: pytest.MonkeyPatch
) -> None:
    def broken() -> bool:
        raise OSError(5, "Input/output error")

    monkeypatch.setattr(small, "delivers", broken)
    document: dict[str, Any] = {}
    with pytest.raises(CLIError, match="Input/output error"):
        session_cmd.merge_host_hooks(document, _host("claude_code"), MINE)
    assert document in ({}, {"hooks": {}})


def test_the_boundary_refuses_an_end_in_the_words_of_the_host() -> None:
    stop = {"hook_event_name": "Stop", "session_id": "s"}
    claude = _host("claude_code")
    assert delivering.refuse_end(stop, claude, "why") == {"decision": "block", "reason": "why"}
    assert delivering.refuse_end({**stop, "stop_hook_active": True}, claude, "why") is None
    assert isinstance(claude, DeliveringHost)
    assert OutputKind.REFUSE_END in claude.delivery.events["Stop"].carries
