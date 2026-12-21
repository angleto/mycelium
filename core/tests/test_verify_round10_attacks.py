"""Tenth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and ran none of the
nine earlier verifications. Each test states what the task, its ADR or the
ninth correction claims, and fails when the delivery does not hold it. A
test that passes is an attack that found nothing.

The standard for "by SQL from the application's role" is the one the eighth
and ninth corrections adopted (the runtime's flag and its delete, a
person's decision and its revocation): a write from a session the server
armed as a model, whatever door issues it, is refused by the database.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from test_escalation import asking  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    SENT_BACK,
    _close,
    _decide,
    _embedder,
    _in_station_checked_by,
    _org,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task import Task
from mycelium_core.operations import OpCtx
from mycelium_core.operations import escalation as escalation_ops
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import person_decisions as decisions_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _listed(o: object, task_id: uuid.UUID) -> bool:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = await escalations_svc.waiting_for_a_person(
            s,
            org_id=o.org,  # type: ignore[attr-defined]
            actor_id=o.user,  # type: ignore[attr-defined]
        )
    return task_id in {t.id for t, _, _ in rows}


# ----- 1. the evidence of the round is not a model's to erase -----------------


async def test_an_author_cannot_erase_its_authorship_and_close_its_own_work(
    _embedder: None,
) -> None:
    """b871a510: "un autore non chiude il proprio lavoro". The round's
    authorship is read from three rows: the handoff column, the leases and
    the moves. From the author's own session the application role clears
    the first and deletes the other two (task_leases and task_moves are
    granted DELETE to mycelium_app, and no trigger judges it), then the
    author takes the task back and closes it."""
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.work_and_hand_off(task_id, author)
    erased = True
    try:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(
                text("UPDATE tasks SET handed_over_by_worker_id = NULL WHERE id = :t"),
                {"t": task_id},
            )
            await s.execute(text("DELETE FROM task_leases WHERE task_id = :t"), {"t": task_id})
            await s.execute(text("DELETE FROM task_moves WHERE task_id = :t"), {"t": task_id})
    except DBAPIError:
        erased = False
    if not erased:
        return
    await o.take(AGENT, task_id, author)
    closed = True
    try:
        await _close(o, task_id, "closed", author)
    except (ConflictError, DomainError):
        closed = False
    assert not closed, "the author erased the record of its round and closed its own work"


async def test_a_model_does_not_take_a_persons_round_off_the_view_by_its_moves(
    _embedder: None,
) -> None:
    """f17b0650 / ADR-0104: a round only a person closes stays on the view
    in every state that does not close the work, and the ninth correction
    says no model's write takes it off. The view is derived from task_moves,
    which a model's session may DELETE."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    assert await _listed(o, task_id)
    try:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(text("DELETE FROM task_moves WHERE task_id = :t"), {"t": task_id})
    except DBAPIError:
        return
    assert await _listed(o, task_id), "a model deleted the moves and the round left the view"


_ENDS = {
    "resolve": "UPDATE task_escalations SET resolved_at = now(), "
    "resolved_by_identity_id = raised_by_identity_id WHERE task_id = :t",
    # The escalation's words are its request's since migration 0097, and an
    # answer to the request closes the escalation: the same door, one table over.
    "answer": "UPDATE decision_requests SET state = 'answered', answered_via = 'other', "
    "answer_text = 'ok', channel = 'person_session', answered_at = now(), "
    "answered_by_identity_id = (SELECT raised_by_identity_id FROM task_escalations "
    "WHERE task_id = :t) "
    "WHERE escalation_id IN (SELECT id FROM task_escalations WHERE task_id = :t)",
    "delete": "DELETE FROM task_escalations WHERE task_id = :t",
}


@pytest.mark.parametrize("how", list(_ENDS))
async def test_a_model_does_not_end_its_own_escalation(_embedder: None, how: str) -> None:
    """f17b0650: "Uscita solo per decisione della persona"; ADR-0104 puts the
    wait in the database so it holds for every door. The wait is the open
    escalation row, and task_escalations is granted UPDATE and DELETE to the
    application with no trigger: from a model's session the row is resolved
    or deleted, and the model moves the task again."""
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.spec,
            request=asking("the acceptance contradicts itself"),
            worker_id=checker,
        )
    stmt = _ENDS[how]
    try:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            ended = (await s.execute(text(stmt), {"t": task_id})).rowcount
    except DBAPIError:
        return
    assert ended == 1
    moved = True
    try:
        # The escalation ended the checker's possession: it takes the task
        # again, which a waiting task refuses, and moves it.
        await o.take(AGENT, task_id, checker)
        await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    except (ConflictError, DomainError):
        moved = False
    assert not moved, f"a model {how}d its escalation and moved the waiting task"


# ----- 2. a decision of its round, revocable ----------------------------------


