"""A call an executor repeats when it resumes a step applies once (task
3aa8edfe, P3 of ADR-0121; migration 0100, ``services/idempotency`` and
``mcp/step_key_arg``).

An executor killed in the middle of a step repeats, when it resumes, the
calls of that step. It names each with a key derived from the task, the
round, the step and the call's index, on any write tool, and the hub owes it:
one effect per key, the first answer to a repeat, a refusal for another
request under the same key, a refusal for a worker that no longer holds the
task (not the stored answer), a refusal for a key of a round that has closed,
and an end for the keys when their round closes.

Effects are counted in the database, not in the answers: an answer that
repeats an id says nothing about a twin it did not return.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import func, select, update
from test_verification_record import (  # type: ignore[import-not-found]
    PERSON,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import mcp_handoff, open_agent_worker, stdio_agent

from mycelium_core.db import tenant_session
from mycelium_core.errors import ConflictError, DomainError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.security import create_access_token
from mycelium_core.services import task_leases as leases_svc
from mycelium_mcp import server
from mycelium_mcp.worker_arg import _WORKER

__all__ = ["_embedder"]


class _Executor:
    """A model on stdio working a task of ``o`` under a lease, the way an
    executor does: a worker of its own, the task taken, step keys derived
    from the task's round."""

    def __init__(self, o: _Org, task_id: uuid.UUID, worker: uuid.UUID, token_id: Any) -> None:
        self.o, self.task_id, self.worker, self.token_id = o, task_id, worker, token_id

    def key(self, step: str, call: int, *, round_: int = 0, short: bool = False) -> str:
        task = str(self.task_id)[:8] if short else str(self.task_id)
        return f"task:{task}:round:{round_}:step:{step}:call:{call}"

    async def count(self, model: type, *where: object) -> int:
        async with self.o.session(PERSON) as s:  # type: ignore[attr-defined]
            stmt = select(func.count()).select_from(model).where(*where)
            return int((await s.execute(stmt)).scalar_one())

    async def keys(self) -> list[tuple[str, int]]:
        async with self.o.session(PERSON) as s:  # type: ignore[attr-defined]
            rows = await s.execute(
                select(ApiIdempotency.idempotency_key, ApiIdempotency.check_round).where(
                    ApiIdempotency.task_id == self.task_id
                )
            )
            return [(k, r) for k, r in rows.all()]

    async def version(self) -> int:
        return int(await self.o.version(self.task_id))


async def _executor(o: _Org | None = None) -> _Executor:
    o = o or await _org()
    raw = await stdio_agent(create_access_token(user_id=str(o.user)), o.org)
    assert raw
    worker = _WORKER.get()
    assert worker is not None
    principal = server._PRINCIPAL.get()
    assert principal is not None
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await server.task_lease_acquire(
        token="", org_id="", task_id=str(task_id), worker_id=str(worker)
    )
    return _Executor(o, task_id, worker, principal[2])


async def _lose(e: _Executor) -> None:
    """The holder falls silent for its TTL: the deadline passes and the
    sweep ends the lease as ``expired`` (as in ``test_lease_lost_writes``)."""
    async with e.o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == e.task_id, TaskLease.released_at.is_(None))
            .values(expires_at=func.now() - dt.timedelta(seconds=1))
        )
    async with tenant_session(str(e.o.org), str(e.o.user), actor_kind="system") as s:
        await leases_svc.sweep_expired(s)


# ----- one effect per key, on every kind of write -------------------------

# (call with a key, how many effects it left): a create, an update, a child
# row of the task, a memory, a note, and a create through a tool that also
# takes a client's key.
Write = Callable[[_Executor, str], Awaitable[Any]]
Effects = Callable[[_Executor], Awaitable[int]]


async def _comment(e: _Executor, key: str) -> Any:
    return await server.add_comment(
        token="", org_id="", task_id=str(e.task_id), body="step 3 done", idempotency_key=key
    )


async def _comments(e: _Executor) -> int:
    return await e.count(
        Annotation, Annotation.task_id == e.task_id, Annotation.body == "step 3 done"
    )


async def _checklist(e: _Executor, key: str) -> Any:
    return await server.add_checklist_item(
        token="", org_id="", task_id=str(e.task_id), text="one more", idempotency_key=key
    )


async def _items(e: _Executor) -> int:
    return await e.count(TaskChecklistItem, TaskChecklistItem.task_id == e.task_id)


_FIRST_VERSION: dict[uuid.UUID, int] = {}


async def _describe(e: _Executor, key: str) -> Any:
    # The version the step read before its first attempt: a repeat sends the
    # same request, which without a key fails on the version it moved.
    version = _FIRST_VERSION.setdefault(e.task_id, await e.version())
    return await server.update_task(
        token="",
        org_id="",
        task_id=str(e.task_id),
        expected_version=version,
        description="rewritten by step 3",
        idempotency_key=key,
    )


