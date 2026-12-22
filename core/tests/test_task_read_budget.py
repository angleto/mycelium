"""No MCP answer carries more long text than a client takes, and none loses a byte.

The note reads were windowed on 2026-11-27 (``test_read_budget.py``) and the
task texts were not. Measured on 2026-12-08 against the sources of 8d8d3452,
over one task with a 124,000-byte description and three comments as long,
through the gateway as a client reads it: ``get_task(full_description=True)``
answered 128,629 bytes (about 61,500 tokens at 2.87 bytes a token),
``task_pull`` 129,046 and ``work_digest`` 513,059 (about 245,700 tokens),
against the 24,000 of text plus a few kilobytes of fields the note reads
answer in. After the change the same three answer 25,573, 25,990 and 26,474.

The contract pinned here, for every long text a tool answers with (a task's
description, a comment, a conversation turn, a time entry's memo, as well as
the note texts):

- one budget of ``READ_BUDGET_BYTES`` per answer, spent in the order the
  answer lists its texts, so a list of texts each under the budget is still
  held to it in total;
- a cut says so beside the text: ``K_truncated``, the whole ``K_bytes``, and
  a ``K_cursor`` that ``read_text`` continues until there is none, the
  windows joining to the text exactly;
- a window never ends inside a UTF-8 sequence, and ends outside a markdown
  code block when it holds a line end that is;
- a cursor is bound to the text it was cut from: read after an edit it is
  ``concurrency.stale_version``, used on another text it is refused;
- a caller may ask for less than the budget, never for more;
- the cut is made in one place, the registry every tool is added to, so no
  tool reaches a client without it.

Each test of this module was seen failing against the defect or a mutant of
the fix; the record is at the end of the module.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from contextvars import ContextVar
from typing import Any

import pytest
from _fake_ai import FakeLLM

from mycelium_core import text_window
from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import UnprocessableError
from mycelium_core.operations.paging import decode_cursor, encode_cursor
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.text_patch import body_sha256
from mycelium_mcp import read_budget
from mycelium_mcp.gateway import execute_tool
from mycelium_mcp.read_budget import Long, TextKind
from mycelium_mcp.server import _PRINCIPAL, mcp

BUDGET = read_budget.READ_BUDGET_BYTES

#: What an answer carries besides its texts, as in ``test_read_budget.py``.
_ENVELOPE = 4_000


def _size(payload: Any) -> int:
    """Bytes as the gateway sends them: compact JSON, UTF-8, not escaped."""
    return len(json.dumps(payload, separators=(",", ":"), default=str, ensure_ascii=False).encode())


def _lines(n_bytes: int, tag: str = "riga") -> str:
    """Markdown lines with accented Italian, about ``n_bytes`` long."""
    line = f"- {tag}: però già così, niente di più\n"
    return line * (n_bytes // len(line.encode()))


# --------------------------------------------------------------------------
# The renderer, alone
# --------------------------------------------------------------------------


def _continue(text: Long, first: dict[str, Any], key: str) -> str:
    """Read ``text`` on from the answer ``first`` gave, window by window,
    the way ``read_text`` does it: from the cursor's offset, after checking
    the cursor was cut from this text."""
    pieces, cursor = [first[key]], first.get(f"{key}_cursor")
    address = (text.kind.value, text.ref) if text.kind and text.ref else ()
    while cursor is not None:
        start = text_window.resume(cursor, str(text), version=1, operation="t", address=address)
        got = read_budget.render({key: Long(str(text), kind=text.kind, ref=text.ref, start=start)})
        assert len(got[key].encode()) <= BUDGET
        pieces.append(got[key])
        cursor = got.get(f"{key}_cursor")
    return "".join(pieces)


def test_texts_each_under_the_budget_share_one_budget() -> None:
    texts = [_lines(3_000, f"t{i}") for i in range(12)]
    rows = [
        {"id": str(i), "description": Long(t, kind=TextKind.task, ref=str(i))}
        for i, t in enumerate(texts)
    ]
    out = read_budget.render({"tasks": rows})["tasks"]
    assert sum(len(r["description"].encode()) for r in out) <= BUDGET
    whole = [r for r, t in zip(out, texts, strict=True) if r["description"] == t]
    cut = [r for r, t in zip(out, texts, strict=True) if r["description"] != t]
    assert whole and cut, "the first texts fit whole and the later ones are cut"
    for r, t in zip(out, texts, strict=True):
        if r["description"] == t:
            assert "description_truncated" not in r
            continue
        assert r["description_truncated"] is True
        assert r["description_bytes"] == len(t.encode())
        source = Long(t, kind=TextKind.task, ref=r["id"])
        assert _continue(source, r, "description") == t


def test_a_cut_text_says_how_long_it_is_and_where_to_read_on() -> None:
    body = _lines(60_000)
    out = read_budget.render({"description": Long(body, kind=TextKind.task, ref="abc")})
    assert out["description_truncated"] is True
    assert out["description_bytes"] == len(body.encode())
    kind, ref, start, digest = decode_cursor(out["description_cursor"])
    assert (kind, ref, start) == ("task", "abc", len(out["description"]))
    assert digest == body_sha256(body)[:16]


def test_a_text_with_no_address_is_cut_and_says_so_without_a_cursor() -> None:
    out = read_budget.render({"transcript": Long(_lines(60_000))})
    assert out["transcript_truncated"] is True
    assert "transcript_cursor" not in out


def test_a_short_text_carries_no_markers() -> None:
    out = read_budget.render({"description": Long("breve", kind=TextKind.task, ref="a")})
    assert out == {"description": "breve"}


def test_a_head_is_held_below_the_budget() -> None:
    body = "x" * 1_700
    out = read_budget.render({"description": Long(body, kind=TextKind.task, ref="a", cap=1_200)})
    assert out["description"] == "x" * 1_200
    assert out["description_bytes"] == 1_700


@pytest.mark.parametrize(
    "text",
    [
        "🍄" * 20_001 + "\n" + "è" * 7_777,  # four and two bytes, one line longer than any window
        "a" + "€" * 30_000,  # three bytes, off by one from a multiple
        ("é" * 9_000 + "\n") * 3,  # combining accents: characters, not graphemes
    ],
)
@pytest.mark.parametrize("cap", [None, 1_201, 4_999])
def test_no_window_splits_a_character_and_the_windows_join_exactly(
    text: str, cap: int | None
) -> None:
    source = Long(text, kind=TextKind.task, ref="a", cap=cap)
    first = read_budget.render({"description": source})
    assert first["description"].encode("utf-8").decode("utf-8") == first["description"]
    pieces, start = [first["description"]], len(first["description"])
    while start < len(text):
        got = read_budget.render(
            {"description": Long(text, kind=TextKind.task, ref="a", start=start, cap=cap)}
        )
        window = got["description"]
        assert 0 < len(window.encode()) <= (cap or BUDGET)
        pieces.append(window)
        start += len(window)
    assert "".join(pieces) == text


def _fences_balanced(window: str) -> bool:
    opened: str | None = None
    for line in window.split("\n"):
        body = line.lstrip(" ")
        mark = next((m for m in ("```", "~~~") if body.startswith(m)), None)
        if mark is None or len(line) - len(body) > 3:
            continue
        opened = mark if opened is None else (None if mark == opened else opened)
    return opened is None


def _markdown() -> str:
    block = "```python\n" + "valore = 'però'  # ~~~ non chiude\n" * 120 + "```\n"
    prose = "Testo tra un blocco e l'altro, con accenti: già.\n" * 40
    return (prose + block) * 12


def test_a_window_ends_outside_a_code_block_when_it_can() -> None:
    text = _markdown()
    windows, start = [], 0
    while True:
        w = text_window.window(text, start=start, budget=8_000)
        windows.append(w.text)
        if w.next_start is None:
            break
        start = w.next_start
    assert "".join(windows) == text
    assert all(_fences_balanced(w) for w in windows), "no window cuts a block in two"


def test_a_code_block_longer_than_a_window_is_cut_at_line_ends() -> None:
    text = "intro\n```\n" + "riga di codice\n" * 3_000 + "```\nfine\n"
    windows, start = [], 0
    while True:
        w = text_window.window(text, start=start, budget=BUDGET)
        windows.append(w.text)
        if w.next_start is None:
            break
        assert w.text.endswith("\n")
        start = w.next_start
    assert "".join(windows) == text


def test_a_cursor_cut_from_one_text_is_refused_on_another() -> None:
    body = _lines(60_000)
    first = read_budget.render({"description": Long(body, kind=TextKind.task, ref="a")})
    token = first["description_cursor"]
    with pytest.raises(UnprocessableError):
        text_window.resume(token, body, version=1, operation="t", address=("task", "b"))
    with pytest.raises(UnprocessableError):
        text_window.resume(token, body, version=1, operation="t", address=("comment", "a"))


def test_a_caller_budget_above_the_ceiling_gets_the_ceiling() -> None:
    assert read_budget.cap(10**12, operation="t") == BUDGET
    assert read_budget.cap(None, operation="t") == BUDGET
    assert read_budget.cap(500, operation="t") == 500
    for refused in (0, -1):
        with pytest.raises(UnprocessableError):
            read_budget.cap(refused, operation="t")


async def test_every_tool_is_rendered_where_it_is_registered() -> None:
    """The one place the cut is made: a tool that skipped it would answer
    with whole texts on both transports."""
    import mycelium_mcp.server  # noqa: F401  (binds every tool)
    from mycelium_mcp.server import mcp

    tools = mcp._tool_manager.list_tools()
    assert tools
    unrendered = sorted(t.name for t in tools if not getattr(t.fn, "__budgeted__", False))
    assert not unrendered, unrendered

    @mcp.tool(name="zz_budget_probe")
    async def zz_budget_probe() -> dict[str, Any]:
        return {"text": Long("x\n" * 40_000, kind=TextKind.turn, ref="r")}

    try:
        got = mcp._tool_manager.get_tool("zz_budget_probe")
        assert got is not None
        assert len((await got.fn())["text"].encode()) <= BUDGET
    finally:
        mcp.remove_tool("zz_budget_probe")


def test_read_text_asks_the_scope_of_the_text_its_cursor_names() -> None:
    from mycelium_mcp.tool_scopes import _READ_TEXT_SCOPES, required_scope_for_call

    assert set(_READ_TEXT_SCOPES) == set(TextKind)
    expected = {
        TextKind.task: "tasks:read",
        TextKind.comment: "comments:read",
        TextKind.part: "notes:read",
        TextKind.summary: "notes:read",
        TextKind.turn: "notes:read",
        TextKind.memo: "time:read",
    }
    for kind, scope in expected.items():
        token = encode_cursor([kind.value, str(uuid.uuid4()), 0, "0" * 16])
        assert required_scope_for_call("read_text", {"cursor": token}) == scope
    for bad in ("not-a-cursor", encode_cursor(["nope", "x", 0, "0"]), None):
        assert required_scope_for_call("read_text", {"cursor": bad}) is None


# --------------------------------------------------------------------------
# The tools, through the gateway
# --------------------------------------------------------------------------


#: The worker the agent of the test at hand writes as.
_WORKER: ContextVar[str | None] = ContextVar("read_budget_worker", default=None)


@asynccontextmanager
async def _agent() -> AsyncIterator[tuple[str, str]]:
    """A workspace and an agent credential in it: ``worker_open`` needs a
    credential of its own, which a person's session does not have. Yields
    the person's own token and the workspace, for the setup only a person
    may do."""
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="TASK WINDOWS",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        minted = await at_svc.mint(s, org_id=r.org_id, actor_id=r.user_id, name="agent")
    reset = _PRINCIPAL.set((r.user_id, r.org_id, minted.token.id))
    worker = None
    try:
        worker = _WORKER.set((await _call("worker_open", label="lettura"))["worker_id"])
        yield r.token, str(r.org_id)
    finally:
        if worker is not None:
            _WORKER.reset(worker)
        _PRINCIPAL.reset(reset)


def _as_worker(name: str, arguments: dict[str, Any]) -> dict[str, Any]:
    """The arguments with the agent's worker, for the tools that take one: an
    agent writes on a task as a working session of its own."""
    worker = _WORKER.get()
    if worker is None or "worker_id" not in mcp.declares(name):
        return arguments
    return {"worker_id": worker, **arguments}


async def _call(name: str, **arguments: Any) -> Any:
    out = await execute_tool(name=name, arguments=_as_worker(name, arguments))
    assert not (isinstance(out, dict) and "error" in out), out
    return out


async def _read_on(first: str, cursor: str | None) -> str:
    """A text read whole from its first window and the cursor beside it."""
    pieces = [first]
    while cursor is not None:
        got = await _call("read_text", cursor=cursor)
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        pieces.append(got["text"])
        cursor = got.get("text_cursor")
    return "".join(pieces)


async def _task(description: str, title: str = "lungo") -> dict[str, Any]:
    return await _call("create_task", title=title, description=description)


async def _contract(task_id: str) -> None:
    """What a model needs before it takes a task a model wrote."""
    await _call(
        "task_contract_set",
        task_id=task_id,
        assertions=[{"number": 1, "kind": "judgment", "statement": "Fatto."}],
        sections={},
    )


def _window_days() -> dict[str, str]:
    now = dt.datetime.now(dt.UTC)
    return {
        "start_from": (now - dt.timedelta(days=1)).isoformat(),
        "start_to": (now + dt.timedelta(days=1)).isoformat(),
    }


async def test_get_task_answers_a_head_and_reads_on_to_the_whole() -> None:
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        got = await _call("get_task", task_id=task["id"])
        assert _size(got) <= 1_200 + _ENVELOPE, _size(got)
        assert got["description_truncated"] is True
        assert got["description_bytes"] == len(body.encode())
        assert await _read_on(got["description"], got["description_cursor"]) == body


async def test_get_task_full_description_is_a_window_and_reads_on() -> None:
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        got = await _call("get_task", task_id=task["id"], full_description=True)
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        assert await _read_on(got["description"], got["description_cursor"]) == body


async def test_task_pull_delivers_the_brief_in_windows() -> None:
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        await _contract(task["id"])
        worker = await _call("worker_open", label="pull")
        got = await _call("task_pull", state_id=task["state_id"], worker_id=worker["worker_id"])
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        brief = got["task"]
        assert brief["description_bytes"] == len(body.encode())
        assert await _read_on(brief["description"], brief["description_cursor"]) == body


async def test_work_digest_holds_a_huge_task_to_the_budget_and_loses_nothing() -> None:
    """A task with a 124 kB description and three comments as long: past
    one page, so it goes on over pages, each within the budget, and its
    description and every comment read on whole."""
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        comments = [_lines(124_000, f"commento {i}") for i in range(3)]
        for c in comments:
            await _call("add_comment", task_id=task["id"], body=c)
        events: list[dict[str, Any]] = []
        cursor = None
        while True:
            got = await _call(
                "work_digest", **_window_days(), **({"cursor": cursor} if cursor else {})
            )
            assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
            (row,) = got["tasks"]
            if not row.get("events_from"):
                desc = await _read_on(row.get("description", ""), row.get("description_cursor"))
                assert desc == body
            events += row["events"]
            cursor = got.get("next_cursor")
            if cursor is None:
                break
        texts = [e for e in events if e["kind"] == "comment"]
        read = [await _read_on(e.get("text", ""), e.get("text_cursor")) for e in texts]
        assert read == comments


async def test_work_digest_holds_many_short_descriptions_to_one_budget() -> None:
    """Twelve descriptions of 3 kB each: none over the budget alone, 36 kB
    together. They come on pages within the budget, every task on exactly
    one, its description whole: rows that fit a page are not cut to share
    one answer, they are paged by what they cost. On d7a7bb0a the one page
    carried all twelve, the later descriptions cut to share it."""
    async with _agent():
        bodies = {}
        for i in range(12):
            body = _lines(3_000, f"compito {i}")
            bodies[(await _task(body, title=f"compito {i}"))["id"]] = body
        rows: list[dict[str, Any]] = []
        cursor = None
        while True:
            got = await _call(
                "work_digest", **_window_days(), **({"cursor": cursor} if cursor else {})
            )
            assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
            rows += got["tasks"]
            cursor = got.get("next_cursor")
            if cursor is None:
                break
        assert sorted(r["task_id"] for r in rows) == sorted(bodies)
        for r in rows:
            assert "description_truncated" not in r
            assert r["description"] == bodies[r["task_id"]]


async def test_list_comments_shares_the_budget_and_each_comment_reads_on() -> None:
    async with _agent():
        task = await _task("breve")
        comments = [_lines(20_000, f"diario {i}") for i in range(3)]
        for c in comments:
            await _call("add_comment", task_id=task["id"], body=c)
        rows: list[dict[str, Any]] = []
        cursor = None
        while True:
            got = await _call(
                "list_comments", task_id=task["id"], **({"cursor": cursor} if cursor else {})
            )
            assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
            rows += got["items"]
            cursor = got.get("next_cursor")
            if cursor is None:
                break
        assert [await _read_on(r["body"], r.get("body_cursor")) for r in rows] == comments


@pytest.fixture
def _echo_llm() -> Iterator[None]:
    """The reply a conversation appends is the user's turn echoed back, so
    the transcript holds two long turns that share one budget."""
    set_llm_override(lambda: FakeLLM())
    try:
        yield
    finally:
        set_llm_override(None)


async def test_a_turn_and_a_memo_read_on_the_same_way(_echo_llm: None) -> None:
    from mycelium_mcp.server import grant_credits, upsert_rate_card

    async with _agent() as (person, org):
        await grant_credits(token=person, org_id=org, amount=100.0)
        await upsert_rate_card(
            token=person,
            org_id=org,
            model_id="fake-llm",
            provider="local",
            credits_per_input=0.000001,
            credits_per_output=0.000001,
        )
        content = _lines(60_000, "messaggio")
        session = await _call("start_conversation_session", title="lunga")
        await _call("append_message", note_id=session["id"], content=content, operation_id="op-1")
        turns = await _call("list_turns", note_id=session["id"])
        assert _size(turns) <= BUDGET + _ENVELOPE * 2, _size(turns)
        mine = next(t for t in turns["items"] if t["content"] and content.startswith(t["content"]))
        assert await _read_on(mine["content"], mine.get("content_cursor")) == content

        memo = _lines(60_000, "memo")
        task = await _task("breve")
        entry = await _call(
            "add_time_entry",
            task_id=task["id"],
            started_at=(dt.datetime.now(dt.UTC) - dt.timedelta(hours=1)).isoformat(),
            duration_seconds=600,
            memo=memo,
        )
        got = await _call("get_time_entry", entry_id=entry["id"])
        assert _size(got) <= BUDGET + _ENVELOPE, _size(got)
        assert await _read_on(got["memo"], got.get("memo_cursor")) == memo


async def test_a_cursor_read_after_an_edit_is_stale_not_spliced() -> None:
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        got = await _call("get_task", task_id=task["id"])
        edited = await _call(
            "update_task",
            task_id=task["id"],
            expected_version=got["version"],
            description=body + "una riga in più\n",
        )
        stale = await execute_tool(
            name="read_text", arguments={"cursor": got["description_cursor"]}
        )
    assert stale["error"]["code"] == "concurrency.stale_version", stale
    assert stale["error"]["params"]["current_version"] == edited["version"]


async def test_a_cursor_naming_another_workspace_text_reads_as_absent() -> None:
    """A cursor is not a capability: it names a text, and the read is the
    caller's own read of it, so another workspace's text is not found."""
    body = _lines(30_000)
    async with _agent():
        theirs = await _call("get_task", task_id=(await _task(body))["id"])
    async with _agent():
        got = await execute_tool(
            name="read_text", arguments={"cursor": theirs["description_cursor"]}
        )
    assert got["error"]["code"].endswith("not_found"), got


async def test_read_text_holds_a_caller_budget_to_the_ceiling() -> None:
    body = _lines(124_000)
    async with _agent():
        task = await _task(body)
        cursor = (await _call("get_task", task_id=task["id"]))["description_cursor"]
        greedy = await _call("read_text", cursor=cursor, max_bytes=10**9)
        assert greedy["max_bytes"] == BUDGET
        assert len(greedy["text"].encode()) <= BUDGET
        assert _size(greedy) <= BUDGET + _ENVELOPE
        small = await _call("read_text", cursor=cursor, max_bytes=500)
        assert 0 < len(small["text"].encode()) <= 500
        refused = await execute_tool(name="read_text", arguments={"cursor": cursor, "max_bytes": 0})
    assert refused["error"]["code"] == "operation.invalid_argument", refused


# --------------------------------------------------------------------------
# Seen failing
# --------------------------------------------------------------------------
#
# Against the sources of 8d8d3452 (the defect), 2026-12-08, the ten tests
# through the gateway all failed (the renderer's tests import what did not
# exist then): get_task with full_description, task_pull and work_digest on
# size (128,629, 129,046 and 513,059 bytes against 28,000), get_task's head
# on a missing cursor, and every test that reads on with "unknown tool:
# read_text".
#
# Seventeen mutants of the fix, each run against this module and
# test_read_budget.py and reverted, all killed: a fresh budget per text; a
# budget never spent; no K_bytes; no cursor; a caller's budget not held to
# the ceiling; a zero budget accepted; the registry not rendering; a Long not
# recognised; no digest check; no address check; code fences ignored; a
# character cut in two (decode with replace); a comment cursor asking the
# task scope; work_digest's comments unmarked; get_task's head ignored;
# read_text ignoring max_bytes; a comment read on from the task.
#
# Not covered by a test: notes.get_turn refusing a turn of a note that is
# not effective (the gate is list_turns', copied, and no mutant was run).


async def test_a_revision_reads_on_from_its_snapshot() -> None:
    """The description a task had before an edit, read whole through the
    cursor beside it in the snapshot."""
    before = _lines(60_000)
    async with _agent():
        task = await _task(before)
        await _call(
            "update_task",
            task_id=task["id"],
            expected_version=task["version"],
            description="breve",
        )
        rows = await _call("list_task_revisions", task_id=task["id"])
        (old,) = [r for r in rows if "description_cursor" in r["snapshot"]]
        one = await _call("get_task_revision", task_id=task["id"], revision_id=old["id"])
        snap = one["snapshot"]
        assert _size(one) <= BUDGET + _ENVELOPE
        assert await _read_on(snap["description"], snap["description_cursor"]) == before
        kind, ref, *rest = decode_cursor(snap["description_cursor"])
        elsewhere = encode_cursor([kind, ref.replace("/description", "/nothing"), *rest])
        lost = await execute_tool(name="read_text", arguments={"cursor": elsewhere})
        assert lost["error"]["code"] == "revision.not_found", lost
