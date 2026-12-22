"""Fourth non-author check of the read budget on task texts (task 0fa73a5c, round 3).

Each test attacks a claim of the round through the gateway. The first two
were observed failing on 3af9f8be, the revision checked, with the figures
in their docstrings; the third passed there and guards the text kind the
round added.
"""

from __future__ import annotations

from typing import Any

from test_read_budget_every_string import _to  # type: ignore[import-not-found]
from test_task_read_budget import (  # type: ignore[import-not-found]
    _agent,
    _call,
    _contract,
    _read_on,
)
from test_verify_attribution_r3 import _project  # type: ignore[import-not-found]

from mycelium_core.operations.paging import decode_cursor
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import _wire, execute_tool
from mycelium_mcp.server import _PRINCIPAL

BUDGET = read_budget.READ_BUDGET_BYTES
ENVELOPE = read_budget.ANSWER_ENVELOPE_BYTES


def _wire_bytes(out: Any) -> int:
    return len(_wire(out).text.encode())


async def test_a_take_after_a_send_back_of_many_comments_is_held_to_the_budget() -> None:
    """A send-back whose checker wrote many comments, none long: the
    context cuts the send-back to half its budget and lists a cursor for
    every comment it did not reach, once in its text and again in
    ``omitted``, where each cursor is written twice (``ask`` and
    ``cursor``). The text is held to the budget; the list beside it is not.

    On 3af9f8be: 60 comments of 1,410 bytes and a 40,000-byte description,
    taken by a session that did not write the round: the take answered
    39,005 bytes on the wire (the gate logged 39,061), the context 38,637,
    of which the text 22,862 (7,966 of 8,000 tokens) and ``omitted``
    15,641 for 57 cursors. Every cursor read on exactly, and no comment was
    lost (4 whole, 56 with a cursor)."""
    description = "d " * 20_000
    comments = [f"reason {i}: " + "x" * 1_400 for i in range(60)]
    async with _agent():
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
        await _call(
            "task_lease_acquire", task_id=task["id"], worker_id=first, include_context=False
        )
        for body in comments:
            await _call("add_comment", task_id=task["id"], body=body, worker_id=first)
        await _to(
            task["id"],
            states["working"],
            worker_id=first,
            report={"cause": "implementation", "assertions": [{"number": 1, "outcome": "fail"}]},
        )
        other = (await _call("worker_open", label="other"))["worker_id"]
        taken = await execute_tool(
            name="task_lease_acquire", arguments={"task_id": task["id"], "worker_id": other}
        )
        assert "error" not in taken, taken
        context = taken["context"]
        cursors = [o["cursor"] for o in context["omitted"] if o.get("cursor")]
        size = _wire_bytes(taken)
        print(
            f"take {size} bytes, context {_wire_bytes(context)}, text "
            f"{_wire_bytes(context['text'])}, omitted {_wire_bytes(context['omitted'])}, "
            f"{len(cursors)} cursors, tokens {context['tokens']}"
        )
        whole_in_text = sum(b in context["text"] for b in comments)
        comment_cursors = sum(decode_cursor(c)[0] == "comment" for c in cursors)
        print(f"{whole_in_text} comments whole, {comment_cursors} with a cursor")
        assert whole_in_text + comment_cursors == len(comments)
        for cursor in cursors:
            kind, _ref, start, _digest = decode_cursor(cursor)
            rest = await _read_on("", cursor)
            if kind == "task":
                whole = description
            else:
                assert kind == "comment", kind
                assert any(b[start:] == rest for b in comments), start
                continue
            assert whole[:start] + rest == whole
    assert size <= BUDGET + ENVELOPE, size


def _short_handoff(task_id: str) -> dict[str, Any]:
    return {
        "task_id": task_id,
        "done": [{"what": "done"}],
        "remaining": "nothing",
        "decided": "nothing",
        "doubts": "none",
        "outside": [],
        "memory_ids": [],
    }


async def _edit_description(task_id: str, text: str) -> None:
    got = await _call("get_task", task_id=task_id)
    await _call("update_task", task_id=task_id, expected_version=got["version"], description=text)


