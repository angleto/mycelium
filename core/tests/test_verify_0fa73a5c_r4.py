"""Fifth non-author check of the read budget on task texts (task 0fa73a5c, round 4).

Each test attacks a claim of round 4 (f4de50aa) through the gateway: the
omission list of a take, capped at half its budget and collapsed per kind,
keeps every item reachable exactly once; ``declared_bytes`` bounds the
context on text that is not ASCII; a paged digest splits an edit run at a
page boundary without counting an edit twice or losing one.

Observed on f4de50aa: the 300-handoff case under a scope without
notes:read fails (33,214 bytes on the wire, 16,892 tokens of 8,000); every
other test passes there and guards a claim that held.
"""

from __future__ import annotations

import math
import re
from typing import Any

import pytest
from test_read_budget_every_string import _to  # type: ignore[import-not-found]
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _read_on,
)
from test_verify_0fa73a5c_r3 import _days, _short_handoff  # type: ignore[import-not-found]
from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.task_handoff import HandoffStatus, TaskHandoff
from mycelium_core.operations.paging import decode_cursor
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.billing import BYTES_PER_TOKEN
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL, _PRINCIPAL_SCOPE

BUDGET = read_budget.READ_BUDGET_BYTES
ENVELOPE = read_budget.ANSWER_ENVELOPE_BYTES


def _wire_bytes(out: Any) -> int:
    return len(_wire(out).text.encode())


def _declared(context: dict[str, Any]) -> int:
    return math.ceil(context["budget_tokens"] * BYTES_PER_TOKEN) + 1_000


async def _sent_back(comments: list[str]) -> tuple[str, list[str]]:
    """A task sent back by a checker who wrote ``comments``, and their ids."""
    user, org, _token = _PRINCIPAL.get()
    project, states = await _project(org, user, station=True)
    task = await _call("create_task", title="checked", description="short", tag_ids=[str(project)])
    await _contract(task["id"])
    await _call("task_lease_acquire", task_id=task["id"], include_context=False)
    await _to(task["id"], states["working"])
    await _call("task_lease_acquire", task_id=task["id"], include_context=False)
    await _call("task_handoff_write", **_short_handoff(task["id"]))
    await _to(task["id"], states["checking"])
    first = (await _call("worker_open", label="first checker"))["worker_id"]
    await _call("task_lease_acquire", task_id=task["id"], worker_id=first, include_context=False)
    ids = [
        (await _call("add_comment", task_id=task["id"], body=body, worker_id=first))["id"]
        for body in comments
    ]
    await _to(
        task["id"],
        states["working"],
        worker_id=first,
        report={"cause": "implementation", "assertions": [{"number": 1, "outcome": "fail"}]},
    )
    return task["id"], ids


async def _take(task_id: str) -> dict[str, Any]:
    other = (await _call("worker_open", label="other"))["worker_id"]
    taken = await execute_tool(
        name="task_lease_acquire", arguments={"task_id": task_id, "worker_id": other}
    )
    assert "error" not in taken, taken
    return taken


async def _every_comment_once(
    task_id: str, comments: list[str], ids: list[str], context: dict[str, Any]
) -> dict[str, int]:
    """Each comment reached by exactly one way: whole in the text, by a
    cursor of the list, or by the call a collapsed line names (followed to
    its end). Every cursor reads on to exactly its comment."""
    reached: dict[str, list[str]] = {i: [] for i in ids}
    by_id = dict(zip(ids, comments, strict=True))
    for i, body in by_id.items():
        # The quoting frame drops a quote's trailing blanks.
        if body.rstrip() in context["text"]:
            reached[i].append("whole")
    for o in context["omitted"]:
        if o.get("cursor"):
            kind, ref, start, _digest = decode_cursor(o["cursor"])
            if kind != "comment":
                continue
            rest = await _read_on("", o["cursor"])
            assert by_id[ref][start:] == rest, ref
            reached[ref].append("cursor")
        elif o["reason"] == "listed" and "list_comments(" in (o.get("ask") or ""):
            m = re.search(r"cursor='([^']+)'", o["ask"])
            cursor = m.group(1) if m else None
            first = True
            while first or cursor:
                first = False
                page = await _call("list_comments", task_id=task_id, cursor=cursor)
                for row in page["items"]:
                    if row["id"] in reached:
                        reached[row["id"]].append("listed")
                cursor = page.get("next_cursor")
    wrong = {i: ways for i, ways in reached.items() if len(ways) != 1}
    assert not wrong, f"{len(wrong)} comments not reached exactly once: {list(wrong.items())[:5]}"
    ways = [w[0] for w in reached.values()]
    return {k: ways.count(k) for k in ("whole", "cursor", "listed")}


