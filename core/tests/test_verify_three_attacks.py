"""Adversarial verification of tasks b871a510, 17559804 and f17b0650.

Written by the verifier, not by the authors of the change. Each test states
what the task asks and fails when the delivery does not hold it.
"""

from __future__ import annotations

import asyncio
import uuid

import pytest
from sqlalchemy import select
from test_escalation import _waiting  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _assistant_session,
    _close,
    _decide,
    _embedder,
    _in_station_checked_by,
    _live_token_session,
    _org,
)
from test_verification_record import AGENT as REC_AGENT  # type: ignore[import-not-found]
from test_verification_record import PERSON as REC_PERSON
from test_verification_record import _org as _rec_org
from tests_helpers import contract_passed

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task import Task
from mycelium_core.services import ai_assistants
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import note_parts as note_parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.taxonomy import create_project

__all__ = ["_embedder"]


# ----- b871a510 --------------------------------------------------------------


async def test_an_assistant_that_worked_without_a_worker_is_an_author_after_rotation(
    _embedder: None,
) -> None:
    """Correction 1 of comment 9738737c: the author of the round includes the
    credential (token OR identity) of a lease with no worker. An assistant's
    credential is its identity: its worker survives a rotation of the secret
    (``agent_workers.belongs_to``). The assistant does the work with no
    worker, hands it in, its secret is rotated, it opens a worker and closes
    its own work."""
    o = await _org()
    task_id = await o.task()
    bot, bot_id = await _assistant_session(o, "bot")
    await o.move(PERSON, task_id, "working")
    # A model no longer takes nor holds a task with no worker
    # (task_leases._admit, Holder.holds): the workerless possession and its
    # hand-in are on record, planted as such.
    await o.handed_in_without_a_worker(bot, task_id)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await ai_assistants.rotate_secret(s, org_id=o.org, actor_id=o.user, assistant_id=bot_id)
    rotated = await _live_token_session(o, bot_id)
    assert rotated != bot
    late = await o.worker("late", rotated)
    await o.take(rotated, task_id, late)
    with pytest.raises(ConflictError):
        await o.move(rotated, task_id, "closed", late)


async def test_a_note_edited_after_the_persons_comment_does_not_make_a_decision(
    _embedder: None,
) -> None:
    """Correction 2: a person's comment on a note whose body names the task.
    The person commented "agreed" on a note that named nothing; an agent then
    appends a part naming the task. The person never decided about it."""
    o = await _org()
    victim = await o.task()
    checker = await _in_station_checked_by(o, victim)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        note = await notes_svc.create_note(
            s, org_id=o.org, actor_id=o.user, kind=NoteKind.text, text="plan: tidy the docs"
        )
        part = (await note_parts_svc.list_parts(s, org_id=o.org, note_id=note.id))[0]
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        agreed = (
            await annotations_svc.create_comment(
                s, org_id=o.org, actor_id=o.user, doc_kind="note_part", doc_id=part.id, body="ok"
            )
        ).id
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await note_parts_svc.create_part(
            s, org_id=o.org, actor_id=o.user, note_id=note.id, body=f"also drop @{victim.hex[:8]}"
        )
    with pytest.raises(DomainError):
        await _close(o, victim, "wontfix", checker, decision_id=agreed)
    # Rewritten for the decision as an act (eighth verification): the person
    # agrees to a set of tasks; the agent can add none to it afterwards,
    # through the service or straight into the table.
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    other = await o.task()
    decided = await _decide(o, PERSON, [other], "ok")
    with pytest.raises(DBAPIError, match="written with it"):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(
                text(
                    "INSERT INTO person_decision_tasks (org_id, decision_id, task_id) "
                    "VALUES (:o, :d, :t)"
                ),
                {"o": o.org, "d": decided, "t": victim},
            )
    with pytest.raises(DomainError):
        await _close(o, victim, "wontfix", checker, decision_id=decided)