async def test_a_digest_walk_counts_a_description_edit_once_when_a_comment_goes() -> None:
    """Consecutive description edits are folded into one event, keyed by the
    last edit, after the events are read as of the walk's instant. A comment
    between two edits keeps them apart on the first page; deleted during
    the walk, the next page folds both edits into one event keyed past the
    cursor, and the edit the first page already gave is given again.

    On 3af9f8be: two edits read as [1, 2], three in all."""
    async with _agent():
        task = await _call("create_task", title="folded", description="one")
        await _edit_description(task["id"], "two")
        comment = await _call("add_comment", task_id=task["id"], body="c" * 23_000)
        await _edit_description(task["id"], "three")
        args = {"start_from": _days()[0], "start_to": _days()[1]}
        first = await _call("work_digest", **args)
        row = next(t for t in first["tasks"] if t["task_id"] == task["id"])
        edits = [e.get("count", 1) for e in row["events"] if e["kind"] == "description_edited"]
        assert first.get("next_cursor"), "the first page must end inside the task"
        got = await _call("list_comments", task_id=task["id"])
        rows = got["items"] if isinstance(got, dict) else got
        version = next(c for c in rows if c["id"] == comment["id"])["version"]
        await _call("delete_comment", comment_id=comment["id"], expected_version=version)
        cursor = first.get("next_cursor")
        while cursor:
            page = await _call("work_digest", cursor=cursor, **args)
            for t in page["tasks"]:
                if t["task_id"] == task["id"]:
                    edits += [
                        e.get("count", 1) for e in t["events"] if e["kind"] == "description_edited"
                    ]
            cursor = page.get("next_cursor")
    assert sum(edits) == 2, f"description edits read: {edits}"


def _days() -> tuple[str, str]:
    import datetime as dt

    now = dt.datetime.now(dt.UTC)
    return (
        (now - dt.timedelta(days=1)).isoformat(),
        (now + dt.timedelta(days=1)).isoformat(),
    )


async def test_a_report_note_cursor_reads_on_in_its_workspace_and_nowhere_else() -> None:
    """The new text kind of this round: a note of a check's report, cut by
    a take's context, reads on to exactly the note, and the same cursor
    from another workspace reads as absent."""
    note = 'v"\\\x01\n' * 798
    async with _agent():
        user, org, _token = _PRINCIPAL.get()
        project, states = await _project(org, user, station=True)
        task = await _call(
            "create_task", title="checked", description="short", tag_ids=[str(project)]
        )
        await _contract(task["id"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _to(task["id"], states["working"])
        await _call("task_lease_acquire", task_id=task["id"], include_context=False)
        await _call("task_handoff_write", **_short_handoff(task["id"]))
        await _to(task["id"], states["checking"])
        first = (await _call("worker_open", label="first checker"))["worker_id"]
        await _call(
            "task_lease_acquire", task_id=task["id"], worker_id=first, include_context=False
        )
        await _call("add_comment", task_id=task["id"], body="no", worker_id=first)
        await _to(
            task["id"],
            states["working"],
            worker_id=first,
            report={
                "cause": "implementation",
                "assertions": [{"number": 1, "outcome": "fail", "note": note}],
            },
        )
        other = (await _call("worker_open", label="other"))["worker_id"]
        taken = await _call("task_lease_acquire", task_id=task["id"], worker_id=other)
        context = taken["context"]
        cursors = [
            o["cursor"]
            for o in context["omitted"]
            if o.get("cursor") and decode_cursor(o["cursor"])[0] == "vrf"
        ]
        assert len(cursors) == 1, context["omitted"]
        start = decode_cursor(cursors[0])[2]
        assert note[:start] + await _read_on("", cursors[0]) == note
    async with _agent():
        foreign = await execute_tool(name="read_text", arguments={"cursor": cursors[0]})
    assert "error" in foreign, str(foreign)[:300]
    assert "not_found" in foreign["error"]["code"], foreign["error"]
