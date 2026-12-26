"""What each host says it can be handed, and when (docs/adr/0134, decisions 2
and 3): declared as data by its adapter, in the types the hub, the deliverer and
a driver share.

The table below is written out and not derived: it is what the record decided,
and an adapter that loses an event, or an output it can no longer give, has to
change it here in the open."""

from __future__ import annotations

import pytest

from agent_harness_adapters import discovery
from agent_harness_adapters.delivery import (
    CAPABILITY_OF,
    DRIVER_EVENTS,
    CountedOn,
    EventKind,
    HostDelivery,
    HostEvent,
    Limit,
    OutputKind,
    Over,
    Reader,
    Receipt,
    StartCause,
    TextRule,
    ToolKind,
    Unit,
)
from agent_harness_adapters.vocabulary import DeliveryCapability, HostCapability

START, STEP = OutputKind.START_CONTEXT, OutputKind.STEP_CONTEXT
CALL, END = OutputKind.REFUSE_CALL, OutputKind.REFUSE_END

#: host: event: the host's own events that give it, and what each carries.
DECIDED: dict[str, dict[EventKind, dict[str, set[OutputKind]]]] = {
    "claude_code": {
        EventKind.STARTED: {"SessionStart": {START}, "SubagentStart": {START}},
        EventKind.PROMPTED: {"UserPromptSubmit": {STEP}},
        EventKind.CALL_ASKED: {"PreToolUse": {STEP, CALL}},
        EventKind.CALLS_SETTLED: {"PostToolBatch": {STEP}},
        EventKind.ENDING: {"Stop": {END}, "SubagentStop": {END}},
    },
    "codex": {
        EventKind.STARTED: {"SessionStart": {START}, "SubagentStart": {START}},
        EventKind.PROMPTED: {"UserPromptSubmit": {STEP}},
        EventKind.CALL_ASKED: {"PreToolUse": {STEP, CALL}},
        EventKind.CALLS_SETTLED: {"PostToolUse": {STEP}},
        EventKind.ENDING: {"Stop": {END}, "SubagentStop": {END}},
    },
    "agy": {
        EventKind.STARTED: {"SessionStart": {START}},
        EventKind.PROMPTED: {"PreInvocation": {STEP}},
        EventKind.CALL_ASKED: {"PreToolUse": {CALL}},
        EventKind.CALLS_SETTLED: {"PostToolUse": set(), "PreInvocation": {STEP}},
        EventKind.ENDING: {"Stop": {END}},
    },
    "gemini_cli": {
        EventKind.STARTED: {"SessionStart": {START}, "PreCompress": set()},
        EventKind.PROMPTED: {"BeforeAgent": {STEP}},
        EventKind.CALL_ASKED: {"BeforeTool": {CALL}},
        EventKind.CALLS_SETTLED: {"AfterTool": {STEP}},
        EventKind.ENDING: {"AfterAgent": {END}},
    },
}

LACKING = {
    "claude_code": [],
    "codex": ["subagent_events", "delivery_receipt"],
    "agy": [],
    "gemini_cli": ["subagent_events", "delivery_receipt"],
}


def _of(host: str) -> HostDelivery:
    return discovery.get_host(host).delivery  # type: ignore[attr-defined, no-any-return]  # an adapter that only observes has none


@pytest.mark.parametrize("host", sorted(DECIDED))
def test_a_host_declares_the_events_and_what_answers_each(host: str) -> None:
    said = _of(host)
    for kind, wanted in DECIDED[host].items():
        assert {n: set(said.events[n].carries) for n in said.host_events(kind)} == wanted, kind
    # No event of its own fires for it: it is found among the settled calls.
    assert said.host_events(EventKind.ASKED) == said.host_events(EventKind.CALLS_SETTLED)
    assert set(said.outputs) == set(OutputKind)


@pytest.mark.parametrize("host", sorted(DECIDED))
def test_a_host_says_what_it_lacks(host: str) -> None:
    said = _of(host)
    assert said.lacking() == LACKING[host]
    assert set(said.declared()) | set(said.lacking()) == {c.value for c in DeliveryCapability}
    assert not set(said.declared()) & set(said.lacking())


def test_every_builtin_host_is_in_the_table() -> None:
    assert (
        set(DECIDED)
        == set(LACKING)
        == {h.host_id for h in discovery.discover_hosts().adapters.values()}
    )


def test_each_text_has_a_limit_with_its_unit_or_says_none_is_known() -> None:
    claude, codex = _of("claude_code"), _of("codex")
    for kind in (START, STEP):
        assert claude.outputs[kind] == TextRule(
            Limit(10_000, Unit.CHARACTERS, CountedOn.TEXT, Over.PREVIEW), Receipt.RECORD
        )
        assert codex.outputs[kind].limit == Limit(2_500, Unit.TOKENS, CountedOn.ENTRY, Over.PREVIEW)
        assert codex.outputs[kind].receipt is Receipt.NONE
    # The call that did not run, and the turn that went on, are the receipt.
    for host in DECIDED:
        for kind in (CALL, END):
            assert _of(host).outputs[kind].receipt is Receipt.ITSELF
    assert claude.outputs[CALL].limit is None


