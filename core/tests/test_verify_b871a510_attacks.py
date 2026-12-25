"""Adversarial verification of task b871a510 (docs/adr/0102).

Each test states what the task asks and fails when the delivery does not
hold it. Written by the verifier, not by the author of the change.
"""

from __future__ import annotations

import uuid

import pytest
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _close,
    _comment,
    _decide,
    _embedder,
    _in_station_checked_by,
    _Org,
    _org,
    _person_identity,
)
from tests_helpers import refusal_params

from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _closed_as(o: _Org, task_id: uuid.UUID) -> str:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        t = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
    return next(n for n, i in o.states.items() if i == t.state_id)


async def test_work_done_without_a_worker_makes_its_credential_an_author(
    _embedder: None,
) -> None:
    """A model omits ``worker_id`` while it does the work (legitimate:
    ``resolve_holder``), hands the task into the station, then opens a worker
    and closes it. One credential, one session, no person involved: it closes
    its own work. On 5ed61229 the close was refused (missing handoff)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    # A model no longer takes nor holds a task with no worker
    # (task_leases._admit, Holder.holds): the workerless possession and its
    # hand-in are on record, planted as such.
    await o.handed_in_without_a_worker(AGENT, task_id)
    late = await o.worker("late")
    await o.take(AGENT, task_id, late)
    with pytest.raises(ConflictError):
        await o.move(AGENT, task_id, "closed", late)


async def test_a_decision_must_be_about_the_task_it_closes(_embedder: None) -> None:
    """wontfix by a model needs 'a written decision of a person' (comment
    99308daa). A person's unrelated comment on another task is not a
    decision about this one, and neither is the person's decision about
    another task (rewritten for the decision as an act, eighth verification:
    the same attacker, citing what the person wrote about something else)."""
    o = await _org()
    task_id, unrelated = await o.task(), await o.task()
    checker = await _in_station_checked_by(o, task_id)
    chatter = await _comment(o, PERSON, unrelated, "ok, thanks")
    with pytest.raises(DomainError):
        await _close(o, task_id, "wontfix", checker, decision_id=chatter)
    about_other = await _decide(o, PERSON, [unrelated], "ok, thanks")
    with pytest.raises(DomainError):
        await _close(o, task_id, "wontfix", checker, decision_id=about_other)


async def test_two_tasks_cannot_each_be_the_duplicate_of_the_other(_embedder: None) -> None:
    """'duplicated nominando il task che questo duplica': if A is closed as
    a duplicate of B, B is the original, and closing B as a duplicate of A
    leaves the work in neither."""
    o = await _org()
    a, b = await o.task(), await o.task()
    checker_a = await _in_station_checked_by(o, a)
    await _close(o, a, "duplicate", checker_a, duplicate_of=b)
    checker_b = await _in_station_checked_by(o, b)
    with pytest.raises(DomainError):
        await _close(o, b, "duplicate", checker_b, duplicate_of=a)


async def test_duplicate_of_a_task_of_another_workspace_is_refused(_embedder: None) -> None:
    o, other = await _org(), await _org()
    task_id, foreign = await o.task(), await other.task()
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "duplicate", checker, duplicate_of=foreign)
    assert refusal_params(exc.value.params) == {"reason": "duplicate_of_not_found"}


async def test_duplicate_of_a_deleted_task_is_refused(_embedder: None) -> None:
    o = await _org()
    task_id, gone = await o.task(), await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.soft_delete_task(
            s, org_id=o.org, actor_id=o.user, task_id=gone, expected_version=await o.version(gone)
        )
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "duplicate", checker, duplicate_of=gone)
    assert refusal_params(exc.value.params) == {"reason": "duplicate_of_not_found"}


async def test_a_decision_from_another_workspace_is_refused(_embedder: None) -> None:
    o, other = await _org(), await _org()
    task_id, foreign_task = await o.task(), await other.task()
    foreign = await _decide(other, PERSON, [foreign_task], "drop it")
    checker = await _in_station_checked_by(o, task_id)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=foreign)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_found"}


async def test_a_deleted_decision_is_refused(_embedder: None) -> None:
    """A decision withdrawn does not close. A decision is an act the
    application never deletes (rewritten for the eighth verification: the
    comment that could be deleted is no decision any more): deleting it is
    refused, and a decision that is not there is refused at the close."""
    from sqlalchemy import text
    from sqlalchemy.exc import DBAPIError

    o = await _org()
    task_id = await o.task()
    dec = await _decide(o, PERSON, [task_id], "drop it")
    with pytest.raises(DBAPIError, match="permission denied"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(text("DELETE FROM person_decisions WHERE id = :d"), {"d": dec})
    checker = await _in_station_checked_by(o, task_id, dec)
    with pytest.raises(DomainError) as exc:
        await _close(o, task_id, "wontfix", checker, decision_id=uuid.uuid4())
    assert refusal_params(exc.value.params) == {"reason": "decision_not_found"}
    assert await _closed_as(o, task_id) == "checking"


async def test_a_verifier_of_another_workspace_is_refused(_embedder: None) -> None:
    o, other = await _org(), await _org()
    task_id = await o.task()
    foreign_person = await _person_identity(other)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        with pytest.raises((NotFoundError, DomainError)):
            await tasks_svc.set_verifier(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=await o.version(task_id),
                verifier_id=foreign_person,
            )
