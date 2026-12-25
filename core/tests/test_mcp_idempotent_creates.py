"""A create an agent retries is one object, on the MCP surface (task 35f3f3a9).

An agent whose call timed out cannot tell a create that never arrived from one
whose answer was lost. Before this task the MCP ``create_task``,
``create_note``, ``add_comment`` and ``memory_write`` took no key, so the only
retry an agent had filed a second object; ``memory_write``'s ``operation_id``
looked like a key and was not one (it names the metered operation, and two
writes under one ``operation_id`` were two blobs).

Each test asserts what a retry is owed: the same key and the same arguments
answer with the FIRST object and leave one row; the same key with different
arguments is refused rather than answered with somebody else's result; and no
key keeps the ordinary behaviour. Counted in the database, not in the replies,
because a reply that repeats an id says nothing about a twin it did not return.

Observed on 2.6 at c25732d6, before the change, with this file: 10 of the
then 12 tests failed, every one on ``unexpected keyword argument
'idempotency_key'``; the two that passed are the unkeyed baseline and
``test_one_operation_id_is_not_one_write``, which is the measurement the task's
comment of 15 December asked for: two writes under one ``operation_id`` were
two blobs.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import func, select
from tests_helpers import stdio_agent

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import UnprocessableError
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.task import Task
from mycelium_core.services.auth import signup
from mycelium_mcp.server import add_comment, create_note, create_task, memory_write


async def _agent(name: str) -> tuple[str, str]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name=name,
        )
    assert r.token is not None
    await stdio_agent(r.token, r.org_id)
    _OWNER[str(r.org_id)] = str(r.user_id)
    return r.token, str(r.org_id)


_OWNER: dict[str, str] = {}


async def _count(org: str, model: type, *where: object) -> int:
    """Rows as the workspace's owner sees them: the tables are under RLS,
    so a session with no tenant would count nothing and pass every test."""
    async with tenant_session(org, _OWNER[org]) as s:
        stmt = select(func.count()).select_from(model).where(*where)
        return int((await s.execute(stmt)).scalar_one())


async def test_a_retried_create_task_is_one_task() -> None:
    token, org = await _agent("idem-task")
    key = uuid.uuid4().hex
    title = f"retried {key}"
    first = await create_task(token=token, org_id=org, title=title, idempotency_key=key)
    again = await create_task(token=token, org_id=org, title=title, idempotency_key=key)
    assert again["id"] == first["id"]
    assert await _count(org, Task, Task.title == title) == 1


async def test_the_same_key_with_other_arguments_is_refused() -> None:
    token, org = await _agent("idem-clash")
    key = uuid.uuid4().hex
    await create_task(token=token, org_id=org, title=f"one {key}", idempotency_key=key)
    with pytest.raises(UnprocessableError) as exc:
        await create_task(token=token, org_id=org, title=f"two {key}", idempotency_key=key)
    assert exc.value.code == "idempotency.body_mismatch"
    assert await _count(org, Task, Task.title == f"two {key}") == 0


async def test_without_a_key_two_calls_are_two_tasks() -> None:
    token, org = await _agent("idem-none")
    title = f"unkeyed {uuid.uuid4().hex}"
    await create_task(token=token, org_id=org, title=title)
    await create_task(token=token, org_id=org, title=title)
    assert await _count(org, Task, Task.title == title) == 2


async def test_a_key_names_one_kind_of_create() -> None:
    """The claim is per operation: one key used for a task and then for a
    note is two creates, not a clash between them."""
    token, org = await _agent("idem-ops")
    key = uuid.uuid4().hex
    task = await create_task(token=token, org_id=org, title=f"t {key}", idempotency_key=key)
    note = await create_note(
        token=token, org_id=org, kind=NoteKind.text, text=f"n {key}", idempotency_key=key
    )
    assert task["id"] != note["id"]


async def test_a_retried_create_note_is_one_note() -> None:
    token, org = await _agent("idem-note")
    key = uuid.uuid4().hex
    title = f"note {key}"
    first = await create_note(
        token=token, org_id=org, kind=NoteKind.text, title=title, text="body", idempotency_key=key
    )
    again = await create_note(
        token=token, org_id=org, kind=NoteKind.text, title=title, text="body", idempotency_key=key
    )
    assert again["id"] == first["id"]
    assert await _count(org, Note, Note.title == title) == 1


async def test_a_retried_add_comment_is_one_entry() -> None:
    token, org = await _agent("idem-comment")
    task = await create_task(token=token, org_id=org, title="diary")
    key = uuid.uuid4().hex
    first = await add_comment(
        token=token, org_id=org, task_id=task["id"], body="measured", idempotency_key=key
    )
    again = await add_comment(
        token=token, org_id=org, task_id=task["id"], body="measured", idempotency_key=key
    )
    assert again == first
    assert await _count(org, Annotation, Annotation.task_id == uuid.UUID(task["id"])) == 1


async def test_a_comment_key_does_not_carry_to_another_task() -> None:
    """The task is part of the request: the same key and body on another
    task is a different comment, and is refused rather than answered with
    the first task's entry."""
    token, org = await _agent("idem-comment-2")
    a = await create_task(token=token, org_id=org, title="a")
    b = await create_task(token=token, org_id=org, title="b")
    key = uuid.uuid4().hex
    await add_comment(token=token, org_id=org, task_id=a["id"], body="x", idempotency_key=key)
    with pytest.raises(UnprocessableError):
        await add_comment(token=token, org_id=org, task_id=b["id"], body="x", idempotency_key=key)


