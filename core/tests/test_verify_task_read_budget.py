"""Adversarial checks of the read budget on task texts (task 0fa73a5c).

Written by a verifier who did not write the change. Each test attacks one
claim of the delivery through the gateway, the surface a hosted client
reads: that every answer stays near the budget, that following the cursors
rebuilds the exact bytes of the text (multibyte UTF-8, emoji, CRLF, code
fences across a window boundary), that a cursor grants nothing a caller
could not already read, and that no tool hands back a long text whole.
"""

from __future__ import annotations

import os
import time
import uuid
from typing import Any

from sqlalchemy import create_engine
from sqlalchemy import text as sql
from test_task_read_budget import _agent, _call, _size, _window_days

from mycelium_core.operations.paging import decode_cursor, encode_cursor
from mycelium_core.services.text_patch import body_sha256
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import execute_tool

BUDGET = read_budget.READ_BUDGET_BYTES
#: What an answer may carry besides its texts and still be "about 26 kB".
_ENVELOPE = 4_000


def _su(statement: str, **params: Any) -> Any:
    """Run one statement as the database owner, past RLS: test setup only."""
    engine = create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        with engine.begin() as conn:
            res = conn.execute(sql(statement), params)
            return res.fetchall() if res.returns_rows else None
    finally:
        engine.dispose()


def _full(table: str, short: str) -> str:
    """The whole uuid behind the short id an answer shows."""
    (row,) = _su(f"SELECT id FROM {table} WHERE id::text LIKE :p", p=short + "%")  # noqa: S608
    return str(row[0])


def _hostile_text() -> str:
    """About 124 kB that exercises every way a byte-exact join can fail."""
    parts: list[str] = []
    parts.append("# Brief\r\n\r\nRighe con CRLF, però già così.\r\n" * 300)
    parts.append("emoji 🍄👩‍👩‍👧‍👦🇮🇹 e combinanti é ä\n" * 300)
    # A fenced block placed so that it straddles the first 24 kB boundary.
    parts.append("```python\n" + "x = '🍄 \"quoted\" \\t tab\t'\n" * 400 + "```\n")
    # A tilde fence holding a backtick line, then one longer than a window.
    parts.append("~~~\n```not a close\n~~~\n")
    parts.append("```\n" + "codice lungo è\n" * 2_500 + "```\n")
    # One line longer than any window, of four-byte characters, no newline.
    parts.append("🍄" * 8_000 + "\n")
    parts.append("fine senza a capo finale 🇮🇹")
    return "".join(parts)


async def _read_on(first: str, cursor: str | None, *, max_bytes: int | None = None) -> str:
    """Follow ``read_text`` to the end, asserting each answer's size and that
    every cursor moves forward (a cursor that does not would loop forever)."""
    pieces = [first]
    last = -1
    for _ in range(1_000):
        if cursor is None:
            return "".join(pieces)
        offset = decode_cursor(cursor)[2]
        assert offset > last, f"cursor did not advance: {offset} after {last}"
        last = offset
        args: dict[str, Any] = {"cursor": cursor}
        if max_bytes is not None:
            args["max_bytes"] = max_bytes
        got = await _call("read_text", **args)
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        pieces.append(got["text"])
        cursor = got.get("text_cursor")
    raise AssertionError("read_text did not reach the end in 1,000 windows")


# --------------------------------------------------------------------------
# a. The 120 kB cases, byte-exact, through every tool named by the task
# --------------------------------------------------------------------------