async def test_two_concurrent_checkers_cannot_close_two_tasks_as_each_others_duplicate(
    _embedder: None,
) -> None:
    """Correction 3: the original of a duplicate holds the work. Two checkers
    close A as a duplicate of B and B as a duplicate of A in two concurrent
    transactions; each reads the other still in the station."""
    o = await _org()
    a, b = await o.task(), await o.task()
    checker_a = await _in_station_checked_by(o, a)
    checker_b = await _in_station_checked_by(o, b)
    va, vb = await o.version(a), await o.version(b)
    ok_a, ok_b = asyncio.Event(), asyncio.Event()

    async def close(
        task_id: uuid.UUID,
        version: int,
        worker: uuid.UUID,
        other: uuid.UUID,
        mine: asyncio.Event,
        theirs: asyncio.Event,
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
                mine.set()
                # Commit only once the other transaction has done its read.
                await asyncio.wait_for(theirs.wait(), timeout=5)
            return "closed"
        except (DomainError, ConflictError, TimeoutError) as exc:
            mine.set()
            return type(exc).__name__

    r = await asyncio.gather(
        close(a, va, checker_a, b, ok_a, ok_b), close(b, vb, checker_b, a, ok_b, ok_a)
    )
    assert r.count("closed") <= 1, r


# ----- f17b0650 --------------------------------------------------------------


async def test_a_model_cannot_delete_a_task_waiting_for_a_person(_embedder: None) -> None:
    """'un agente non chiude né riprende un task in attesa': deleting it takes
    it, and its escalation, out of the person's sight."""
    o = await _rec_org()
    task_id, _, _ = await _waiting(o)
    async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises((ConflictError, ForbiddenError, DomainError)):
            await tasks_svc.soft_delete_task(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=await o.version(task_id),
            )


async def test_a_model_cannot_move_a_waiting_task_by_moving_its_project(
    _embedder: None,
) -> None:
    """'While a task waits, no model moves it' (ADR-0104). Moving it to a
    project whose workflow lacks its state moves its state."""
    o = await _rec_org()
    task_id, _, _ = await _waiting(o)
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        before = (await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)).state_id
        other = (
            await esc_svc.wf.create_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                name=f"other-{uuid.uuid4().hex[:8]}",
                states=[
                    esc_svc.wf.StateSpec(name="start", ord=0, is_initial=True),
                    esc_svc.wf.StateSpec(name="end", ord=1, is_terminal=True),
                ],
                transitions=[("start", "end")],
            )
        ).id
        p = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
        from mycelium_core.models.project_profile import ProjectProfile

        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == p.id))
        ).scalar_one()
        await esc_svc.wf.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=p.id,
            workflow_id=other,
            expected_version=version,
        )
    moved = False
    try:
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            await tasks_svc.attach_tag(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=p.id
            )
        moved = True
    except (ConflictError, ForbiddenError, DomainError):
        pass
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        after = (await s.execute(select(Task.state_id).where(Task.id == task_id))).scalar_one()
    assert not (moved and after != before), "a model moved a waiting task's state"


async def test_an_infinite_possession_escapes_the_seconds_budget(_embedder: None) -> None:
    """Budget (b): 'budget del task esaurito'. A worker that holds the task
    and renews forever never ends a possession, so the seconds are never
    counted. Records the declared limit as measured."""
    o = await _rec_org()
    task_id = await o.task()
    w = await o.worker("holder")
    await o.move(REC_PERSON, task_id, "working")
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=None, credits=None, seconds=1
        )
    await o.take(task_id, w)
    await asyncio.sleep(2.2)
    from mycelium_core.services import task_leases as leases_svc

    # Refused with a typed 409 since the third verification; the escalation
    # it opens is committed before the refusal.
    with pytest.raises(ConflictError):
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        st = await esc_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    # Expected by the task: the budget is spent, so the task waits.
    assert any(e.resolved_at is None for e in st.escalations), (
        f"spent seconds counted: {st.spend.seconds}, budget 1, held > 2s, no escalation"
    )