async def test_a_retried_memory_write_is_one_blob() -> None:
    token, org = await _agent("idem-memory")
    key = uuid.uuid4().hex
    text = f"a fact worth keeping once {key}"
    first = await memory_write(
        token=token, org_id=org, text=text, operation_id=f"w-{key}", idempotency_key=key
    )
    # A retry that lost the first answer may mint a new operation_id too:
    # the key is what names the write.
    again = await memory_write(
        token=token, org_id=org, text=text, operation_id=f"w2-{key}", idempotency_key=key
    )
    assert again["id"] == first["id"]
    assert await _count(org, MemoryBlob, MemoryBlob.text == text) == 1


async def test_one_operation_id_is_not_one_write() -> None:
    """``operation_id`` names the metering, not the write: two calls under
    one id without a key are two blobs, which is the reading the tool's
    description gives and the reason the key exists."""
    token, org = await _agent("idem-opid")
    text = f"same operation id {uuid.uuid4().hex}"
    await memory_write(token=token, org_id=org, text=text, operation_id="w-shared")
    await memory_write(token=token, org_id=org, text=text, operation_id="w-shared")
    assert await _count(org, MemoryBlob, MemoryBlob.text == text) == 2


@pytest.mark.parametrize("key", ["", "   ", "k" * 256])
async def test_an_empty_or_overlong_key_is_refused(key: str) -> None:
    token, org = await _agent("idem-badkey")
    title = f"bad key {uuid.uuid4().hex}"
    with pytest.raises(UnprocessableError) as exc:
        await create_task(token=token, org_id=org, title=title, idempotency_key=key)
    assert exc.value.code == "idempotency.key_invalid"
    assert await _count(org, Task, Task.title == title) == 0


async def test_two_concurrent_sends_of_one_create_are_one_task() -> None:
    """The retry that matters most is the one sent while the first is still
    running. The second claim blocks on the unique index until the first
    commits, then replays it."""
    token, org = await _agent("idem-race")
    key = uuid.uuid4().hex
    title = f"raced {key}"
    a, b = await asyncio.gather(
        create_task(token=token, org_id=org, title=title, idempotency_key=key),
        create_task(token=token, org_id=org, title=title, idempotency_key=key),
    )
    assert a["id"] == b["id"]
    assert await _count(org, Task, Task.title == title) == 1
