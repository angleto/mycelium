"""A task a person decided is not to be done is not worked as if nobody had
decided (task 76a015d2).

The measured case, on the hub: decided ``wontfix`` on 10 December 2026, left
in ``todo``, the task was taken for work eight times and checked seven, the
decision was told in none of the fifteen takes, and on 22 December its person
was asked whether to give it a sixth round. Replayed here: the take for work
is refused with the person's words, the queue passes over it, and the take
that cites the decision to bring the task to its close goes through, up to
the close.

Seen on 983e654b, the base without the change: the take and the pull were
granted, the context had no word of the decision and the question none.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from test_escalation import asking  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    SENT_BACK,
    _embedder,  # noqa: F401 - the fixture, used by name
    _Org,
    _org,
)
from tests_helpers import handoff_if_owed

from mycelium_core.errors import ConflictError, DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.person_decision import DecisionKind
from mycelium_core.services import decision_requests as requests_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import person_decisions as svc
from mycelium_core.services import task_context as context_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc

pytestmark = pytest.mark.usefixtures("_embedder")

WHY = "Too soon: the interface would describe what we are about to change."


async def _decide(o: _Org, *task_ids: uuid.UUID, reason: str = WHY) -> uuid.UUID:
    async with o.session(PERSON) as s:
        d = await svc.decide(
            s,
            org_id=o.org,
            actor_id=o.user,
            kind=DecisionKind.wontfix,
            task_ids=task_ids,
            reason=reason,
        )
        return d.row.id


def _decider_gone(decision_id: uuid.UUID) -> None:
    """What the foreign key does when the account that decided is deleted, done
    by the owner: the application may not update a decision."""
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                sa.text("UPDATE person_decisions SET decided_by_identity_id = NULL WHERE id = :d"),
                {"d": decision_id},
            )
    finally:
        engine.dispose()


async def _revoke(o: _Org, decision_id: uuid.UUID) -> None:
    async with o.session(PERSON) as s:
        await svc.revoke(s, org_id=o.org, actor_id=o.user, decision_id=decision_id)


async def _take(
    o: _Org,
    task_id: uuid.UUID,
    worker: uuid.UUID | None,
    decision_id: uuid.UUID | None = None,
    who: dict[str, str] = AGENT,
) -> context_svc.TaskContext | None:
    """Possession and context in one transaction, as every surface takes."""
    async with o.session(who, worker=worker) as s:
        lease = await leases_svc.acquire(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            worker_id=worker,
            **({"decision_id": decision_id} if decision_id is not None else {}),
        )
        return await context_svc.on_take(
            s, org_id=o.org, actor_id=o.user, lease=lease, include=None
        )


async def _refused(o: _Org, task_id: uuid.UUID, worker: uuid.UUID) -> dict[str, Any]:
    with pytest.raises(ConflictError) as no:
        await _take(o, task_id, worker)
    assert no.value.code == MessageCode.TASK_DECIDED_AGAINST
    return no.value.params


async def _pull(o: _Org, worker: uuid.UUID) -> uuid.UUID:
    async with o.session(AGENT, worker=worker) as s:
        task, _ = await leases_svc.pull(
            s, org_id=o.org, actor_id=o.user, state_id=o.states["queued"], worker_id=worker
        )
        return task.id


async def test_the_measured_case_the_work_is_refused_and_the_close_goes_through() -> None:
    o = await _org()
    task_id = await o.task()
    decision = await _decide(o, task_id)
    author, checker = await o.worker("author"), await o.worker("checker")

    told = await _refused(o, task_id, author)
    assert told["decision_id"] == str(decision)
    assert told["reason"] == f'"{WHY}"'

    # Citing it is taking the task to bring it to its close.
    # A move ends the hold, so each station is a take of its own.
    assert await _take(o, task_id, author, decision) is not None
    await o.move(AGENT, task_id, "working", author)
    assert await _take(o, task_id, author, decision) is not None
    await o.move(AGENT, task_id, "checking", author)
    # A check is not work: the checker takes it with nothing to cite, and is
    # told what it closes with.
    context = await _take(o, task_id, checker)
    assert context is not None
    assert context.sections[0] == "decision"
    assert str(decision) in context.text
    version = await o.version(task_id)
    async with o.session(AGENT, worker=checker) as s:
        await handoff_if_owed(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            into_state_id=o.states["wontfix"],
            worker_id=checker,
        )
        await tasks_svc.set_state(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=version,
            state_id=o.states["wontfix"],
            worker_id=checker,
            decision_id=decision,
        )


async def test_the_context_opens_with_the_decision_in_the_person_s_words() -> None:
    """Before the send-back too: no send-back is to be answered then."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(AGENT, task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    decision = await _decide(o, task_id)

    context = await _take(o, task_id, author, decision)
    assert context is not None
    assert context.sections[:2] == ["decision", "send_back"]
    assert WHY in context.text
    assert context.text.index(WHY) < context.text.index("sent this work back")
    # Read back without a take, the same.
    async with o.session(AGENT, worker=author) as s:
        again = await context_svc.compose_task_context(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=author
        )
    assert again.sections[0] == "decision"