async def _describes(e: _Executor) -> int:
    return await e.version() - _FIRST_VERSION[e.task_id]


async def _remember(e: _Executor, key: str) -> Any:
    return await server.memory_write(
        token="",
        org_id="",
        text=f"lesson of {e.task_id}",
        operation_id="op-step-3",
        namespace="agent",
        idempotency_key=key,
    )


async def _memories(e: _Executor) -> int:
    return await e.count(MemoryBlob, MemoryBlob.text == f"lesson of {e.task_id}")


async def _note(e: _Executor, key: str) -> Any:
    return await server.create_note(
        token="", org_id="", kind=NoteKind.text, text=f"work note {e.task_id}", idempotency_key=key
    )


async def _notes(e: _Executor) -> int:
    return await e.count(Note, _note_of(e))


def _note_of(e: _Executor) -> Any:
    from mycelium_core.models.note_part import NotePart

    return Note.id.in_(select(NotePart.note_id).where(NotePart.body == f"work note {e.task_id}"))


async def _subtask(e: _Executor, key: str) -> Any:
    return await server.create_task(
        token="",
        org_id="",
        title=f"child of {e.task_id}",
        idempotency_key=key,
    )


async def _subtasks(e: _Executor) -> int:
    return await e.count(Task, Task.title == f"child of {e.task_id}")


WRITES: dict[str, tuple[Write, Effects]] = {
    "comment": (_comment, _comments),
    "checklist": (_checklist, _items),
    "update": (_describe, _describes),
    "memory": (_remember, _memories),
    "note": (_note, _notes),
    "create_task": (_subtask, _subtasks),
}


@pytest.mark.parametrize("name", sorted(WRITES))
async def test_a_repeated_call_applies_once_and_answers_the_first_answer(
    _embedder: None, name: str
) -> None:
    write, effects = WRITES[name]
    e = await _executor()
    key = e.key("s3", 0)
    first = await write(e, key)
    again = await write(e, key)
    assert again == first
    assert await effects(e) == 1
    assert await e.keys() == [(key, 0)]


async def test_another_request_under_the_same_key_is_refused(_embedder: None) -> None:
    e = await _executor()
    key = e.key("s3", 0)
    await _comment(e, key)
    with pytest.raises(UnprocessableError) as exc:
        await server.add_comment(
            token="", org_id="", task_id=str(e.task_id), body="another body", idempotency_key=key
        )
    assert exc.value.code == MessageCode.IDEMPOTENCY_BODY_MISMATCH
    # The same key on another tool is the same call with another body.
    with pytest.raises(UnprocessableError) as exc:
        await _checklist(e, key)
    assert exc.value.code == MessageCode.IDEMPOTENCY_BODY_MISMATCH
    assert await _comments(e) == 1 and await _items(e) == 0


async def test_two_calls_of_a_step_are_two_effects(_embedder: None) -> None:
    e = await _executor()
    await _comment(e, e.key("s3", 0))
    await _comment(e, e.key("s3", 1))
    await _comment(e, e.key("s4", 0))
    assert await _comments(e) == 3


async def test_the_short_and_the_full_task_id_are_one_key(_embedder: None) -> None:
    e = await _executor()
    first = await _comment(e, e.key("s3", 0, short=True))
    again = await _comment(e, e.key("s3", 0))
    assert again == first and await _comments(e) == 1
    assert await e.keys() == [(e.key("s3", 0), 0)]


# ----- possession: the repeat of a worker that lost the task --------------


async def test_a_repeat_by_a_worker_that_lost_the_task_is_refused(_embedder: None) -> None:
    """Idempotency.sym, ``LOST_KEYED_REFUSED``. Seen failing on 2026-12-16
    with the call of ``task_write_refuse_lost`` taken out of ``claim_step``
    (the lost worker was answered the stored answer)."""
    e = await _executor()
    key = e.key("s3", 0)
    await _comment(e, key)
    await _lose(e)
    other = await open_agent_worker(e.o.org, e.o.user, e.token_id)
    await server.task_lease_acquire(
        token="", org_id="", task_id=str(e.task_id), worker_id=str(other)
    )
    with pytest.raises(ConflictError) as exc:
        await _comment(e, key)
    assert exc.value.code == MessageCode.LEASE_FENCE_STALE
    # A first call of a new step from the same worker is refused as well: a
    # step key is a write under the lease, whatever the tool writes on.
    with pytest.raises(ConflictError) as exc:
        await _remember(e, e.key("s4", 0))
    assert exc.value.code == MessageCode.LEASE_FENCE_STALE
    assert await _comments(e) == 1 and await _memories(e) == 0