def test_a_limit_is_counted_in_its_own_unit() -> None:
    characters = Limit(4, Unit.CHARACTERS, CountedOn.TEXT, Over.PREVIEW)
    assert characters.holds("èèèè")
    assert not characters.holds("èèèèè")
    tokens = Limit(2, Unit.TOKENS, CountedOn.ENTRY, Over.PREVIEW)
    assert tokens.holds("èèèè")  # eight bytes
    assert not tokens.holds("èèèè!")
    assert tokens.size("\ud800") == 1  # half a surrogate pair is text a model can write


def test_a_compaction_is_told_where_the_host_tells_it() -> None:
    assert _of("claude_code").causes == set(StartCause)
    assert StartCause.COMPACTION in _of("gemini_cli").causes
    assert _of("agy").causes == set()


def test_only_the_prompt_of_gemini_carries_a_text_that_passes() -> None:
    passing = {(h, n) for h in DECIDED for n, e in _of(h).events.items() if e.passing}
    assert passing == {("gemini_cli", "BeforeAgent")}


#: host: what each kind of tool is called there. A name the host's reference
#: does not give is not guessed: nothing is ``delegate`` on two of them.
TOOLS = {
    "claude_code": {
        ToolKind.SHELL: {"Bash"},
        ToolKind.READ: {"Read"},
        ToolKind.WRITE: {"Write", "Edit", "MultiEdit", "NotebookEdit"},
        ToolKind.DELEGATE: {"Agent", "Task"},
    },
    "codex": {ToolKind.SHELL: {"Bash"}, ToolKind.WRITE: {"apply_patch"}},
    "agy": {
        ToolKind.SHELL: {"run_command"},
        ToolKind.READ: {"read_file"},
        ToolKind.WRITE: {"write_file", "edit_file"},
        ToolKind.DELEGATE: {"invoke_subagent"},
    },
    "gemini_cli": {
        ToolKind.SHELL: {"run_shell_command"},
        ToolKind.READ: {"read_file"},
        ToolKind.WRITE: {"write_file", "replace"},
    },
}


@pytest.mark.parametrize("host", sorted(DECIDED))
def test_a_kind_of_tool_has_its_names_on_each_host(host: str) -> None:
    said = _of(host)
    assert {k: set(said.tools_of({k})) for k in ToolKind} == {
        k: TOOLS[host].get(k, set()) for k in ToolKind
    }
    # A matcher made of `other` would name every tool there is.
    assert said.tools_of({ToolKind.OTHER}) == ()


def test_a_start_has_as_many_copies_as_its_reader_needs() -> None:
    session, subagent = Reader("s"), Reader("s", "a")
    assert [_of("claude_code").copies(r) for r in (session, subagent)] == [2, 4]
    for host in ("codex", "agy", "gemini_cli"):
        assert [_of(host).copies(r) for r in (session, subagent)] == [1, 1], host


def test_an_output_no_event_carries_is_not_declared() -> None:
    rule = TextRule(None, Receipt.NONE)
    event = HostEvent((EventKind.ENDING,), frozenset({END}))
    with pytest.raises(ValueError, match="refuse_call"):
        HostDelivery(
            events={"Stop": event},
            outputs={END: rule, CALL: rule},
            tools={},
            causes=frozenset(),
            subagents=False,
        )
    with pytest.raises(ValueError, match="refuse_end"):
        HostDelivery(
            events={"Stop": event}, outputs={}, tools={}, causes=frozenset(), subagents=False
        )


def test_a_host_that_only_starts_a_reader_says_the_rest_is_missing() -> None:
    """Receipts too: with nothing beside the start text to look for, the one
    output there is decides."""
    only = HostDelivery(
        events={"Start": HostEvent((EventKind.STARTED,), frozenset({START}))},
        outputs={START: TextRule(None, Receipt.NONE)},
        tools={},
        causes=frozenset(),
        subagents=False,
    )
    assert only.declared() == []
    assert only.host_events(EventKind.CALL_ASKED) == ()


def test_the_two_types_of_capability_stay_two() -> None:
    """An opening that names a host capability the server does not know is
    refused, so the deliverer's names never join them (decision 3)."""
    assert {c.value for c in HostCapability} == {
        "live_registry",
        "lifecycle_events",
        "context_injection",
        "wake",
        "usage_export",
        "hub_session_id",
        "resume",
        "permission_prompts",
        "messages_in_turn",
    }
    assert not {c.value for c in HostCapability} & {c.value for c in DeliveryCapability}


def test_each_output_is_one_capability_and_the_other_way_round() -> None:
    assert set(CAPABILITY_OF) == set(OutputKind)
    assert len(set(CAPABILITY_OF.values())) == len(OutputKind)


def test_a_driver_says_the_same_events() -> None:
    """All but the one that needs the kit's command, which a driver finds as an
    adapter does, among the settled calls."""
    assert set(DRIVER_EVENTS.values()) == set(EventKind) - {EventKind.ASKED}