async def test_a_reopen_racing_a_decision_does_not_hand_it_the_new_round(
    _embedder: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """ADR-0102: "A decision is about the round each task was in when the
    person decided". The service reads the round, then the trigger reads it
    again and overrides whatever the insert names. A reopen that commits in
    between moves the decision onto the new round, the work the person had
    not seen when deciding, and a model then drops that work citing it. A
    decision whose round changed under it should be refused, not moved."""
    from mycelium_core.services import person_decisions as pd_mod

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    real = pd_mod.workers_svc.caller_identity

    done: list[bool] = []

    async def reopen_then(*a: object, **k: object) -> object:
        if not done:
            done.append(True)
            monkeypatch.setattr(pd_mod.workers_svc, "caller_identity", real)
            await o.move(PERSON, task_id, "working")  # another transaction, committed
        return await real(*a, **k)  # type: ignore[arg-type]

    monkeypatch.setattr(pd_mod.workers_svc, "caller_identity", reopen_then)
    refused = False
    try:
        decision = await _decide(o, PERSON, [task_id])
    except (DomainError, ConflictError, DBAPIError):
        refused = True
    monkeypatch.setattr(pd_mod.workers_svc, "caller_identity", real)
    if refused:
        return
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        recorded, now = (
            await s.execute(
                text(
                    "SELECT d.work_round, t.work_round FROM person_decision_tasks d "
                    "JOIN tasks t ON t.id = d.task_id WHERE d.decision_id = :d"
                ),
                {"d": decision},
            )
        ).one()
    assert recorded == 0, f"decided while the task was in round 0, recorded {recorded}, now {now}"


async def test_a_revocation_racing_a_close_leaves_one_order(_embedder: None) -> None:
    """A person revokes the decision while a checker closes citing it. Either
    the close happened first (closed, decision revoked after) or the
    revocation did (close refused). Measured: the close does not wait for
    the revocation's row lock, so if the close commits after the revocation
    it must have been refused."""
    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    decision = await _decide(o, PERSON, [task_id])
    revoked = asyncio.Event()

    async def revoke() -> None:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await decisions_svc.revoke(s, org_id=o.org, actor_id=o.user, decision_id=decision)
            revoked.set()
            # Hold the revocation open while the close runs.
            await asyncio.sleep(1.5)
        # committed here

    async def close() -> str:
        await revoked.wait()
        try:
            await _close(o, task_id, "wontfix", checker, decision_id=decision)
            return "closed"
        except (ConflictError, DomainError) as exc:
            return f"refused {getattr(exc, 'params', '')}"

    _, outcome = await asyncio.wait_for(asyncio.gather(revoke(), close()), timeout=30)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        state = (await s.execute(select(Task.state_id).where(Task.id == task_id))).scalar_one()
        revoked_at = (
            await s.execute(
                text("SELECT revoked_at FROM person_decisions WHERE id = :d"), {"d": decision}
            )
        ).scalar_one()
    assert revoked_at is not None
    # Either order is coherent: closed with a decision revoked afterwards, or
    # refused because it was revoked first. What is not coherent is a task
    # left in neither state.
    if outcome == "closed":
        assert state == o.states["wontfix"]
    else:
        assert state == o.states["checking"], outcome


# ----- 3. the view, a page at a time, with ties ---------------------------------


async def test_the_view_pages_tasks_created_in_one_transaction(_embedder: None) -> None:
    """Tasks written in one transaction share created_at (now() is the
    transaction's): the keyset must still list each exactly once."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ids = [
            (await tasks_svc.create_task(s, org_id=o.org, actor_id=o.user, title=f"t{i}")).id
            for i in range(5)
        ]
        for t in ids:
            await escalations_svc.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=t,
                reason=EscalationReason.scope,
                request=asking("split it"),
            )
    seen: list[uuid.UUID] = []
    cursor: str | None = None
    for _ in range(10):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            got = await escalation_ops.waiting_for_person(
                OpCtx(session=s, org_id=o.org, actor_id=o.user),
                escalation_ops.WaitingIn(limit=2, cursor=cursor),
            )
        assert got.total == 5
        seen += [t.task_id for t in got.tasks]
        if got.next_cursor is None:
            break
        cursor = got.next_cursor
    assert sorted(seen) == sorted(ids) and len(seen) == 5


# ----- 4. optimistic_update keeps the instance the session holds true ------------


async def test_the_task_the_session_holds_reads_what_the_write_set(_embedder: None) -> None:
    """concurrency.optimistic_update no longer lets the ORM synchronise the
    held instance; it copies back the columns named in ``values``. A column
    the write sets without naming it (``updated_at``, onupdate) must not be
    left stale on the instance the session goes on reading."""
    o = await _org()
    task_id = await o.task()
    await asyncio.sleep(0.05)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        held = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        before = held.updated_at
        await tasks_svc.update_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=held.version,
            values={"title": "renamed"},
        )
        again = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
        in_db = (
            await s.execute(text("SELECT updated_at FROM tasks WHERE id = :t"), {"t": task_id})
        ).scalar_one()
        assert again.title == "renamed"
        assert again.updated_at == in_db, (before, again.updated_at, in_db)


async def test_the_assistant_the_patch_route_returns_carries_its_new_updated_at(
    _embedder: None,
) -> None:
    """PATCH /ai-assistants/{id} (routers/ai_assistants.patch_assistant)
    calls update_assistant, then get_assistant in the same session, and
    answers with ``updated_at`` from the instance the session holds. The
    answer must be the row's, as it was before the ninth correction."""
    from mycelium_core.services import ai_assistants

    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        made = await ai_assistants.create_assistant(
            s, org_id=o.org, actor_id=o.user, label="bot", scope=["tasks:read"]
        )
        aid = made.assistant.id
    await asyncio.sleep(0.05)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        held = await ai_assistants.get_assistant(s, org_id=o.org, user_id=o.user, assistant_id=aid)
        await ai_assistants.update_assistant(
            s,
            org_id=o.org,
            actor_id=o.user,
            assistant_id=aid,
            expected_version=held.version,
            label="renamed",
        )
        row = await ai_assistants.get_assistant(s, org_id=o.org, user_id=o.user, assistant_id=aid)
        in_db = (
            await s.execute(text("SELECT updated_at FROM ai_assistants WHERE id = :a"), {"a": aid})
        ).scalar_one()
        assert row.label == "renamed"
        assert row.updated_at == in_db, (row.updated_at, in_db)