async def test_a_resumed_executor_is_answered_without_a_second_effect(_embedder: None) -> None:
    """The case the task exists for: the process dies mid-step, its lease
    lapses, a new process opens a new worker, takes the task again and
    repeats the step's calls.

    Idempotency.sym, ``ISTEP_KEEPS`` for a step of the lease
    (``IPOSSESS``): a lease ending and a new one taken leave the claims as
    they are. Seen failing on 2026-12-16 with a trigger, added to the test
    database and dropped after, deleting the task's claims when a lease row
    ends (the repeat applied a second effect)."""
    e = await _executor()
    key = e.key("s3", 0)
    first = await _comment(e, key)
    await _lose(e)
    resumed = await open_agent_worker(e.o.org, e.o.user, e.token_id)
    _WORKER.set(resumed)
    await server.task_lease_acquire(
        token="", org_id="", task_id=str(e.task_id), worker_id=str(resumed)
    )
    assert await _comment(e, key) == first
    assert await _comments(e) == 1


async def test_a_repeated_hand_in_is_answered_not_moved_again(_embedder: None) -> None:
    """The last call of a step is often the move into the checking station,
    which gives the lease back: its repeat is answered, not refused."""
    e = await _executor()
    await mcp_handoff(str(e.task_id))
    version = await e.version()
    key = e.key("hand-in", 0)
    call = dict(
        token="",
        org_id="",
        task_id=str(e.task_id),
        expected_version=version,
        state_id=str(e.o.states["checking"]),
        idempotency_key=key,
    )
    first = await server.set_task_state(**call)
    again = await server.set_task_state(**call)
    assert again == first
    assert await e.version() == version + 1


# ----- the round: a key ends when its round closes -------------------------


async def test_a_key_ends_with_the_round_after_its_own_and_cannot_be_applied_again(
    _embedder: None,
) -> None:
    """A key outlives the round it names by one round, answered and never
    applied, and then ends: Idempotency.sym, ``ISTEP_KEEPS`` for ``ICLOSE``,
    ``CLOSED_ROUND_KEYED_REFUSED`` and ``OLD_ROUND_KEYED_REFUSED``. Seen
    failing on 2026-12-16 with the round check of ``claim_step`` disabled
    (the key of the closed round was applied again), and, for the round it
    survives, against the trigger that deleted it with the round it names
    (``idempotency.round_closed`` instead of the first answer), and, for the
    claim put back two rounds on, with ``claim_step`` answering keys of two
    rounds back (the stored answer instead of the refusal)."""
    e = await _executor()
    key = e.key("s3", 0)
    first = await _comment(e, key)

    async def through_the_station() -> int:
        await mcp_handoff(str(e.task_id))
        await server.set_task_state(
            token="",
            org_id="",
            task_id=str(e.task_id),
            expected_version=await e.version(),
            state_id=str(e.o.states["checking"]),
        )
        # Sent back from the station: a new round, in the transaction of the
        # move.
        await e.o.move(PERSON, e.task_id, "working")
        async with e.o.session(PERSON) as s:  # type: ignore[attr-defined]
            q = select(Task.check_round).where(Task.id == e.task_id)
            rnd = int((await s.execute(q)).scalar_one())
        await server.task_lease_acquire(
            token="", org_id="", task_id=str(e.task_id), worker_id=str(e.worker)
        )
        return rnd

    assert await through_the_station() == 1
    assert await e.keys() == [(key, 0)]
    assert await _comment(e, key) == first
    assert await _comments(e) == 1
    table = ApiIdempotency.__table__
    async with e.o.session(PERSON) as s:  # type: ignore[attr-defined]
        q = select(table).where(table.c.task_id == e.task_id)
        row = dict((await s.execute(q)).mappings().one())
    assert await through_the_station() == 2
    assert await e.keys() == []
    with pytest.raises(UnprocessableError) as exc:
        await _comment(e, key)
    assert exc.value.code == MessageCode.IDEMPOTENCY_ROUND_CLOSED
    assert exc.value.params == {"key_round": "0", "task_round": "2"}
    # The window is claim_step's, not only the trigger's: the claim put back,
    # a key two rounds old is still refused, not answered.
    async with tenant_session(str(e.o.org), str(e.o.user), actor_kind="system") as s:
        await s.execute(table.insert().values(row))
    assert await e.keys() == [(key, 0)]
    with pytest.raises(UnprocessableError) as exc:
        await _comment(e, key)
    assert exc.value.code == MessageCode.IDEMPOTENCY_ROUND_CLOSED
    assert await _comments(e) == 1
    await _comment(e, e.key("s3", 0, round_=2))
    assert await _comments(e) == 2