async def test_collapsed_comments_of_a_send_back_come_back_exactly_once() -> None:
    """250 comments of 310 bytes: the list collapses the comments past its
    share into one list_comments call. Followed to its end, the call and
    the cursors give each comment exactly once."""
    comments = [f"reason {i:03d}: " + "x" * 296 for i in range(250)]
    async with _agent():
        task_id, ids = await _sent_back(comments)
        taken = await _take(task_id)
        context = taken["context"]
        size = _wire_bytes(taken)
        counts = await _every_comment_once(task_id, comments, ids, context)
        print(f"take {size} bytes, context {_wire_bytes(context)}, ways {counts}")
        assert counts["listed"] > 0, "the case must collapse"
    assert _wire_bytes(context) <= _declared(context)
    assert size <= BUDGET + ENVELOPE, size


async def test_a_send_back_in_cjk_emoji_and_accents_is_held_to_what_it_declares() -> None:
    """Comments whose bytes per character differ from ASCII: the context's
    wire size against ``declared_bytes`` and the take against the budget."""
    unit = "perché è già così: 漢字かな한글 \U0001f344\U0001f469\u200d\U0001f4bb "
    comments = [f"reason {i:03d}: " + unit * 40 for i in range(60)]
    async with _agent():
        task_id, ids = await _sent_back(comments)
        taken = await _take(task_id)
        context = taken["context"]
        size = _wire_bytes(taken)
        counts = await _every_comment_once(task_id, comments, ids, context)
        print(
            f"take {size} bytes, context {_wire_bytes(context)} of {_declared(context)} "
            f"declared, ways {counts}"
        )
    assert _wire_bytes(context) <= _declared(context)
    assert size <= BUDGET + ENVELOPE, size


@pytest.mark.parametrize(
    ("count", "scope"),
    [
        (300, None),
        (100, ["tasks:read", "tasks:write", "comments:read"]),
        (300, ["tasks:read", "tasks:write", "comments:read"]),
    ],
)
async def test_a_take_with_many_incoming_notes_it_may_not_read_is_held_to_the_budget(
    count: int, scope: list[str] | None
) -> None:
    """Incoming handoffs whose notes the credential may not read: each note
    is left out with its own get_note call, a kind of one, so no line can
    stand for the others.

    On f4de50aa, 300 handoffs under a scope without notes:read: the take
    answered 33,214 bytes on the wire, context tokens 16,892 against a
    budget of 8,000. With every scope (the control) it holds."""
    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        async with tenant_session(str(org), str(user)) as s:
            made = await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title="after many", description="short"
            )
            successor = made.id
            task = {"id": str(successor)}
            for i in range(count):
                pred = await tasks_svc.create_task(s, org_id=org, actor_id=user, title=f"up {i}")
                note = await notes_svc.create_note_for_task(
                    s, org_id=org, actor_id=user, task_id=pred.id, title="artifact", text="done"
                )
                s.add(
                    TaskHandoff(
                        org_id=org,
                        predecessor_task_id=pred.id,
                        successor_task_id=successor,
                        message=f"handing over {i}",
                        artifact_note_id=note.id,
                        status=HandoffStatus.pending,
                    )
                )
            await s.flush()
        other = (await _call("worker_open", label="other"))["worker_id"]
        reset = _PRINCIPAL_SCOPE.set(scope)
        try:
            taken = await execute_tool(
                name="task_lease_acquire", arguments={"task_id": task["id"], "worker_id": other}
            )
        finally:
            _PRINCIPAL_SCOPE.reset(reset)
        assert "error" not in taken, taken
        context = taken["context"]
        size = _wire_bytes(taken)
        print(
            f"take {size} bytes, context {_wire_bytes(context)} of {_declared(context)} "
            f"declared, {len(context['omitted'])} omissions, tokens {context['tokens']} of "
            f"{context['budget_tokens']}"
        )
    assert context["tokens"] <= context["budget_tokens"]
    assert _wire_bytes(context) <= _declared(context)
    assert size <= BUDGET + ENVELOPE, size


