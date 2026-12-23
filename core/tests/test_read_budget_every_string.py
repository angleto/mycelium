"""Every string of every MCP answer is spent from the read budget, in the
wire's unit, and every long text a task carries can be read on (task
0fa73a5c, correction of 631f46d4 found by its first non-author check).

The check measured, through the gateway at 51fff008: ``task_handoff_get``
answering 521,005 bytes and ``task_escalations`` 129,514, because the budget
saw only the texts a serializer had wrapped, found by a list of field names;
120,000 bytes of U+0001 sent whole at 720,018 bytes on the wire, because the
budget counted UTF-8 and the wire carries JSON; and a new hand-written tool
answering 220,062 bytes with every budget test passing.

What is pinned here: a window fits its budget as the wire counts it; the
render cuts any string that does not fit, wrapped or not, says so, and logs
the cut when nothing reads the rest; a hand-written tool is held to the
budget without declaring anything; a handoff's, an escalation's and a
decision's texts are each read on from a cursor, exactly, and a cursor read
after the text changed is stale; and a walk of every read tool over a
workspace of long texts. Each of those says what it observed on 51fff008:
the module was run with ``core/src`` and ``mcp/src`` as they are there and
the tests and conftest of this revision, and every test of it failed.

Its review found the lists: a budget on strings leaves a list of many
title-sized rows as long as its rows. So the digest, a transcript and a
task's comments page by the bytes of their rows over MCP, every row read
exactly once, and a walk over a workspace of many rows lists the read tools
still past the budget. Those tests say what they observed on the revision
before them (d7a7bb0a, or 08cddf4f for the comments), run the same way.
"""

from __future__ import annotations

import json
import logging
import math
import uuid
from typing import Any

import pytest
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _read_on,
    _window_days,
)

from mycelium_core import text_window
from mycelium_core.db import tenant_session
from mycelium_core.operations.paging import decode_cursor
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.read_budget import Long, TextKind

BUDGET = read_budget.READ_BUDGET_BYTES
#: What an answer carries besides its texts, as in ``test_read_budget.py``.
_ENVELOPE = 4_000
_MUSHROOM = "\U0001f344"


def _wire_size(payload: Any) -> int:
    """The bytes the gateway puts on the wire for ``payload``."""
    return len(_wire(payload).text.encode())


def _json(text: str) -> int:
    """A text's bytes on the wire, measured here rather than by the module
    under test: JSON as the gateway writes it, without the quotes."""
    return len(json.dumps(text, ensure_ascii=False).encode()) - 2


async def _task_uuid(short: str) -> uuid.UUID:
    """The whole id of a task the gateway named by its short id."""
    from sqlalchemy import String, cast, select

    from mycelium_core.models.task import Task
    from mycelium_mcp.server import _PRINCIPAL

    user, org, _token = _PRINCIPAL.get()
    async with tenant_session(str(org), str(user)) as s:
        found = await s.execute(select(Task.id).where(cast(Task.id, String).startswith(short)))
        return found.scalar_one()


