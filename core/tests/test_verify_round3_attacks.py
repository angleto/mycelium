"""Third adversarial verification of tasks b871a510, 17559804 and f17b0650.

Written by a verifier that is not an author of the change and did not run the
two earlier verifications. Each test states what the task, or a correction
asked by an earlier verification, requires, and fails when the delivery does
not hold it. A test that passes is an attack that found nothing.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid

import pytest
from sqlalchemy import select
from test_escalation import _open, _waiting, resolve  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _decide,
    _embedder,
    _in_station_checked_by,
    _org,
    as_owner,
)
from test_verification_record import AGENT as REC_AGENT  # type: ignore[import-not-found]
from test_verification_record import PERSON as REC_PERSON
from test_verification_record import _org as _rec_org
from tests_helpers import contract_passed, leave_handoff

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import note_parts as note_parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import taxonomy as taxonomy_svc

__all__ = ["_embedder"]


# ----- b871a510: work without a worker, a person's CLI token ----------------


async def test_a_cli_token_that_worked_without_a_worker_is_an_author_after_reissue(
    _embedder: None,
) -> None:
    """Correction 1 of comments 9738737c and 7bce6ac0, on the variant the
    second correction left out: a person's CLI token, used by a model, does
    the work with no worker and hands it in; the token is revoked and a new
    one issued to the same person (what ``mycelium auth login`` does after a
    logout); the model opens a worker on the new token and closes its own
    work. On 5ed61229 this close was refused (no handoff by another worker).
    round_author keys a non-assistant token by the token itself, so the
    reissued credential is a stranger to the round."""
    o = await _org()
    task_id = await o.task()
    old_cli = {"actor_kind": "human_api", "actor_subject_id": str(uuid.uuid4())}
    new_cli = {"actor_kind": "human_api", "actor_subject_id": str(uuid.uuid4())}
    await o.move(PERSON, task_id, "working")
    # A model no longer takes nor holds a task with no worker
    # (task_leases._admit, Holder.holds): the workerless possession and its
    # hand-in are on record, planted as such.
    await o.handed_in_without_a_worker(old_cli, task_id)
    late = await o.worker("late", new_cli)
    await o.take(new_cli, task_id, late)
    with pytest.raises(ConflictError):
        await o.move(new_cli, task_id, "closed", late)


# ----- b871a510: a decision read from a note, concurrent edit ---------------


async def test_an_edit_the_person_could_not_see_does_not_make_a_decision(
    _embedder: None,
) -> None:
    """Correction 2 of comment 7bce6ac0: the note is read as it was when the
    person commented. An agent's transaction adds @victim to the note and
    stays open; the person comments "ok" in a transaction that cannot see
    the uncommitted part, and commits; the agent commits after. The
    revision is stamped with the agent's wall clock, before the comment's
    ``created_at`` (the person's transaction start), so the history says the
    person read a note naming the victim, which the person never could."""
    o = await _org()
    victim = await o.task()
    checker = await _in_station_checked_by(o, victim)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, text="plan: tidy the docs"
        )
        part = (await note_parts_svc.list_parts(s, org_id=o.org, note_id=note.id))[0]
    # Let the revision of the creation seal before the comment.
    await asyncio.sleep(0.05)

    agent_wrote = asyncio.Event()
    person_done = asyncio.Event()

    async def agent() -> None:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await note_parts_svc.create_part(
                s, org_id=o.org, actor_id=o.user, note_id=note.id, body=f"drop @{victim.hex[:8]}"
            )
            agent_wrote.set()
            await asyncio.wait_for(person_done.wait(), timeout=10)

    async def person() -> uuid.UUID:
        await agent_wrote.wait()
        await asyncio.sleep(0.05)
        try:
            async with o.session(PERSON) as s:  # type: ignore[attr-defined]
                return (
                    await annotations_svc.create_comment(
                        s,
                        org_id=o.org,
                        actor_id=o.user,
                        doc_kind="note_part",
                        doc_id=part.id,
                        body="ok",
                    )
                ).id
        finally:
            person_done.set()

    _, agreed = await asyncio.gather(agent(), person())
    with pytest.raises(DomainError):
        await _close(o, victim, "wontfix", checker, decision_id=agreed)
    # Rewritten for the decision as an act (eighth verification): what the
    # person agreed to, recorded as a decision, lists the tasks the person
    # chose; the agent's concurrent text adds none to it.
    other = await o.task()
    decided = await _decide(o, PERSON, [other], "ok")
    with pytest.raises(DomainError):
        await _close(o, victim, "wontfix", checker, decision_id=decided)


# ----- f17b0650: every door that deletes a waiting task ---------------------


async def test_a_model_cannot_purge_the_project_of_a_waiting_task(_embedder: None) -> None:
    """Correction 4 of comment af36069e: while the task waits, a model does
    not delete it. Purging its project (archive, then DELETE
    /projects/{id}, reachable by an agent token with ``delete:taxonomy`` or
    no scope) hard-deletes every task in it, the waiting one included, and
    its escalation with it.

    theory/Escalate.sym, ``ESC_STEP_KEEPS`` for a purge: observed failing on 2026-12-08 with the
    waiting_guard triggers disabled.
    """
    o = await _rec_org()
    task_id, _, _ = await _waiting(o)
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        p = await taxonomy_svc.create_project(
            s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8]
        )
        await tasks_svc.attach_tag(s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=p.id)
    assert await _open(o, task_id) is not None
    try:
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            tag = await taxonomy_svc.get_tag(s, org_id=o.org, tag_id=p.id)
            await taxonomy_svc.update_tag(
                s,
                org_id=o.org,
                actor_id=o.user,
                tag_id=p.id,
                expected_version=tag.version,
                status="archived",
            )
            await taxonomy_svc.purge_project(s, org_id=o.org, actor_id=o.user, tag_id=p.id)
    except (ConflictError, ForbiddenError, DomainError):
        pass
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        still = (await s.execute(select(Task.id).where(Task.id == task_id))).scalar_one_or_none()
    assert still is not None, "a model hard-deleted a task waiting for a person"


# ----- f17b0650: the budget at the take, by pull ----------------------------


async def _spent_and_resolved(o: object) -> tuple[uuid.UUID, uuid.UUID]:
    """A task in 'working' whose budget in seconds is spent, whose budget
    escalation a person resolved without raising the budget, nobody holding
    it."""
    task_id = await o.task()  # type: ignore[attr-defined]
    await o.move(REC_PERSON, task_id, "working")  # type: ignore[attr-defined]
    w = await o.worker("first")  # type: ignore[attr-defined]
    await o.take(task_id, w)  # type: ignore[attr-defined]
    # An hour held, planted: the application never moves a lease's start.
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.task_id == task_id)
        .values(acquired_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
    )
    async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
        from mycelium_core.models.task_lease import LeaseRelease

        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
        await leases_svc.release(
            s,
            org_id=o.org,  # type: ignore[attr-defined]
            actor_id=o.user,  # type: ignore[attr-defined]
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=w,
        )
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,  # type: ignore[attr-defined]
            actor_id=o.user,  # type: ignore[attr-defined]
            task_id=task_id,
            tokens=None,
            credits=None,
            seconds=60,
        )
    assert await _open(o, task_id) is not None  # type: ignore[arg-type]
    await resolve(o, task_id)  # type: ignore[arg-type]
    assert await _open(o, task_id) is None  # type: ignore[arg-type]
    return task_id, w


async def test_acquire_and_pull_agree_on_a_spent_budget(_embedder: None) -> None:
    """62a20098: "a take counts what the task has spent", and Escalate.sym
    models every take (MMOVE b) as reaching the budget. ``acquire`` refuses a
    model a task whose budget is spent; ``pull``, the take agents use, must
    not hand the same task out for a full lease period."""
    o = await _rec_org()
    task_id, _ = await _spent_and_resolved(o)
    second = await o.worker("second")
    # The refusal rolls its transaction back, as a REST or MCP call does.
    with pytest.raises(ConflictError):
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=second
            )
    assert await _open(o, task_id) is None
    third = await o.worker("third")
    pulled: uuid.UUID | None = None
    try:
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            task, _ = await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["working"],
                worker_id=third,
                ttl_seconds=86400,
            )
            pulled = task.id
    except (ConflictError, NotFoundError):
        pass
    assert pulled != task_id, "pull handed out a task acquire refuses for its spent budget"


# ----- b871a510: duplicates in a concurrent cycle ---------------------------


async def test_three_concurrent_checkers_cannot_close_a_cycle_of_duplicates(
    _embedder: None,
) -> None:
    """Correction 3 of comment 7bce6ac0, on a chain: A as a duplicate of B,
    B of C and C of A, in three concurrent transactions. The work must stay
    in at least one of them, and no transaction may end in a database error
    (a deadlock is not a refusal a client can read)."""
    o = await _org()
    a, b, c = await o.task(), await o.task(), await o.task()
    ca = await _in_station_checked_by(o, a)
    cb = await _in_station_checked_by(o, b)
    cc = await _in_station_checked_by(o, c)
    va, vb, vc = await o.version(a), await o.version(b), await o.version(c)
    read = [asyncio.Event(), asyncio.Event(), asyncio.Event()]

    async def close(
        i: int, task_id: uuid.UUID, version: int, worker: uuid.UUID, other: uuid.UUID
    ) -> str:
        try:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await tasks_svc.set_state(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    expected_version=version,
                    state_id=o.states["duplicate"],
                    worker_id=worker,
                    duplicate_of=other,
                    report=await contract_passed(s, task_id, o.states["duplicate"], None),
                )
                read[i].set()
                await asyncio.wait_for(
                    asyncio.gather(*(e.wait() for j, e in enumerate(read) if j != i)), timeout=3
                )
            return "closed"
        except (DomainError, ConflictError, TimeoutError) as exc:
            read[i].set()
            return type(exc).__name__

    r = await asyncio.gather(close(0, a, va, ca, b), close(1, b, vb, cb, c), close(2, c, vc, cc, a))
    assert r.count("closed") <= 2, r
