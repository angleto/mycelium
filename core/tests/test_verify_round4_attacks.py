"""Fourth adversarial verification of tasks b871a510 and f17b0650.

Written by a verifier that is not an author of the change and did not run the
three earlier verifications. Each test states what the task, or a correction
asked by an earlier verification, requires, and fails when the delivery does
not hold it. A test that passes is an attack that found nothing.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from test_escalation import _open  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REST_AGENT,
    _close,
    _comment,
    _embedder,
    _in_station_checked_by,
    _last_move,
    _org,
)
from test_verification_record import AGENT as REC_AGENT  # type: ignore[import-not-found]
from test_verification_record import PERSON as REC_PERSON
from test_verification_record import _org as _rec_org

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import taxonomy as taxonomy_svc

__all__ = ["_embedder"]


# ----- b871a510: a model holds a lease with no worker -----------------------


async def test_a_model_does_not_hold_a_persons_lease_without_a_worker(_embedder: None) -> None:
    """Correction (a) of the third verification: "Un modello non prende più un
    lease senza worker". ``_admit`` refuses a model's take with no worker, but
    the re-take of a lease the caller already "holds" extends it without
    asking ``_admit``, and a lease with no worker is held by its USER: an
    agent token of the person matches the person's own lease."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    with pytest.raises(ForbiddenError) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    assert exc.value.code == MessageCode.LEASE_NEEDS_WORKER


async def test_work_a_model_did_under_a_persons_lease_makes_it_an_author(
    _embedder: None,
) -> None:
    """Acceptance of b871a510: "un autore non chiude il proprio lavoro".
    The person takes the task (no token, no worker); the agent token, with no
    worker, renews the person's lease as its own, does the work and hands it
    into the station; then it opens a worker and closes it. The lease carries
    no token, so ``round_author`` sees nobody.

    Adapted by the implementer (fourth correction): the attack is refused at
    its first step, so it can no longer reach the close. A model holds only
    what it took under its own worker (``Holder.holds``): the renewal of the
    person's lease is refused, and so is the hand-in it would have done
    under it, with no worker and with one. Nothing the model did is under
    the person's lease, so there is no work of its for ``round_author`` to
    miss."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    with pytest.raises(ConflictError) as ren:
        async with o.session(REST_AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    assert ren.value.code == MessageCode.LEASE_NOT_HELD
    with pytest.raises(ConflictError) as bare:
        await o.move(REST_AGENT, task_id, "checking", None)
    assert bare.value.code == MessageCode.LEASE_HELD_BY_OTHER
    late = await o.worker("late", REST_AGENT)
    with pytest.raises(ConflictError) as under:
        await o.move(REST_AGENT, task_id, "checking", late)
    assert under.value.code == MessageCode.LEASE_HELD_BY_OTHER
    with pytest.raises(ConflictError) as take:
        await o.take(REST_AGENT, task_id, late)
    assert take.value.code == MessageCode.LEASE_HELD_BY_OTHER


# ----- b871a510: the decision with @ ----------------------------------------


async def test_a_task_named_only_inside_a_quote_is_not_the_persons_decision(
    _embedder: None,
) -> None:
    """ADR-0102: a comment is about the task when it "names the task with @
    in its own text". A person replying to an agent's question quotes it; the
    @ is in the quote, the agent's words, not the person's."""
    o = await _org()
    task_id = await o.task()
    other = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    code = str(task_id)[:8]
    cid = await _comment(o, PERSON, other, f"> Shall I drop @{code}?\n\nNot yet, let me think.")
    with pytest.raises(DomainError):
        await _close(o, task_id, "wontfix", checker, decision_comment_id=cid)


async def test_the_recorded_version_is_the_version_read_at_the_close(_embedder: None) -> None:
    """The person edits the decision after the close: the record keeps the
    version that was read, not the later one."""
    from mycelium_core.services import annotations as annotations_svc

    o = await _org()
    task_id = await o.task()
    checker = await _in_station_checked_by(o, task_id)
    cid = await _comment(o, PERSON, task_id, "drop it")
    await _close(o, task_id, "wontfix", checker, decision_comment_id=cid)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ann = await annotations_svc.get_annotation(s, org_id=o.org, annotation_id=cid)
        read_version = ann.version
        await annotations_svc.edit(
            s,
            org_id=o.org,
            actor_id=o.user,
            annotation_id=cid,
            body="keep it",
            expected_version=read_version,
        )
    row = await _last_move(o, task_id)
    assert row.diff["check"]["decision_comment_version"] == str(read_version)


# ----- f17b0650: a waiting task, renewed by the model that holds it ----------


async def test_a_model_does_not_renew_a_task_waiting_for_a_person(_embedder: None) -> None:
    """Acceptance of f17b0650: "un agente non chiude né riprende un task in
    attesa". ``acquire`` refuses a holder extending a waiting task ("nor
    extended by one that holds it"); ``renew`` is the other door to the same
    extension and does not ask."""
    o = await _rec_org()
    task_id = await o.task()
    holder, other = await o.worker("holder"), await o.worker("other")
    await o.move(REC_PERSON, task_id, "working")
    await o.take(task_id, holder)
    async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            proposal="split it",
            worker_id=other,
        )
    assert await _open(o, task_id) is not None
    with pytest.raises(ConflictError) as acq:
        await o.take(task_id, holder)
    assert acq.value.code == MessageCode.TASK_ESCALATED
    with pytest.raises(ConflictError) as ren:
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=holder
            )
    assert ren.value.code == MessageCode.TASK_ESCALATED


# ----- f17b0650: the trigger on task_tags -----------------------------------


async def test_the_database_refuses_a_model_rehoming_a_waiting_task_by_update(
    _embedder: None,
) -> None:
    """Correction (a) of the third verification: the guard is a constraint in
    the database "so it covers every path present and future". The trigger on
    ``task_tags`` fires on INSERT and DELETE; a write that re-points the row
    (UPDATE ... SET tag_id) changes the project as much and is not judged."""
    from test_escalation import _waiting  # type: ignore[import-not-found]

    o = await _rec_org()
    task_id, _a, _c = await _waiting(o, threshold=2)
    async with o.session(REC_PERSON) as s:  # type: ignore[attr-defined]
        other = await taxonomy_svc.create_project(
            s, org_id=o.org, actor_id=o.user, name="elsewhere"
        )
        other_id = other.id if hasattr(other, "id") else other
    moved = 0
    try:
        async with o.session(REC_AGENT) as s:  # type: ignore[attr-defined]
            moved = (
                await s.execute(
                    text(
                        "UPDATE task_tags SET tag_id = :new FROM tags t"
                        " WHERE task_tags.task_id = :task AND t.id = task_tags.tag_id"
                        " AND t.kind = 'project'"
                    ),
                    {"new": other_id, "task": task_id},
                )
            ).rowcount
    except ConflictError as exc:
        assert exc.code == MessageCode.TASK_ESCALATED
        return
    assert moved == 0, f"a model re-homed a waiting task ({moved} row) and the database let it"