async def test_a_hostile_description_rebuilds_exactly_from_every_task_tool() -> None:
    body = _hostile_text()
    assert len(body.encode()) > 115_000
    sizes: dict[str, int] = {}
    async with _agent():
        task = await _call("create_task", title="ostile", description=body)
        stored = await _call("get_task", task_id=task["id"], full_description=True)
        sizes["get_task full"] = _size(stored)
        assert stored["description_bytes"] == len(body.encode()), "storage changed the text"
        assert await _read_on(stored["description"], stored["description_cursor"]) == body

        head = await _call("get_task", task_id=task["id"])
        sizes["get_task head"] = _size(head)
        assert await _read_on(head["description"], head["description_cursor"]) == body

        for name in ("task_offer", "task_decline", "task_claim"):
            got = await execute_tool(name=name, arguments={"task_id": task["id"]})
            if "error" in got:
                sizes[name] = -1  # refused for this actor; size not measurable
                continue
            sizes[name] = _size(got)
            assert _size(got) <= BUDGET + _ENVELOPE, (name, _size(got))
            assert await _read_on(got["description"], got.get("description_cursor")) == body

        digest = await _call("work_digest", **_window_days())
        sizes["work_digest"] = _size(digest)
        (row,) = digest["tasks"]
        assert await _read_on(row["description"], row["description_cursor"]) == body

        await _call("add_comment", task_id=task["id"], body=body)
        comments = await _call("list_comments", task_id=task["id"])
        sizes["list_comments"] = _size(comments)
        assert await _read_on(comments[0]["body"], comments[0].get("body_cursor")) == body

    for name, size in sizes.items():
        assert size <= BUDGET + _ENVELOPE, (name, size, sizes)
    print("sizes", sizes)


async def test_task_pull_rebuilds_a_hostile_brief_exactly() -> None:
    body = _hostile_text()
    async with _agent():
        task = await _call("create_task", title="ostile", description=body)
        worker = await _call("worker_open", label="pull")
        got = await _call("task_pull", state_id=task["state_id"], worker_id=worker["worker_id"])
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        brief = got["task"]
        assert await _read_on(brief["description"], brief["description_cursor"]) == body


async def test_read_text_with_a_tiny_budget_still_makes_progress_on_emoji() -> None:
    """``max_bytes`` of 1 to 3 is accepted (only <= 0 is refused, "since a
    window of nothing never makes progress"), but a window of 3 bytes holds
    no four-byte character."""
    body = "🍄" * 20_000
    async with _agent():
        task = await _call("create_task", title="emoji", description=body)
        head = await _call("get_task", task_id=task["id"])
        cursor = head["description_cursor"]
        got = await _call("read_text", cursor=cursor, max_bytes=3)
        assert (
            got["text"] != "" or decode_cursor(got["text_cursor"])[2] > decode_cursor(cursor)[2]
        ), (
            "accepted max_bytes=3 answers an empty window and the same cursor: "
            "a client following it loops forever"
        )


# --------------------------------------------------------------------------
# b. Cursor security: what a cursor names is read as the caller's own read
# --------------------------------------------------------------------------


def _forge(kind: str, ref: str, offset: int, whole: str | None) -> str:
    """A cursor built by hand: the digest is a prefix of a plain SHA-256, so
    anyone who knows the text can build one."""
    digest = body_sha256(whole)[:16] if whole is not None else "0" * 16
    return encode_cursor([kind, ref, offset, digest])


async def _error(cursor: str, **extra: Any) -> dict[str, Any]:
    got = await execute_tool(name="read_text", arguments={"cursor": cursor, **extra})
    assert isinstance(got, dict) and "error" in got, got
    return got["error"]


async def test_a_forged_cursor_reads_only_what_the_caller_reads_anyway() -> None:
    body = "riga\n" * 10_000
    async with _agent():
        task = await _call("create_task", title="mio", description=body)
        tid = _full("tasks", task["id"])
        # Forged on a text the caller can read: it works, and grants nothing new.
        got = await _call("read_text", cursor=_forge("task", tid, 5, body))
        assert body[5:].startswith(got["text"])
        # Offsets outside the text are refused, not clamped.
        for bad in (-1, len(body) + 1):
            err = await _error(_forge("task", tid, bad, body))
            assert err["code"] == "operation.invalid_argument", err
        # A bool offset is refused.
        err = await _error(encode_cursor(["task", tid, True, body_sha256(body)[:16]]))
        assert err["code"] == "operation.invalid_argument", err
        # A trashed task is absent, even with the right digest.
        await _call("delete_task", task_id=task["id"], expected_version=task["version"])
        err = await _error(_forge("task", tid, 0, body))
        assert err["code"].endswith("not_found"), err