def _ansi_log(n_bytes: int) -> str:
    """A coloured build log: the escape character is six bytes in JSON."""
    line = "\x1b[32mPASS\x1b[0m core/tests/test_x.py::test_y \x1b[2m0.01s\x1b[0m\n"
    return line * (n_bytes // len(line.encode()))


# --------------------------------------------------------------------------
# The window, in the wire's unit
# --------------------------------------------------------------------------


@pytest.mark.parametrize(
    "text",
    [
        "\x01" * 30_000,
        _ansi_log(60_000),
        '"\\\n' * 20_000,
        "riga \U0001f344 però\n" * 5_000,
    ],
    ids=["control characters", "ansi log", "quotes and newlines", "four-byte markdown"],
)
def test_a_window_fits_its_budget_as_the_wire_counts_it(text: str) -> None:
    """Every window's JSON fits the budget, and the windows join exactly.

    On 51fff008 all four failed, the windows measured on the wire against
    24,000: 144,000 bytes of U+0001, 32,838 of the log, 48,000 of quotes and
    newlines, and 25,500 of four-byte markdown, whose newlines are two."""
    pieces, start = [], 0
    while True:
        w = text_window.window(text, start=start, budget=BUDGET)
        assert 0 < _json(w.text) <= BUDGET, _json(w.text)
        pieces.append(w.text)
        if w.next_start is None:
            break
        start = w.next_start
    assert "".join(pieces) == text


def test_an_escaped_text_is_never_sent_whole_past_the_budget() -> None:
    """The check found a cut compared, in UTF-8, with a whole measured in
    JSON: a 30 kB coloured log went whole. Here both are the wire's.

    On 51fff008 the log rendered whole, 41,038 bytes on the wire, with no
    ``log_truncated``."""
    log = _ansi_log(30_000)
    out = read_budget.render({"log": Long(log, kind=TextKind.task, ref="a")})
    assert out["log_truncated"] is True
    assert _wire_size(out) <= BUDGET + 200, _wire_size(out)


# --------------------------------------------------------------------------
# The render sees every string
# --------------------------------------------------------------------------


@pytest.mark.uncursored_cut
def test_a_plain_text_is_cut_declared_and_logged(
    uncursored_cuts: list[tuple[str | None, str]], caplog: pytest.LogCaptureFixture
) -> None:
    """A string no serializer wrapped is still held to the budget, under
    whatever key, and said cut; with no cursor the cut is logged with where
    the text stood. A title-sized string beside it is never cut.

    On 51fff008 the 60,000-byte ``notes`` came back whole, with no
    ``notes_truncated``, and nothing was logged."""
    caplog.set_level(logging.WARNING, logger="mycelium.mcp.read_budget")
    answer = {
        "rows": [{"title": _MUSHROOM * 300, "notes": "x" * 60_000}],
        "id": str(uuid.uuid4()),
    }
    out = read_budget.render(answer)
    row = out["rows"][0]
    assert row["title"] == _MUSHROOM * 300
    assert row["notes_truncated"] is True
    assert row["notes_bytes"] == 60_000
    assert "notes_cursor" not in row
    assert _wire_size(out) <= BUDGET + 2_000, _wire_size(out)
    assert any("rows/*/notes" in r.getMessage() for r in caplog.records)
    assert uncursored_cuts == [(None, "rows/*/notes")]


def test_a_composed_part_past_the_size_it_declares_is_logged(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A part composed within a budget of its own is never cut by the
    render, so one longer on the wire than the size its composer declares
    is logged, naming the tool and both sizes (the root conftest fails the
    test in which that happens). One within it, or declaring nothing, is
    not. The logger is replaced here so that this test's own warning is
    not taken for a defect by that gate.

    On 3af9f8be nothing was logged (the declared size was taken for one
    more key of the part's dict): the third check measured a take whose
    context text was 22,862 bytes within its budget beside 15,641 of a list
    outside it, and nothing measured the part as a whole."""
    logged: list[dict[str, Any]] = []

    class _Log:
        def warning(self, *_args: Any, extra: dict[str, Any]) -> None:
            logged.append(extra)

    monkeypatch.setattr(read_budget, "_log", _Log())
    over = read_budget.Composed({"text": "x" * 2_000}, declared_bytes=1_000)
    within = read_budget.Composed({"text": "y" * 500}, declared_bytes=1_000)
    undeclared = read_budget.Composed({"text": "z" * 2_000})
    read_budget.render({"a": over, "b": [within, undeclared]}, tool="take")
    assert logged == [
        {"read_budget_tool": "take", "read_budget_composed_over": (_wire_size(over), 1_000)}
    ]


def test_a_text_with_a_cursor_yields_to_one_without() -> None:
    """The texts nothing else reads on are spent first: a description with
    its cursor gives way to the plain text beside it, which would otherwise
    be lost for this read.

    On 51fff008 the answer was 56,163 bytes on the wire: the plain text went
    whole beside a full window of the description."""
    answer = {
        "description": Long("d\n" * 60_000, kind=TextKind.task, ref="t"),
        "summary": "s" * 20_000,
    }
    out = read_budget.render(answer)
    assert out["summary"] == "s" * 20_000
    assert out["description_truncated"] is True
    assert _wire_size(out) <= BUDGET + 1_000, _wire_size(out)


@pytest.mark.uncursored_cut
async def test_a_hand_written_tool_is_held_to_the_budget_whatever_it_returns(
    uncursored_cuts: list[tuple[str | None, str]],
) -> None:
    """The check added a hand-written tool returning a task description
    whole and saw 220,062 bytes with every budget test green. A tool now
    declares nothing to be bounded, and the cut it forgot to address is
    reported by name, which is what fails the test that sends it a long text.

    On 51fff008 this probe answered 292,030 bytes on the wire."""
    from mycelium_mcp.server import mcp

    @mcp.tool(name="zz_whole_description")
    async def zz_whole_description() -> dict[str, Any]:
        return {"task": {"id": "t", "brief": "\u00e8\n" * 73_000}}

    try:
        tool = mcp._tool_manager.get_tool("zz_whole_description")
        assert tool is not None
        got = await tool.fn()
    finally:
        mcp.remove_tool("zz_whole_description")
    assert _wire_size(got) <= BUDGET + 200, _wire_size(got)
    assert got["task"]["brief_truncated"] is True
    assert uncursored_cuts == [("zz_whole_description", "task/brief")]


# --------------------------------------------------------------------------
# A handoff, an escalation and a decision read on
# --------------------------------------------------------------------------


def _handoff_args(task_id: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "done": [{"what": f"{i} " + _MUSHROOM * 3_998} for i in range(10)],
        "remaining": 'resta "tutto"\n' * 1_400 + "fine",
        "decided": _MUSHROOM * 20_000,
        "doubts": "\x01" * 20_000,
        "outside": [
            {"what": f"job {i} " + _MUSHROOM * 900, "state": _MUSHROOM * 2_000, "command": "x"}
            for i in range(5)
        ],
        "memory_ids": [],
    }


async def _read_every_cut(row: dict[str, Any]) -> dict[str, str]:
    """Each text of ``row`` that came with a cursor, read whole from it,
    every read held to the budget."""
    return {
        key: await _read_on(value, row[f"{key}_cursor"])
        for key, value in row.items()
        if isinstance(value, str) and f"{key}_cursor" in row
    }


async def test_a_handoff_is_held_to_the_budget_and_every_field_reads_on() -> None:
    """Written and read back, the handoff's answers fit the budget, and every
    field cut reads on, through read_text, to the text a whole handoff has.

    On 51fff008 task_handoff_write echoed 500,797 bytes on the wire, and no
    field carried a cursor."""
    async with _agent():
        task = await _call("create_task", title="handoff", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        written = await _call("task_handoff_write", **_handoff_args(task["id"]))
        read = (await _call("task_handoff_get", task_id=task["id"]))["handoff"]
        assert _wire_size(written) <= BUDGET + _ENVELOPE, _wire_size(written)
        assert _wire_size(read) <= BUDGET + _ENVELOPE, _wire_size(read)
        whole = await _whole_handoff(task["id"], read["part_id"])
        got = await _read_every_cut(read)
        assert got, "something was cut"
        for key, text in got.items():
            assert text == whole[key], key
        outside = read["outside"]
        assert any("what_cursor" in o or "state_cursor" in o for o in outside)
        for i, item in enumerate(outside):
            for field in ("what", "state"):
                if f"{field}_cursor" in item:
                    text = await _read_on(item[field], item[f"{field}_cursor"])
                    assert text == whole["outside"][i][field]


async def _whole_handoff(task_id: str, part_id: str) -> dict[str, Any]:
    """The handoff as it is stored, read past the MCP surface."""
    from mycelium_core.services import work_handoff as handoff_svc
    from mycelium_mcp.server import _PRINCIPAL

    user, org, _token = _PRINCIPAL.get()
    async with tenant_session(str(org), str(user)) as s:
        sections, _version = await handoff_svc.of_part(
            s, org_id=org, task_id=await _task_uuid(task_id), part_id=uuid.UUID(part_id)
        )
    return handoff_svc.texts(sections)


async def test_a_handoff_cursor_read_after_its_part_changed_is_stale() -> None:
    """A handoff is a part of the work note, and a part can be edited.

    On 51fff008 the handoff had no cursor: ``KeyError: 'remaining_cursor'``."""
    async with _agent():
        task = await _call("create_task", title="handoff", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_handoff_args(task["id"]))
        read = (await _call("task_handoff_get", task_id=task["id"]))["handoff"]
        part = await _call("get_note_part", part_id=read["part_id"])
        edited = await _call(
            "replace_in_note_part",
            part_id=read["part_id"],
            find="resta",
            replace="manca",
            expected_version=part["version"],
            count=1,
        )
        stale = await execute_tool(name="read_text", arguments={"cursor": read["remaining_cursor"]})
    assert stale["error"]["code"] == "concurrency.stale_version", stale
    assert stale["error"]["params"]["current_version"] == edited["version"]


async def test_another_workspace_handoff_escalation_or_decision_reads_as_absent() -> None:
    """A cursor names a text; the read is the caller's own.

    On 51fff008 there was no cursor to try: ``KeyError: 'decided_cursor'``."""
    async with _agent():
        task = await _call("create_task", title="handoff", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_handoff_args(task["id"]))
        theirs = (await _call("task_handoff_get", task_id=task["id"]))["handoff"]
        escalated = await _call(
            "escalate_task", task_id=task["id"], reason="spec", request=_request()
        )
    async with _agent():
        for cursor in (theirs["decided_cursor"], escalated["question"]["context_cursor"]):
            got = await execute_tool(name="read_text", arguments={"cursor": cursor})
            assert got["error"]["code"].endswith("not_found"), got


def _request() -> dict[str, Any]:
    return {
        "context": "contesto: " + _MUSHROOM * 7_990,
        "question": _MUSHROOM * 8_000,
        "options": [{"label": f"option {i}", "consequence": _MUSHROOM * 1_000} for i in range(8)],
        "recommended": "option 1",
        "recommendation": 'perché "così"\n' * 560 + "fine",
    }


async def test_an_escalation_is_held_to_the_budget_and_its_question_reads_on() -> None:
    """The question an agent puts to a person, echoed by escalate_task and
    listed by task_escalations: within the budget, every text read on whole.

    On 51fff008 escalate_task echoed 107,918 bytes on the wire, with no
    cursor on any text."""
    request = _request()
    async with _agent():
        task = await _call("create_task", title="escalation", description="breve")
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        echoed = await _call("escalate_task", task_id=task["id"], reason="spec", request=request)
        listed = await _call("task_escalations", task_id=task["id"])
        assert _wire_size(echoed) <= BUDGET + _ENVELOPE, _wire_size(echoed)
        assert _wire_size(listed) <= BUDGET + _ENVELOPE, _wire_size(listed)
        (row,) = listed["escalations"]
        question = row["question"]
        for field in ("context", "question", "recommendation"):
            assert (
                await _read_on(question[field], question.get(f"{field}_cursor")) == request[field]
            ), field
        consequences = [
            await _read_on(o["consequence"], o.get("consequence_cursor"))
            for o in question["options"]
        ]
        assert consequences == [o["consequence"] for o in request["options"]]
        assert any("consequence_cursor" in o for o in question["options"])


async def test_a_decision_reason_is_held_to_the_budget_and_reads_on() -> None:
    """A person's reason for not doing tasks is capped at 8,000 characters
    each, and task_decisions lists every decision about the task.

    On 51fff008 three decisions of four-byte reasons answered 96,657 bytes
    on the wire, with no cursor."""
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc
    from mycelium_mcp.server import _PRINCIPAL

    reasons = [f"{i} " + _MUSHROOM * 7_990 for i in range(3)]
    async with _agent():
        task = await _call("create_task", title="decided", description="breve")
        user, org, _token = _PRINCIPAL.get()
        task_id = await _task_uuid(task["id"])
        for reason in reasons:
            async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
                await decisions_svc.decide(
                    s,
                    org_id=org,
                    actor_id=user,
                    kind=DecisionKind.wontfix,
                    task_ids=[task_id],
                    reason=reason,
                )
        got = await _call("task_decisions", task_id=task["id"])
        assert _wire_size(got) <= BUDGET + _ENVELOPE, _wire_size(got)
        read = [await _read_on(d["reason"], d.get("reason_cursor")) for d in got["decisions"]]
    assert sorted(read) == sorted(reasons)


# --------------------------------------------------------------------------
# Every read tool, over a workspace of long texts
# --------------------------------------------------------------------------

#: The texts that are cut with no cursor yet, each a column outside the
#: task's texts with no cap at write, which ADR-0064's amendment lists as
#: its limit: cut, declared and logged rather than sent whole. A cut of any
#: other text with no cursor fails the walk, and so does an entry here the
#: walk no longer sees, so the list can only shrink to what is true.
_NO_CURSOR_YET: dict[tuple[str, str], str] = {
    ("list_projects", "*/description"): "a project's description",
    ("list_clients", "*/description"): "a client's description",
}

#: The tools that read the texts this task gives a cursor to: the walk must
#: reach each, or it is not measuring what it is for.
_MUST_WALK = {
    "get_task",
    "list_comments",
    "get_comment",
    "list_annotations",
    "list_checklist",
    "get_time_entry",
    "get_note",
    "get_note_part",
    "task_handoff_get",
    "task_escalations",
    "task_decisions",
    "work_digest",
}


def _read_tools() -> list[str]:
    """Every registered tool that only reads: its scope is a read scope, or
    none at all (the bootstrap and the help)."""
    import mycelium_mcp.server  # noqa: F401  (binds every tool)
    from mycelium_mcp.server import mcp
    from mycelium_mcp.tool_scopes import required_scope

    out = []
    for tool in mcp._tool_manager.list_tools():
        scope = required_scope(tool.name)
        keys = {scope} if isinstance(scope, str) else scope
        if scope is None or (
            isinstance(keys, set | frozenset) and all(k.endswith(":read") for k in keys)
        ):
            out.append(tool.name)
    return sorted(out)


async def _tool(name: str, arguments: dict[str, Any]) -> Any:
    """A tool whose arguments include ``name``, which ``_call`` takes for its
    own."""
    out = await execute_tool(name=name, arguments=arguments)
    assert not (isinstance(out, dict) and "error" in out), out
    return out


async def _seed(org: uuid.UUID, user: uuid.UUID) -> dict[str, Any]:
    """A workspace where every free text a tool returns is long, in
    four-byte characters, quotes, newlines and control characters, and the
    arguments that reach each of them."""
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc

    long = ('riga "lunga" \U0001f344\x01\n' * 3_000) + "fine"
    task = await _call("create_task", title=_MUSHROOM * 300, description=long)
    other = await _call("create_task", title="escalated", description="breve")
    comment = await _call("add_comment", task_id=task["id"], body=long)
    await _call(
        "propose_suggestion",
        doc_kind="task_description",
        doc_id=task["id"],
        original_text=long,
        proposed_text=long + long,
    )
    await _call(
        "add_annotation",
        doc_kind="task_description",
        doc_id=task["id"],
        body=long,
        anchor_quote=long[:500],
    )
    await _call("add_checklist_item", task_id=task["id"], text=long)
    entry = await _call(
        "add_time_entry",
        task_id=task["id"],
        started_at="2026-12-21T08:00:00+00:00",
        duration_seconds=600,
        memo=long,
    )
    note = await _call("create_note", kind="text", title="lunga", text=long)
    parts = await _call("list_note_parts", note_id=note["id"])
    project = await _tool("create_project", {"name": "progetto"})
    await _tool("update_project", {"tag_id": project["id"], "description": long})
    client = await _tool("create_client", {"name": "cliente", "legal_name": "Cliente srl"})
    await _tool("update_client", {"tag_id": client["id"], "description": long})
    blob = await _call("memory_write", text=long, operation_id="walk-1")
    for t in (task, other):
        await _contract(t["id"])
        await _call("task_lease_acquire", task_id=t["id"], include_context=False)
    await _call("task_handoff_write", **_handoff_args(task["id"]))
    escalated = await _call("escalate_task", task_id=other["id"], reason="spec", request=_request())
    task_id = await _task_uuid(task["id"])
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await decisions_svc.decide(
            s,
            org_id=org,
            actor_id=user,
            kind=DecisionKind.wontfix,
            task_ids=[task_id],
            reason=_MUSHROOM * 8_000,
        )
    part_items = parts["items"] if isinstance(parts, dict) else parts
    return {
        "task_id": task["id"],
        "note_id": note["id"],
        "seed": note["id"],
        "source_note_id": note["id"],
        "part_id": part_items[0]["id"],
        "comment_id": comment["id"],
        "annotation_id": comment["id"],
        "entry_id": entry["id"],
        "tag_id": project["id"],
        "project_id": project["id"],
        "client_tag_id": client["id"],
        "blob_id": blob["id"],
        "decision_id": escalated["question"]["decision_id"],
        "doc_kind": "task_description",
        "doc_id": task["id"],
        "query": "lunga",
        "q": "lunga",
        "start_from": "2026-12-20T00:00:00+00:00",
        "start_to": "2027-01-10T00:00:00+00:00",
    }


@pytest.mark.uncursored_cut
async def test_every_read_tool_holds_a_workspace_of_long_texts_to_the_budget(
    uncursored_cuts: list[tuple[str | None, str]],
) -> None:
    """Each tool that only reads, called on a workspace where every text is
    long, with the arguments the workspace gives it: every answer is held to
    the budget, and no text is cut without a cursor beyond the ones the ADR
    lists as its limit.

    On 51fff008 it reached every tool it must and failed on size:
    list_annotations answered 360,888 bytes on the wire (the quote, the
    original and the proposal of a suggestion), list_checklist 81,205,
    get_time_entry 36,157 and get_comment 34,783 (the control characters a
    window counted as one byte), among others."""
    from mycelium_mcp.server import _PRINCIPAL, mcp

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        seed = await _seed(org, user)
        uncursored_cuts.clear()
        walked, oversize, skipped = set(), {}, {}
        for name in _read_tools():
            tool = mcp._tool_manager.get_tool(name)
            assert tool is not None
            required = set(tool.parameters.get("required", [])) - {"token", "org_id"}
            if not required <= set(seed):
                skipped[name] = sorted(required - set(seed))
                continue
            args = {k: seed[k] for k in required}
            got = await execute_tool(name=name, arguments=args)
            if isinstance(got, dict) and "error" in got:
                skipped[name] = got["error"]
                continue
            walked.add(name)
            if _wire_size(got) > BUDGET + 2 * _ENVELOPE:
                oversize[name] = _wire_size(got)
    print(f"walked {len(walked)} read tools; not reached: {sorted(skipped)}")
    assert _MUST_WALK <= walked, (sorted(_MUST_WALK - walked), skipped)
    assert not oversize, sorted(oversize.items())
    seen = {(tool or "", where) for tool, where in uncursored_cuts}
    assert seen <= set(_NO_CURSOR_YET), sorted(seen - set(_NO_CURSOR_YET))
    assert set(_NO_CURSOR_YET) <= seen, sorted(set(_NO_CURSOR_YET) - seen)


# --------------------------------------------------------------------------
# A list pages by the bytes of its rows
# --------------------------------------------------------------------------


def _long_title(i: int) -> str:
    """A title as long as the column holds, in four-byte characters: about
    1,165 bytes on the wire, under what the render ever cuts."""
    return f"{i} " + _MUSHROOM * 290


async def _many_tasks(n: int) -> dict[str, str]:
    """``n`` tasks with long titles, made in one transaction: through the
    gateway, one call each, 250 took two minutes. By whole id."""
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_mcp.server import _PRINCIPAL

    user, org, _token = _PRINCIPAL.get()
    made = {}
    async with tenant_session(str(org), str(user)) as s:
        for i in range(n):
            task = await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title=_long_title(i), description="x"
            )
            made[str(task.id)] = _long_title(i)
    return made


async def test_work_digest_pages_many_long_rows_by_their_bytes() -> None:
    """250 tasks with long titles: every page within the budget, and every
    task read exactly once across the pages, title whole.

    On d7a7bb0a (its ``core/src`` and ``mcp/src``, these tests) the first
    page was all 250 rows, 395,532 bytes on the wire, since a title under
    ``_SHORT_BYTES`` is never cut and the digest was not paged at all."""
    async with _agent():
        made = {k[:8]: v for k, v in (await _many_tasks(250)).items()}
        seen: list[str] = []
        cursor = None
        pages = 0
        while True:
            args = _window_days() | ({"cursor": cursor} if cursor else {})
            got = await _call("work_digest", **args)
            pages += 1
            assert _wire_size(got) <= BUDGET + _ENVELOPE, (pages, _wire_size(got))
            for row in got["tasks"]:
                assert row["title"] == made[row["task_id"]]
                seen.append(row["task_id"])
            cursor = got.get("next_cursor")
            assert bool(cursor) == bool(got.get("truncated"))
            if cursor is None:
                break
        assert sorted(seen) == sorted(made), "every task once, none lost"
        assert len(seen) == len(set(seen))
        assert pages > 1


async def test_work_digest_goes_on_over_pages_inside_a_task_of_many_events() -> None:
    """One task with 250 comments in the window: a row past any page that
    no text cut shortens, being its events' ids and times. Its events go on
    over pages, each exactly once and in time order (comments made in one
    transaction share a time, so their order among themselves is the
    digest's, not the making's), the description on the first page only.

    On d7a7bb0a (its ``core/src`` and ``mcp/src``, these tests) the one
    page carried the task with all 250 events, 79,972 bytes on the wire."""
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_mcp.server import _PRINCIPAL

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        (task_id,) = await _many_tasks(1)
        async with tenant_session(str(org), str(user)) as s:
            bodies = [
                (
                    await tasks_svc.add_comment(
                        s,
                        org_id=org,
                        actor_id=user,
                        task_id=uuid.UUID(task_id),
                        body=_long_title(i),
                    )
                ).body
                for i in range(250)
            ]
        events: list[dict[str, Any]] = []
        descriptions = 0
        cursor = None
        while True:
            got = await _call(
                "work_digest", **_window_days(), **({"cursor": cursor} if cursor else {})
            )
            assert _wire_size(got) <= BUDGET + _ENVELOPE, _wire_size(got)
            (row,) = got["tasks"]
            assert row.get("events_from", 0) == len(events)
            assert row["events_total"] == 251, "created, and 250 comments"
            descriptions += "description" in row
            events += row["events"]
            cursor = got.get("next_cursor")
            if cursor is None:
                break
        assert descriptions == 1
        comments = [e for e in events if e["kind"] == "comment"]
        assert len({e["comment_id"] for e in comments}) == len(comments) == 250
        assert sorted(e["text"] for e in comments) == sorted(bodies)
        assert [e["at"] for e in events] == sorted(e["at"] for e in events)


async def test_list_turns_pages_a_transcript_by_the_bytes_of_its_turns() -> None:
    """A conversation of 250 turns as long as a title, listed without a
    limit: every page within the budget, every turn read exactly once and
    in order.

    On d7a7bb0a (its ``core/src`` and ``mcp/src``, these tests) the one
    page carried all 250 turns, their contents cut to share one budget and
    the answer 68,830 bytes on the wire."""
    from mycelium_core.models.note import NoteKind, NoteTurn, TurnRole
    from mycelium_core.services import notes as notes_svc
    from mycelium_mcp.server import _PRINCIPAL

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        async with tenant_session(str(org), str(user)) as s:
            note = await notes_svc.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.conversation, title="lunga"
            )
            for i in range(250):
                s.add(
                    NoteTurn(
                        org_id=org,
                        note_id=note.id,
                        role=TurnRole.user,
                        content=_long_title(i),
                        ord=i,
                    )
                )
        read: list[str] = []
        cursor = None
        pages = 0
        while True:
            got = await _call(
                "list_turns", note_id=str(note.id), **({"cursor": cursor} if cursor else {})
            )
            pages += 1
            assert _wire_size(got) <= BUDGET + _ENVELOPE, _wire_size(got)
            read += [t["content"] for t in got["items"]]
            cursor = got.get("next_cursor")
            if cursor is None:
                break
        assert read == [_long_title(i) for i in range(250)]
        assert pages > 1


async def test_list_comments_pages_a_long_diary_by_the_bytes_of_its_comments() -> None:
    """A task with 250 comments as long as a title, listed with no limit:
    every page within the budget, every comment read exactly once.
    ``list_annotations`` on the same task pages the same way.

    On 08cddf4f (its ``core/src`` and ``mcp/src``, these tests)
    ``list_comments`` answered all 250 as one bare list, with no cursor to
    follow and the later bodies cut empty to share one budget; the walk
    below measured that list at 169,501 bytes."""
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_mcp.server import _PRINCIPAL

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        (task_id,) = await _many_tasks(1)
        async with tenant_session(str(org), str(user)) as s:
            for i in range(250):
                await tasks_svc.add_comment(
                    s, org_id=org, actor_id=user, task_id=uuid.UUID(task_id), body=_long_title(i)
                )
        for tool, args in (
            ("list_comments", {"task_id": task_id}),
            ("list_annotations", {"doc_kind": "task_description", "doc_id": task_id}),
        ):
            read: list[str] = []
            cursor = None
            pages = 0
            while True:
                got = await _call(tool, **args, **({"cursor": cursor} if cursor else {}))
                pages += 1
                assert isinstance(got, dict), (tool, type(got))
                assert _wire_size(got) <= BUDGET + _ENVELOPE, (tool, _wire_size(got))
                read += [r["body"] for r in got["items"]]
                cursor = got.get("next_cursor")
                if cursor is None:
                    break
            assert sorted(read) == sorted(_long_title(i) for i in range(250)), tool
            assert len(read) == 250 and pages > 1, (tool, len(read), pages)


async def test_a_digest_walk_reads_every_event_once_as_of_its_first_page() -> None:
    """30 tasks, each with a comment, walked over pages while the hub is
    written: a comment on a task not yet read, one on a task read, and a new
    task. Every event recorded when the walk began is read exactly once,
    none recorded after it is read, and every page says the same ``as_of``.

    On 8bd5dbf4 (its ``core/src`` and ``mcp/src``, these tests) the walk read
    58 of the 60 events in 10 pages: the task commented on after the first
    page moved before the cursor, its creation and its earlier comment on
    no page, and the answer had no ``as_of``."""
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_mcp.server import _PRINCIPAL

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        before: set[tuple[str, str]] = set()
        async with tenant_session(str(org), str(user)) as s:
            for i in range(30):
                task = await tasks_svc.create_task(
                    s,
                    org_id=org,
                    actor_id=user,
                    title=f"t{i}",
                    description=f"{i} " + _MUSHROOM * 1_500,
                )
                c = await tasks_svc.add_comment(
                    s, org_id=org, actor_id=user, task_id=task.id, body=f"c{i}"
                )
                # An answer names a row by the first 8 digits of its id.
                before |= {(str(task.id)[:8], "task_created"), (str(task.id)[:8], str(c.id)[:8])}
        window = _window_days()
        page = await _call("work_digest", **window)
        pages = [page]
        read_ids = {row["task_id"] for row in page["tasks"]}
        unread = [t for t, _ in sorted(before) if t not in read_ids][-1]
        read = next(iter(read_ids))
        during = {
            (await _call("add_comment", task_id=unread, body="dopo"))["id"],
            (await _call("add_comment", task_id=read, body="dopo"))["id"],
        }
        new = await _call("create_task", title="nuovo", description="nuovo")
        while page.get("next_cursor"):
            page = await _call("work_digest", cursor=page["next_cursor"], **window)
            pages.append(page)
    events = [
        (row["task_id"][:8], e["comment_id"][:8] if e["kind"] == "comment" else e["kind"])
        for p in pages
        for row in p["tasks"]
        for e in row["events"]
        if e["kind"] in ("comment", "task_created")
    ]
    counts = {e: events.count(e) for e in before}
    missed = sorted(e for e, n in counts.items() if n == 0)
    twice = sorted(e for e, n in counts.items() if n > 1)
    late = [e for e in events if e[1] in {d[:8] for d in during} or e[0] == new["id"][:8]]
    assert not missed and not twice and not late, (
        f"{len(pages)} pages, {len(set(events) & before)} of {len(before)} events read, "
        f"{len(missed)} missed, {len(twice)} twice, {len(late)} recorded after the walk began"
    )
    assert len(pages) > 1
    assert len({p["as_of"] for p in pages}) == 1


async def test_a_comment_walk_reads_each_comment_once_while_the_diary_changes() -> None:
    """``list_comments`` and ``list_annotations`` walk a task's 120 comments
    by creation time and id, keys no write changes: a comment added, one
    not yet read deleted and one not yet read made ten times longer between
    two pages, every comment there when the walk began and still there is
    read exactly once.

    On 8bd5dbf4 (its ``core/src`` and ``mcp/src``, these tests) it passed as
    well: these keysets did not move, and the check that sent the task back
    measured ``work_digest``'s only. It is here so that they do not start
    to."""
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_mcp.server import _PRINCIPAL

    for tool in ("list_comments", "list_annotations"):
        async with _agent():
            user, org, _token = _PRINCIPAL.get()
            (task_id,) = await _many_tasks(1)
            async with tenant_session(str(org), str(user)) as s:
                made = [
                    await tasks_svc.add_comment(
                        s,
                        org_id=org,
                        actor_id=user,
                        task_id=uuid.UUID(task_id),
                        body=_long_title(i),
                    )
                    for i in range(120)
                ]
            args = (
                {"task_id": task_id}
                if tool == "list_comments"
                else {"doc_kind": "task_description", "doc_id": task_id}
            )
            page = await _call(tool, **args)
            read = [r["id"][:8] for r in page["items"]]
            pages = 1
            later = [c for c in made if str(c.id)[:8] not in read]
            gone, longer = later[-1], later[-2]
            await _call("delete_comment", comment_id=str(gone.id), expected_version=gone.version)
            await _call(
                "update_comment",
                comment_id=str(longer.id),
                body=_long_title(0) * 10,
                expected_version=longer.version,
            )
            await _call("add_comment", task_id=task_id, body="dopo")
            while page.get("next_cursor"):
                page = await _call(tool, cursor=page["next_cursor"], **args)
                read += [r["id"][:8] for r in page["items"]]
                pages += 1
            expected = {str(c.id)[:8] for c in made} - {str(gone.id)[:8]}
            assert pages > 1, tool
            assert len(read) == len(set(read)), (tool, len(read) - len(set(read)))
            assert expected <= set(read), (tool, len(expected - set(read)))
            assert str(gone.id)[:8] not in read, tool


async def _to(task_id: str, state: uuid.UUID, **more: Any) -> None:
    """The task moved to ``state`` by whoever ``more`` names."""
    got = await _call("get_task", task_id=task_id)
    await _call(
        "set_task_state",
        task_id=task_id,
        expected_version=got["version"],
        state_id=str(state),
        **more,
    )


async def test_a_checkers_take_cuts_its_context_and_every_text_reads_on() -> None:
    """A checker takes a task whose last round was sent back with a long
    comment and a long note in the report, and whose round under check has a
    long handoff. The whole answer stays within the budget, and every text
    the context cut reads on from its cursor to exactly the text it quotes.

    On 8bd5dbf4 (its ``core/src`` and ``mcp/src``, these tests) the take
    answered 594,370 bytes on the wire: the send-back and the checker's
    handoff were given whole past the context's budget, and render does not
    cut a composed part."""
    from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

    from mycelium_mcp.server import _PRINCIPAL

    reason = "perché " + _MUSHROOM * 30_000
    note = "visto: " + "\x01" * 3_900
    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        project, states = await _project(org, user, station=True)
        task = await _call(
            "create_task", title="checked", description="breve", tag_ids=[str(project)]
        )
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _to(task["id"], states["working"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_handoff_args(task["id"]))
        await _to(task["id"], states["checking"])
        first = (await _call("worker_open", label="first checker"))["worker_id"]
        await _call(
            "task_lease_acquire", task_id=task["id"], worker_id=first, include_context=False
        )
        await _call("add_comment", task_id=task["id"], body=reason, worker_id=first)
        await _to(
            task["id"],
            states["working"],
            worker_id=first,
            report={
                "cause": "implementation",
                "assertions": [{"number": 1, "outcome": "fail", "note": note}],
            },
        )
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_handoff_args(task["id"]))
        await _to(task["id"], states["checking"])
        handoff = await _call("task_handoff_get", task_id=task["id"])
        fields = await _read_every_cut(handoff["handoff"])
        checker = (await _call("worker_open", label="checker"))["worker_id"]
        taken = await execute_tool(
            name="task_lease_acquire", arguments={"task_id": task["id"], "worker_id": checker}
        )
        assert "error" not in taken, taken
        assert _wire_size(taken) <= BUDGET + read_budget.ANSWER_ENVELOPE_BYTES, _wire_size(taken)
        context = taken["context"]
        assert context["tokens"] <= context["budget_tokens"]
        expected = {"comment": reason, "vrf": note} | {f"hoff:{k}": v for k, v in fields.items()}
        cursors = [o["cursor"] for o in context["omitted"] if o.get("cursor")]
        read = set()
        for cursor in cursors:
            kind, ref, start, _digest = decode_cursor(cursor)
            key = kind if kind != "hoff" else f"hoff:{ref.rsplit('/', 1)[1]}"
            whole = expected[key]
            rest = await _read_on("", cursor)
            assert whole[:start] + rest == whole, key
            if start:
                assert whole[:start].splitlines()[-1] in context["text"], key
            read.add(key)
    assert "comment" in read and "vrf" in read, read
    assert any(k.startswith("hoff:") for k in read), read


#: The read tools that a workspace of many rows makes answer past the read
#: budget and its envelope, because they page their rows by a count (or not
#: at all): outside the scope of the task that pages ``work_digest``,
#: ``list_turns``, ``list_comments`` and ``list_annotations`` by bytes, listed
#: in ADR-0064's limits, each with the size the walk below measured.
_UNBOUNDED_YET = {
    "graph",  # 312,912 bytes: the dependency graph of 250 tasks, no paging
    "list_tasks",  # 84,630: 50 rows at its default limit
    "list_notes",  # 75,778: 50 rows at its default limit
}


async def _many_rows(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID, n: int) -> None:
    """``n`` notes with long titles, and ``n`` comments of a title's size on
    ``task_id``, made in one transaction."""
    from mycelium_core.models.note import NoteKind
    from mycelium_core.services import notes as notes_svc
    from mycelium_core.services import tasks as tasks_svc

    async with tenant_session(str(org), str(user)) as s:
        for i in range(n):
            await notes_svc.create_note(
                s, org_id=org, actor_id=user, kind=NoteKind.text, title=_long_title(i), text="x"
            )
            await tasks_svc.add_comment(
                s, org_id=org, actor_id=user, task_id=task_id, body=_long_title(i)
            )


@pytest.mark.over_budget
async def test_every_read_tool_holds_a_workspace_of_many_rows_to_the_budget(
    over_budget_answers: list[tuple[str | None, int]],
) -> None:
    """Each tool that only reads, called on a workspace of 250 tasks, 250
    notes and 250 comments on one task, each as long as a title is: the
    render measures every whole answer, and the tools it finds past the
    budget and its envelope are the ones declared, no more and no fewer.

    On d7a7bb0a nothing measured a whole answer, so nothing was found; the
    digest alone answered 395,532 bytes (the test above)."""
    from mycelium_mcp.server import _PRINCIPAL, mcp

    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        made = await _many_tasks(250)
        first = next(iter(made))
        await _many_rows(org, user, uuid.UUID(first), 250)
        seed: dict[str, Any] = {"task_id": first[:8], "q": "1", **_window_days()}
        over_budget_answers.clear()
        walked = set()
        for name in _read_tools():
            tool = mcp._tool_manager.get_tool(name)
            assert tool is not None
            required = set(tool.parameters.get("required", [])) - {"token", "org_id"}
            if not required <= set(seed):
                continue
            got = await execute_tool(name=name, arguments={k: seed[k] for k in required})
            if not (isinstance(got, dict) and "error" in got):
                walked.add(name)
    over: dict[str, int] = {}
    for tool, size in over_budget_answers:
        over[tool or ""] = max(size, over.get(tool or "", 0))
    print(f"walked {len(walked)} read tools; past the budget: {sorted(over.items())}")
    assert {"work_digest", "list_tasks", "list_notes", "list_comments"} <= walked
    assert set(over) <= _UNBOUNDED_YET, sorted(over.items())
    assert _UNBOUNDED_YET <= set(over), sorted(_UNBOUNDED_YET - set(over))


async def _sent_back_with(
    comments: list[str], *, description: str = "d", attacks: list[dict[str, Any]] | None = None
) -> tuple[str, Any]:
    """A task sent back with ``comments`` as its checker's reasons (and
    ``attacks`` in its report), taken by a session that did not write the
    round: the task's id and the take."""
    from test_verify_0fa73a5c_r3 import _short_handoff  # type: ignore[import-not-found]
    from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

    from mycelium_mcp.server import _PRINCIPAL

    user, org, _token = _PRINCIPAL.get()
    project, states = await _project(org, user, station=True)
    task = await _call(
        "create_task", title="checked", description=description, tag_ids=[str(project)]
    )
    await _contract(task["id"])
    await _call("task_lease_acquire", task_id=task["id"], include_context=False)
    await _to(task["id"], states["working"])
    await _call("task_lease_acquire", task_id=task["id"], include_context=False)
    await _call("task_handoff_write", **_short_handoff(task["id"]))
    await _to(task["id"], states["checking"])
    first = (await _call("worker_open", label="first checker"))["worker_id"]
    await _call("task_lease_acquire", task_id=task["id"], worker_id=first, include_context=False)
    for body in comments:
        await _call("add_comment", task_id=task["id"], body=body, worker_id=first)
    await _to(
        task["id"],
        states["working"],
        worker_id=first,
        report={
            "cause": "implementation",
            "assertions": [{"number": 1, "outcome": "fail"}],
            "attacks": attacks or [],
        },
    )
    other = (await _call("worker_open", label="other"))["worker_id"]
    taken = await execute_tool(
        name="task_lease_acquire", arguments={"task_id": task["id"], "worker_id": other}
    )
    return task["id"], taken


async def test_a_send_back_of_more_comments_than_the_list_holds_stands_for_the_rest() -> None:
    """250 reasons of 310 bytes: too many for the list of what the context
    left out to name each one with its cursor. The take stays within the
    budget and its envelope, the context within the size it declares, every
    cursor is written once in the whole answer, and every comment is still
    reachable: whole in the text, read on from its own cursor, or listed by
    the one list_comments call that stands for the rest, from the first the
    list did not name.

    On 3af9f8be (its ``core/src`` and ``mcp/src``, these tests) the take
    left the send-back out whole, the reason the task came back included:
    the room kept for one cursor line a comment was more than the budget,
    and the context was 368 of 8,000 tokens with no comment given or
    addressed."""
    import re

    comments = [f"reason {i}: " + "y" * 300 for i in range(250)]
    async with _agent():
        task_id, taken = await _sent_back_with(comments)
        assert "error" not in taken, taken
        size = _wire_size(taken)
        context = taken["context"]
        omitted = context["omitted"]
        wire = json.dumps(taken, ensure_ascii=False)
        cursors = [o["cursor"] for o in omitted if "cursor" in o]
        assert all(("ask" in o) != ("cursor" in o) for o in omitted), omitted[:3]
        assert all(wire.count(c) == 1 for c in cursors)
        by_id: dict[str, str] = {}
        page = await _call("list_comments", task_id=task_id)
        while True:
            by_id |= {r["id"][:8]: r["body"] for r in page["items"]}
            if not page.get("next_cursor"):
                break
            page = await _call("list_comments", task_id=task_id, cursor=page["next_cursor"])
        reached = {b for b in comments if b in context["text"]}
        assert reached, "the send-back gives no comment"
        for cursor in cursors:
            kind, ref, start, _digest = decode_cursor(cursor)
            if kind == "comment":
                body = by_id[ref[:8]]
                assert body[:start] + await _read_on("", cursor) == body
                reached.add(body)
        (listed,) = [
            o["ask"] for o in omitted if o["reason"] == "listed" and "list_comments" in o["ask"]
        ]
        after = re.search(r"cursor='([^']+)'", listed)
        page = await _call(
            "list_comments", task_id=task_id, **({"cursor": after.group(1)} if after else {})
        )
        while True:
            reached |= {r["body"] for r in page["items"]}
            if not page.get("next_cursor"):
                break
            page = await _call("list_comments", task_id=task_id, cursor=page["next_cursor"])
    assert size <= BUDGET + _ENVELOPE, size
    assert _wire_size(context) <= math.ceil(context["budget_tokens"] * 2.87) + 1_000
    assert set(comments) <= reached, len(set(comments) - reached)


async def test_a_digest_walk_counts_each_edit_once_whatever_is_deleted_during_it() -> None:
    """Six description edits with long comments between some of them, every
    comment deleted after the first page: the edits the pages report add up
    to six, each on the page that carries it.

    On 3af9f8be (its ``core/src`` and ``mcp/src``, these tests) the pages
    reported counts [1, 6]: seven edits for six."""
    async with _agent():
        task = await _call("create_task", title="folded", description="0")
        made = []
        for i, between in enumerate([True, False, True, True, False, True]):
            got = await _call("get_task", task_id=task["id"])
            await _call(
                "update_task",
                task_id=task["id"],
                expected_version=got["version"],
                description=str(i),
            )
            if between:
                made.append(await _call("add_comment", task_id=task["id"], body="c" * 23_000))
        window = _window_days()
        page = await _call("work_digest", **window)
        assert page.get("next_cursor")
        counts = [
            e.get("count", 1)
            for t in page["tasks"]
            if t["task_id"] == task["id"][:8] or t["task_id"] == task["id"]
            for e in t["events"]
            if e["kind"] == "description_edited"
        ]
        for c in made:
            listed = await _call("list_comments", task_id=task["id"])
            version = next(r for r in listed["items"] if r["id"] == c["id"])["version"]
            await _call("delete_comment", comment_id=c["id"], expected_version=version)
        while page.get("next_cursor"):
            page = await _call("work_digest", cursor=page["next_cursor"], **window)
            counts += [
                e.get("count", 1)
                for t in page["tasks"]
                if t["task_id"] == task["id"][:8] or t["task_id"] == task["id"]
                for e in t["events"]
                if e["kind"] == "description_edited"
            ]
    assert sum(counts) == 6, counts


async def test_a_send_back_of_many_findings_leaves_the_text_half_the_budget() -> None:
    """50 attacks with a note of 4,000 characters each and 60 comments, all
    of them findings of the check: the list of what the context left out
    takes at most half the budget, the text keeps the rest, and the answer
    stays within the budget and its envelope. Measured on this branch
    before the share: the list took 17,938 of the context's 20,505 bytes,
    112 lines.

    On 3af9f8be (its ``core/src`` and ``mcp/src``, these tests) the text
    carried no note of the report: the room kept for one cursor line a
    quoted text, 110 of them, was more than the budget."""
    attacks = [
        {
            "kind": "perturbation",
            "command": f"run {i}",
            "expected_exit": 1,
            "exit_code": 0,
            "note": f"note {i} " + "n" * 3_900,
        }
        for i in range(50)
    ]
    async with _agent():
        _task_id, taken = await _sent_back_with(
            ["w" * 500 + f" {i}" for i in range(60)], attacks=attacks
        )
    context = taken["context"]
    listed = _wire_size(context["omitted"])
    assert _wire_size(taken) <= BUDGET + _ENVELOPE, _wire_size(taken)
    assert listed <= math.ceil(context["budget_tokens"] * 2.87 / 2), listed
    assert all(("ask" in o) != ("cursor" in o) for o in context["omitted"])
    assert "note 0 " in context["text"]