async def _edit_description(task_id: str, text: str) -> None:
    got = await _call("get_task", task_id=task_id)
    await _call("update_task", task_id=task_id, expected_version=got["version"], description=text)


async def test_an_edit_run_across_a_page_boundary_is_split_and_counted_once() -> None:
    """A run of consecutive description edits longer than a page, and edits
    written during the walk: the counts over the pages add up to the run,
    ``events_total`` does not move, and each continuation's ``events_from``
    is the raw events given before it."""
    async with _agent():
        task = await _call("create_task", title="edited", description="v0")
        for i in range(1, 400):
            await _edit_description(task["id"], f"v{i}")
        args = {"start_from": _days()[0], "start_to": _days()[1]}
        pages: list[dict[str, Any]] = []
        cursor = None
        while True:
            page = await _call("work_digest", cursor=cursor, **args)
            pages.append(page)
            if len(pages) == 1:
                for i in range(5):
                    await _edit_description(task["id"], f"during {i}")
            cursor = page.get("next_cursor")
            if not cursor:
                break
        rows = [t for p in pages for t in p["tasks"] if t["task_id"] == task["id"]]
        totals = {r["events_total"] for r in rows}
        edits = [
            sum(e.get("count", 1) for e in r["events"] if e["kind"] == "description_edited")
            for r in rows
        ]
        given = 0
        froms = []
        for r in rows:
            froms.append((r["events_from"], given))
            given += sum(e.get("count", 1) for e in r["events"])
        print(f"{len(pages)} pages, rows {len(rows)}, edits {edits}, totals {totals}, {froms}")
    assert len(rows) > 1, "the run must span a page boundary"
    assert len(totals) == 1, totals
    assert sum(edits) == 399, edits
    assert all(f == g for f, g in froms), froms
    assert given == totals.pop()


async def test_the_third_checks_take_lists_each_omission_once() -> None:
    """The third check's case, measured again: 60 comments of 1,410 bytes
    after a 40,000-byte description. Each cursor once in ``omitted``, none
    repeated in the text, every comment reached exactly once."""
    comments = [f"reason {i}: " + "x" * 1_400 for i in range(60)]
    async with _agent():
        task_id, ids = await _sent_back(comments)
        got = await _call("get_task", task_id=task_id)
        await _call(
            "update_task",
            task_id=task_id,
            expected_version=got["version"],
            description="d " * 20_000,
        )
        taken = await _take(task_id)
        context = taken["context"]
        size = _wire_bytes(taken)
        cursors = [o["cursor"] for o in context["omitted"] if o.get("cursor")]
        asks = [o["ask"] for o in context["omitted"] if o.get("ask")]
        counts = await _every_comment_once(task_id, comments, ids, context)
        print(
            f"take {size} bytes, context {_wire_bytes(context)}, omitted "
            f"{_wire_bytes(context['omitted'])}, {len(cursors)} cursors, ways {counts}"
        )
    assert all(not (o.get("ask") and o.get("cursor")) for o in context["omitted"])
    assert len(set(cursors)) == len(cursors)
    assert len(set(asks)) == len(asks)
    assert not any(c in context["text"] for c in cursors)
    assert size <= BUDGET + ENVELOPE, size