async def test_a_revoked_decision_stops_nobody() -> None:
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    decision = await _decide(o, task_id)
    await _refused(o, task_id, worker)
    await _revoke(o, decision)

    context = await _take(o, task_id, worker)
    assert context is not None
    assert "decision" not in context.sections
    assert WHY not in context.text


async def test_a_decision_whose_person_is_gone_stops_nobody() -> None:
    """The close refuses it, since nothing says any more that a person decided
    (``decision_not_a_persons``). While the take still held to it, a model
    could neither work the task nor close it (seen on d447f464: the pull found
    no task, the take answered ``task.decided_against``)."""
    o = await _org()
    decided = {await o.task(), await o.task()}
    decision = await _decide(o, *decided)
    _decider_gone(decision)
    worker = await o.worker("one")

    # Which of the two comes first is the queue's own matter.
    pulled = await _pull(o, worker)
    [taken] = decided - {pulled}
    # The decision is not a way round either: nobody takes a task citing it.
    with pytest.raises(DomainError) as no:
        await _take(o, taken, await o.worker("three"), decision)
    assert no.value.params["reason"] == "decision_not_a_persons"
    context = await _take(o, taken, await o.worker("two"))
    assert context is not None
    assert "decision" not in context.sections
    async with o.session(PERSON) as s:
        listed = await svc.about_task(s, org_id=o.org, actor_id=o.user, task_id=taken)
        assert [(d.row.id, d.stands) for d in listed] == [(decision, False)]
        assert await svc.standing(s, org_id=o.org, task_ids=[pulled, taken]) == {}


async def test_with_more_than_one_decision_the_newest_speaks_and_any_is_cited() -> None:
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    first = await _decide(o, task_id, reason="First: no budget this year.")
    second = await _decide(o, task_id, reason="Second: replaced by another tool.")

    told = await _refused(o, task_id, worker)
    assert told["decision_id"] == str(second)
    assert "Second: replaced by another tool." in told["reason"]
    async with o.session(PERSON) as s:
        shown = (await svc.standing(s, org_id=o.org, task_ids=[task_id]))[task_id]
    assert (shown.decision_id, shown.others) == (second, 1)

    # The newest revoked, the older one stands on its own.
    await _revoke(o, second)
    told = await _refused(o, task_id, worker)
    assert told["decision_id"] == str(first)
    assert "First: no budget this year." in told["reason"]
    assert await _take(o, task_id, worker, first) is not None