async def test_a_writer_cannot_set_the_round(_embedder: None) -> None:
    """``check_round`` is the hub's: a write that sets it is ignored
    (``tasks_check_round``), so no writer can bring a closed round's keys
    back to life or end the current round's early. Seen failing on
    2026-12-16 with the trigger's ``NEW.check_round := OLD.check_round``
    taken out (the round became the value written)."""
    e = await _executor()
    async with tenant_session(str(e.o.org), str(e.o.user), actor_kind="system") as s:
        await s.execute(update(Task).where(Task.id == e.task_id).values(check_round=5))
    async with e.o.session(PERSON) as s:  # type: ignore[attr-defined]
        q = select(Task.check_round).where(Task.id == e.task_id)
        assert (await s.execute(q)).scalar_one() == 0


async def test_a_key_dies_with_its_task(_embedder: None) -> None:
    e = await _executor()
    await _comment(e, e.key("s3", 0))
    async with tenant_session(str(e.o.org), str(e.o.user), actor_kind="system") as s:
        await s.execute(Task.__table__.delete().where(Task.id == e.task_id))
    async with e.o.session(PERSON) as s:  # type: ignore[attr-defined]
        n = await s.execute(
            select(func.count())
            .select_from(ApiIdempotency)
            .where(ApiIdempotency.task_id == e.task_id)
        )
        assert n.scalar_one() == 0


# ----- what the key is ----------------------------------------------------


@pytest.mark.parametrize(
    "key",
    [
        "task:not-an-id:round:0:step:s:call:0",
        "task:{t}:round:-1:step:s:call:0",
        "task:{t}:round:0:step::call:0",
        "task:{t}:round:0:step:a b:call:0",
        "task:{t}:round:0:step:s:call:01",
        "task:{t}:round:0:step:s",
    ],
)
async def test_a_malformed_step_key_is_refused_not_taken_for_a_free_one(
    _embedder: None, key: str
) -> None:
    e = await _executor()
    with pytest.raises(UnprocessableError) as exc:
        await _comment(e, key.format(t=e.task_id))
    assert exc.value.code == MessageCode.IDEMPOTENCY_STEP_KEY_INVALID
    assert await _comments(e) == 0


async def test_a_free_key_on_a_write_that_takes_step_keys_only_is_refused(
    _embedder: None,
) -> None:
    e = await _executor()
    with pytest.raises(UnprocessableError) as exc:
        await _checklist(e, uuid.uuid4().hex)
    assert exc.value.code == MessageCode.IDEMPOTENCY_KEY_NOT_STEP
    assert await _items(e) == 0


async def test_a_free_key_keeps_its_meaning_on_a_create(_embedder: None) -> None:
    e = await _executor()
    key = uuid.uuid4().hex
    first = await _comment(e, key)
    assert await _comment(e, key) == first
    assert await _comments(e) == 1 and await e.keys() == []


async def test_a_refused_write_leaves_no_claim(_embedder: None) -> None:
    """A refusal is not an effect: the claim rolls back with the write, and
    the repeat is refused again instead of answered with nothing."""
    e = await _executor()
    key = e.key("s3", 0)
    stale = await e.version() + 5
    for _ in range(2):
        with pytest.raises(DomainError):
            await server.update_task(
                token="",
                org_id="",
                task_id=str(e.task_id),
                expected_version=stale,
                description="x",
                idempotency_key=key,
            )
    assert await e.keys() == []


async def test_concurrent_repeats_apply_once(_embedder: None) -> None:
    """Idempotency.sym, ``ISTEP_KEEPS`` for ``IAPPLY`` and ``AT_MOST_ONCE``,
    and the slice's assumption that a keyed write is atomic. Seen failing on
    2026-12-16 with ``uq_api_idempotency_step_claim`` dropped from the test
    database and the claim's ``ON CONFLICT`` left without a target (four
    claims, four comments)."""
    e = await _executor()
    key = e.key("s3", 0)
    results = await asyncio.gather(*(_comment(e, key) for _ in range(4)), return_exceptions=True)
    answers = [r for r in results if not isinstance(r, BaseException)]
    refused = [r for r in results if isinstance(r, BaseException)]
    assert answers and all(a == answers[0] for a in answers)
    assert all(
        isinstance(r, ConflictError) and r.code == MessageCode.IDEMPOTENCY_IN_PROGRESS
        for r in refused
    )
    assert await _comments(e) == 1


async def test_every_write_tool_takes_the_key_and_no_read_does() -> None:
    from mycelium_mcp.worker_arg import writes

    tools = server.mcp._tool_manager._tools
    missing = sorted(
        n
        for n, t in tools.items()
        if writes(n, t.annotations) and "idempotency_key" not in t.parameters["properties"]
    )
    reads = sorted(
        n
        for n, t in tools.items()
        if not writes(n, t.annotations) and "idempotency_key" in t.parameters["properties"]
    )
    assert missing == [] and reads == []