async def test_another_workspace_text_is_absent_for_every_kind_and_leaks_no_version() -> None:
    body = "segreto\n" * 5_000
    async with _agent():
        task = await _call("create_task", title="loro", description=body)
        comment = await _call("add_comment", task_id=task["id"], body=body)
        note = await _call("create_note", kind="text", text=body, title="loro")
        part_id = note["parts"][0]["id"]
        # Visible to its own workspace, so the cursors below are well formed.
        ok = await _call("read_text", cursor=_forge("part", part_id, 0, body))
        assert body.startswith(ok["text"])
    targets = [
        ("task", _full("tasks", task["id"])),
        ("comment", comment["id"]),
        ("part", part_id),
        ("summary", _full("notes", note["id"])),
    ]
    async with _agent():
        for kind, ref in targets:
            for whole in (body, None):  # right digest and wrong digest
                err = await _error(_forge(kind, ref, 0, whole))
                assert err["code"].endswith("not_found"), (kind, whole is None, err)
                assert "current_version" not in (err.get("params") or {}), err


async def test_a_turn_of_a_note_that_is_not_effective_is_absent() -> None:
    """The delivery declares notes.get_turn's gate untested: attack it."""
    async with _agent() as (_person, org):
        session = await _call("start_conversation_session", title="gated")
        note_id = _full("notes", session["id"])
        turn_id = str(uuid.uuid4())
        content = "turno\n" * 6_000
        _su(
            "INSERT INTO note_turns (id, org_id, note_id, ord, role, content) "
            "VALUES (:id, :org, :note, 0, 'user', :c)",
            id=turn_id,
            org=org,
            note=note_id,
            c=content,
        )
        cursor = _forge("turn", turn_id, 0, content)
        visible = await _call("read_text", cursor=cursor)
        assert content.startswith(visible["text"])
        listed = await _call("list_turns", note_id=note_id)
        assert len(listed["items"]) == 1

        for state in ("proposed", "declined"):
            _su("UPDATE notes SET review_state = :st WHERE id = :id", st=state, id=note_id)
            err = await _error(cursor)
            assert err["code"].endswith("not_found"), (state, err)
            listed = await _call("list_turns", note_id=note_id)
            assert listed["items"] == [], "list_turns hides it too"

        _su("UPDATE notes SET review_state = NULL, deleted_at = now() WHERE id = :id", id=note_id)
        err = await _error(cursor)
        assert err["code"].endswith("not_found"), err


async def test_a_gated_note_summary_is_absent() -> None:
    async with _agent():
        note = await _call("create_note", kind="text", text="corpo", title="riassunto")
        nid = _full("notes", note["id"])
        summary = "riassunto lungo\n" * 3_000
        _su("UPDATE notes SET summary = :s WHERE id = :id", s=summary, id=nid)
        cursor = _forge("summary", nid, 0, summary)
        ok = await _call("read_text", cursor=cursor)
        assert summary.startswith(ok["text"])
        _su("UPDATE notes SET review_state = 'proposed' WHERE id = :id", id=nid)
        err = await _error(cursor)
        assert err["code"].endswith("not_found"), err


async def test_a_deleted_comment_is_read_as_get_comment_reads_it() -> None:
    """``_text_source`` reads comments with ``include_deleted=True``: check
    that ``get_comment`` answers a deleted comment the same way."""
    body = "commento\n" * 5_000
    async with _agent():
        task = await _call("create_task", title="c", description="breve")
        comment = await _call("add_comment", task_id=task["id"], body=body)
        _su("UPDATE comments SET deleted_at = now() WHERE id = :id", id=comment["id"])
        via_get = await execute_tool(name="get_comment", arguments={"comment_id": comment["id"]})
        via_cursor = await execute_tool(
            name="read_text", arguments={"cursor": _forge("comment", comment["id"], 0, body)}
        )
        assert ("error" in via_get) == ("error" in via_cursor), (via_get, via_cursor)


# --------------------------------------------------------------------------
# c. Many small texts, and the rows around them
# --------------------------------------------------------------------------


async def test_many_short_descriptions_stay_near_the_budget() -> None:
    """500 tasks with 200-byte descriptions: 100 kB of text, 500 rows."""
    async with _agent():
        await _call("create_task", title="seme", description="d" * 200)
        for i in range(499):
            await _call("create_task", title=f"t{i}", description=f"{i:04d} " + "d" * 195)
        t0 = time.monotonic()
        got = await _call("work_digest", **_window_days())
        elapsed = time.monotonic() - t0
        rows = got["tasks"]
        texts = sum(len((r.get("description") or "").encode()) for r in rows)
        print(f"500 tasks: rows={len(rows)} answer={_size(got)} texts={texts} {elapsed:.1f}s")
        assert texts <= BUDGET