async def test_a_decision_is_cited_only_on_the_task_it_stands_on() -> None:
    o = await _org()
    mine, other = await o.task(), await o.task()
    worker = await o.worker("author")
    decision, elsewhere = await _decide(o, mine), await _decide(o, other)
    revoked = await _decide(o, mine, reason="changed my mind")
    await _revoke(o, revoked)
    for cited in (elsewhere, revoked, uuid.uuid4()):
        with pytest.raises(DomainError) as no:
            await _take(o, mine, worker, cited)
        assert no.value.code == MessageCode.PERSON_DECISION_INVALID, cited
    assert await _take(o, mine, worker, decision) is not None


async def test_a_reopened_task_is_other_work() -> None:
    """What a decision covers is the round it was taken in: the person who
    reopens the task wants it done."""
    o = await _org()
    task_id = await o.task()
    await _decide(o, task_id)
    await o.move(PERSON, task_id, "working")
    await o.move(PERSON, task_id, "closed")
    await o.move(PERSON, task_id, "working")
    assert await _take(o, task_id, await o.worker("author")) is not None


async def test_the_queue_passes_over_it() -> None:
    """The decided tasks are the newest, so the head of the queue, and more
    than a pull tries again after a refused take: left to the refusal, they
    would hide the free one behind them."""
    o = await _org()
    free = await o.task()
    tries = leases_svc._PULL_ATTEMPTS + leases_svc._PULL_REFUSALS
    decided, *others = [await o.task() for _ in range(tries)]
    decision = await _decide(o, decided)
    await _decide(o, *others)
    assert await _pull(o, await o.worker("one")) == free
    with pytest.raises(DomainError) as none:
        await _pull(o, await o.worker("two"))
    assert none.value.code == MessageCode.LEASE_QUEUE_EMPTY
    await _revoke(o, decision)
    assert await _pull(o, await o.worker("three")) == decided


async def test_who_decides_and_who_already_holds_it_are_not_stopped() -> None:
    """The person takes their own task. A model that held it when the
    decision was taken keeps the possession it has, to write its handoff and
    let go, and reads the decision in its next context."""
    o = await _org()
    task_id, held = await o.task(), await o.task()
    worker = await o.worker("author")
    await o.take(AGENT, held, worker)
    await _decide(o, task_id, held)
    async with o.session(PERSON) as s:
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    context = await _take(o, held, worker)
    assert context is not None
    assert context.sections[0] == "decision"


async def test_a_question_on_it_opens_with_the_decision() -> None:
    """Whoever writes the question, and when they write it again: the person
    reads what they had decided before what they are asked."""
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    await o.take(AGENT, task_id, worker)
    await _decide(o, task_id)
    async with o.session(AGENT, worker=worker) as s:
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("The check failed five times."),
            worker_id=worker,
        )
    async with o.session(PERSON) as s:
        esc = await esc_svc.open_for(s, task_id=task_id)
        assert esc is not None
        row = await requests_svc.of_escalation(s, esc.id)
        assert row.context.startswith("On "), row.context
        assert "you decided that this task is not to be done" in row.context
        assert row.context.index(WHY) < row.context.index("The check failed five times.")
    async with o.session(AGENT, worker=worker) as s:
        again = await requests_svc.revise(
            s,
            org_id=o.org,
            actor_id=o.user,
            request_id=row.id,
            request=asking("The check failed six times."),
        )
        assert again.context.count(WHY) == 1
        assert again.context.index(WHY) < again.context.index("The check failed six times.")


async def test_a_question_on_a_task_nobody_decided_says_only_what_was_written() -> None:
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    decision = await _decide(o, task_id)
    await _revoke(o, decision)
    await o.take(AGENT, task_id, worker)
    async with o.session(AGENT, worker=worker) as s:
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("The check failed five times."),
            worker_id=worker,
        )
    async with o.session(PERSON) as s:
        esc = await esc_svc.open_for(s, task_id=task_id)
        assert esc is not None
        row = await requests_svc.of_escalation(s, esc.id)
    assert row.context == "The check failed five times."
