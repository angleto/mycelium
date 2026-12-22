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
workspace of long texts. Each test says what it observed on 51fff008: the
module was run with ``core/src`` and ``mcp/src`` as they are there and the
tests and conftest of this revision, and every test of it failed.
"""

from __future__ import annotations

import json
import logging
import uuid
from typing import Any

import pytest
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _read_on,
)

from mycelium_core import text_window
from mycelium_core.db import tenant_session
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