async def test_two_thousand_events_measure_the_unbounded_rows() -> None:
    """Declared: the budget bounds text, not rows. Measured, not asserted."""
    async with _agent():
        task = await _call("create_task", title="eventi", description="breve")
        for i in range(2_000):
            await _call("add_comment", task_id=task["id"], body=f"c{i}")
        got = await _call("work_digest", **_window_days())
        print(f"2000 comments: answer={_size(got)} events={len(got['tasks'][0]['events'])}")


# --------------------------------------------------------------------------
# d. Tools that hand back a long text whole
# --------------------------------------------------------------------------


async def test_task_revisions_hand_back_the_whole_description() -> None:
    """The ADR's list of texts still whole names comment and note revision
    snapshots, not task revision snapshots, and a task revision's snapshot
    carries the whole description."""
    body = "riga di brief, però lunga\n" * 5_000  # about 130 kB
    async with _agent():
        task = await _call("create_task", title="rev", description=body)
        await _call(
            "update_task",
            task_id=task["id"],
            expected_version=task["version"],
            description=body + "altra\n",
        )
        revs = await _call("list_task_revisions", task_id=task["id"])
        size_list = _size(revs)
        one = await _call("get_task_revision", task_id=task["id"], revision_id=revs[0]["id"])
        size_one = _size(one)
    assert size_list <= BUDGET + _ENVELOPE and size_one <= BUDGET + _ENVELOPE, (
        f"list_task_revisions {size_list} bytes, get_task_revision {size_one} bytes"
    )


async def test_a_json_heavy_description_on_the_wire() -> None:
    """The budget counts UTF-8 bytes of the text, not of the JSON: quotes and
    newlines double on the wire, control characters take six bytes."""
    body = '"\n' * 60_000 + "\x01" * 60_000
    async with _agent():
        task = await _call("create_task", title="json", description=body)
        got = await _call("get_task", task_id=task["id"], full_description=True)
        print(f"quote/newline description: wire {_size(got)} bytes")
        tail = await _call(
            "read_text", cursor=_forge("task", _full("tasks", task["id"]), 120_000, body)
        )
        print(f"control-char window: wire {_size(tail)} bytes")


# --------------------------------------------------------------------------
# f. stale_version between two windows
# --------------------------------------------------------------------------


async def test_an_edit_between_two_windows_is_stale_not_mixed() -> None:
    body = "prima versione 🍄\n" * 8_000
    async with _agent():
        task = await _call("create_task", title="stale", description=body)
        head = await _call("get_task", task_id=task["id"], full_description=True)
        second = await _call("read_text", cursor=head["description_cursor"])
        assert second["text_cursor"]
        edited = await _call(
            "update_task",
            task_id=task["id"],
            expected_version=head["version"],
            description=body.replace("prima", "dopo!"),  # same length in characters
        )
        err = await _error(second["text_cursor"])
        assert err["code"] == "concurrency.stale_version", err
        assert err["params"]["current_version"] == edited["version"]
        # The same for a comment edited between two windows.
        comment = await _call("add_comment", task_id=task["id"], body=body)
        listed = await _call("list_comments", task_id=task["id"])
        cursor = listed[0]["body_cursor"]
        await _call(
            "update_comment",
            comment_id=comment["id"],
            body=body.replace("prima", "dopo!"),
            expected_version=comment["version"],
        )
        err = await _error(cursor)
        assert err["code"] == "concurrency.stale_version", err


def test_cutting_short_texts_never_makes_the_answer_longer() -> None:
    """Once the budget is spent every later text comes back empty with its
    markers, about 150 bytes each. A text shorter than its markers is then
    replaced by something longer than itself: the cut grows the answer."""
    rows = [
        {
            "task_id": str(uuid.uuid4()),
            "description": read_budget.Long(
                f"{i:04d} " + "d" * 55, kind=read_budget.TextKind.task, ref=str(uuid.uuid4())
            ),
        }
        for i in range(2_000)
    ]
    plain = {"tasks": [{**r, "description": str(r["description"])} for r in rows]}
    cut = read_budget.render({"tasks": rows})
    print(f"2000 x 60 B: whole {_size(plain)} bytes, rendered {_size(cut)} bytes")
    assert _size(cut) <= _size(plain), (_size(cut), _size(plain))
