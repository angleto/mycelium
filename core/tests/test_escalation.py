"""A task returned to a person as a decision (task f17b0650, docs/adr/0104).

One test per criterion of the task: (a) the send-backs reach the workflow's
threshold, (b) the budget is spent, (c) a check blames the specification,
(d) an agent would cut, split or drop the task; and its acceptance: an agent
neither closes nor takes a task that waits, and only a person ends the wait.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from sqlalchemy import select
from sqlalchemy.exc import DBAPIError
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)
from tests_helpers import leave_handoff

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.decision_request import DecisionRequest
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.models.task_lease import LeaseRelease, TaskLease
from mycelium_core.models.verification import FailureCause
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import decision_requests as requests_svc
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import workflow_io as wf_io
from mycelium_core.services.decision_requests import OptionIn, RequestIn
from mycelium_core.services.verifications import CheckReport, PossessionCost

__all__ = ["_embedder"]

SENT_BACK = CheckReport(cause=FailureCause.implementation)


def asking(context: str) -> RequestIn:
    """A request a person can decide, about ``context``."""
    return RequestIn(
        context=context,
        question="Is this what the task should do?",
        options=[
            OptionIn(label="Do it this way", consequence="The agents carry on as proposed."),
            OptionIn(label="Keep the task as written", consequence="Nothing changes."),
        ],
        recommended="Do it this way",
        recommendation="It is the smaller change.",
        admits_other=True,
    )


def _back(
    context: str | None = None, cause: FailureCause = FailureCause.implementation
) -> CheckReport:
    return CheckReport(cause=cause, request=asking(context) if context else None)


async def _workflow(o: _Org) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await s.execute(
                select(WorkflowState.workflow_id).where(WorkflowState.id == o.states["closed"])
            )
        ).scalar_one()


async def _threshold(o: _Org, failures: int, who: dict[str, str] = PERSON) -> None:
    async with o.session(who) as s:  # type: ignore[attr-defined]
        await esc_svc.set_threshold(
            s, org_id=o.org, actor_id=o.user, workflow_id=await _workflow(o), failures=failures
        )


async def _state(o: _Org, task_id: uuid.UUID) -> esc_svc.State:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return await esc_svc.state_of(s, org_id=o.org, actor_id=o.user, task_id=task_id)


async def _open(o: _Org, task_id: uuid.UUID) -> TaskEscalation | None:
    return next((e for e in (await _state(o, task_id)).escalations if e.resolved_at is None), None)


async def resolve(o: _Org, task_id: uuid.UUID, who: dict[str, str] = PERSON) -> None:
    """``who`` answers the question of every escalation open on the task."""
    st = await _state(o, task_id)
    async with o.session(who) as s:  # type: ignore[attr-defined]
        rows = await requests_svc.of_escalations(
            s, [e.id for e in st.escalations if e.resolved_at is None]
        )
        for row in rows.values():
            await requests_svc.answer(
                s,
                org_id=o.org,
                actor_id=o.user,
                request_id=row.id,
                digest=row.digest,
                other="carry on",
            )


async def _asked(o: _Org, esc: TaskEscalation) -> DecisionRequest:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return await requests_svc.of_escalation(s, esc.id)


async def _round(
    o: _Org, task_id: uuid.UUID, author: uuid.UUID, checker: uuid.UUID, **extra: object
) -> None:
    """The author hands the work in, the checker sends it back."""
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(task_id, checker)
    await o.move(AGENT, task_id, "working", checker, **extra)


async def _waiting(o: _Org, threshold: int = 2) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID]:
    """A task whose work was sent back ``threshold`` times, waiting."""
    await _threshold(o, threshold)
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    for _ in range(threshold - 1):
        await _round(o, task_id, author, checker, report=SENT_BACK)
    await _round(o, task_id, author, checker, report=_back("split it in two"))
    return task_id, author, checker


# ----- (a) the send-backs reach the workflow's threshold -------------------


async def test_the_send_back_that_reaches_the_threshold_returns_the_task(_embedder: None) -> None:
    """With the workflow's threshold at 2, the first send-back is ordinary
    and refuses a request; the second asks the agent for one, and with it
    the task waits for a person, the count and the threshold recorded.

    theory/Escalate.sym, ``BACK_KEEPS``: observed failing on 2026-12-08 with after_check
    escalating only past the threshold.
    """
    o = await _org()
    await _threshold(o, 2)
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    with pytest.raises(DomainError) as exc:
        await _round(o, task_id, author, checker, report=_back("too early"))
    assert exc.value.params == {"reason": "request_not_asked"}
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    assert await _open(o, task_id) is None

    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(task_id, checker)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    assert exc.value.params == {"reason": "request_missing"}
    await o.move(AGENT, task_id, "working", checker, report=_back("split it in two"))
    esc = await _open(o, task_id)
    assert esc is not None
    assert esc.reason == EscalationReason.rounds
    assert (await _asked(o, esc)).context == "split it in two"
    assert (esc.detail["failures"], esc.detail["threshold"]) == (2, 2)


async def test_the_count_starts_again_after_the_task_came_back(_embedder: None) -> None:
    """A person resolves it and the agents carry on: the send-backs before
    the escalation are not counted again, nor one the person made while the
    task waited (counted until they decided, as theory/Escalate.sym has it).

    theory/Escalate.sym, ``RES_KEEPS``: observed failing on 2026-12-08 with failures_since_last
    counting from the raising, not the resolution.

    theory/Escalate.sym, ``WAIT_KEEPS``, for a person's send-back on a task
    that waits: it is counted, and the task still waits, under the same
    threshold. Observed failing on 2026-12-09 with ``set_state`` resolving
    the escalation on every move, not only into a state that ends the work
    (verification of task afe570cd).
    """
    o = await _org()
    task_id, author, checker = await _waiting(o, threshold=2)
    await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "working")
    st = await _state(o, task_id)
    assert (st.failures, st.threshold) == (1, 2)
    assert await _open(o, task_id) is not None
    await resolve(o, task_id)
    assert (await _state(o, task_id)).failures == 0
    await _round(o, task_id, author, checker, report=SENT_BACK)
    st = await _state(o, task_id)
    assert (st.failures, st.threshold) == (1, 2)
    assert all(e.resolved_at is not None for e in st.escalations)


async def test_a_round_only_a_person_closes_is_no_escalation(_embedder: None) -> None:
    """A round only a person may close is read from the moves, never stored
    as an escalation (eighth verification of task f17b0650): the database
    knows no such reason, so no row can stand for it out of step with the
    moves, and none restarts the count of send-backs."""
    from sqlalchemy.exc import IntegrityError

    o = await _org()
    await _threshold(o, 3)
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await _round(o, task_id, author, checker, report=SENT_BACK)
    assert (await _state(o, task_id)).failures == 1
    # The columns the application may insert (migration 0063); an ORM add
    # would name the resolution's too, which it may not.
    from sqlalchemy import insert

    with pytest.raises(IntegrityError, match="reason_known"):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await s.execute(
                insert(TaskEscalation).values(
                    id=uuid.uuid4(),
                    org_id=o.org,
                    task_id=task_id,
                    reason="unattributed",
                    detail={},
                    work_round=0,
                )
            )
    assert (await _state(o, task_id)).failures == 1


async def test_the_threshold_is_a_person_s_setting_of_the_workflow(_embedder: None) -> None:
    o = await _org()
    assert (await _state(o, await o.task())).threshold == 3
    with pytest.raises(ForbiddenError):
        await _threshold(o, 10, who=AGENT)
    with pytest.raises(DomainError):
        await _threshold(o, 0)
    # It travels with the workflow's document.
    await _threshold(o, 5)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        doc = await wf_io.export_workflow(s, workflow_id=await _workflow(o))
    assert wf_io.to_json(doc)["escalate_after_failures"] == 5


# ----- (b) the budget is spent ---------------------------------------------


@pytest.mark.parametrize("last", [400, 500])
async def test_a_task_whose_budget_is_spent_returns_to_a_person(_embedder: None, last: int) -> None:
    """Only a person sets the budget. The move that reports the spend that
    reaches it returns the task, with what was spent against what was
    allowed: exactly the budget (``last`` 400), or past it (500).

    theory/Escalate.sym, ``SPEND_KEEPS``: observed failing on 2026-12-08, with the next test,
    with after_spend escalating nothing. The model's step returns the task
    when the spend reaches the budget (``MMOVE b``); the case at exactly the
    budget was added on 2026-12-11 and observed failing with ``_exhausted``
    comparing ``>`` instead of ``>=`` (the second verification of task
    afe570cd left that break alive, the test spending only past the budget).
    """
    o = await _org()
    task_id = await o.task()
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(ForbiddenError):
            await esc_svc.set_budget(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                tokens=10**9,
                credits=None,
                seconds=None,
            )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            tokens=1000,
            credits=None,
            seconds=None,
        )
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author, cost=PossessionCost(tokens=600))
    assert await _open(o, task_id) is None
    checker = await o.worker("checker")
    await o.take(task_id, checker)
    await o.move(
        AGENT, task_id, "working", checker, report=SENT_BACK, cost=PossessionCost(tokens=last)
    )
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.budget
    assert esc.detail["over"]["tokens"] == {"spent": 600 + last, "budget": 1000}


async def test_a_budget_set_below_the_spend_returns_the_task_at_once(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author, cost=PossessionCost(credits=Decimal("2.5")))
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            tokens=None,
            credits=Decimal("2"),
            seconds=None,
        )
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.budget


# ----- (c) a check blames the specification --------------------------------


async def test_a_check_that_blames_the_specification_returns_the_task(_embedder: None) -> None:
    """The first send-back, below any threshold: cause spec returns the task
    on its own, and the agent says how it would read the acceptance."""
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(task_id, checker)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, "working", checker, report=_back(cause=FailureCause.spec))
    assert exc.value.params == {"reason": "request_missing"}
    await o.move(
        AGENT,
        task_id,
        "working",
        checker,
        report=_back("read 'fast' as p95 under 200 ms", cause=FailureCause.spec),
    )
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.spec


# ----- (d) an agent would cut, split or drop the task ----------------------


async def test_an_agent_escalates_scope_with_a_request_and_lets_go(_embedder: None) -> None:
    """The agent does not drop the task: it sends it back with a question for the person,
    and its hold ends. Only scope and spec are an agent's to raise.

    theory/Escalate.sym, ``WAIT_KEEPS``: observed failing on 2026-12-08 with escalate raising
    nothing.
    """
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(DomainError) as exc:
            await esc_svc.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                reason=EscalationReason.rounds,
                request=asking("x"),
                worker_id=worker,
            )
        assert exc.value.params == {"reason": "reason_is_the_servers"}
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("drop the export half; nobody uses it"),
            worker_id=worker,
        )
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.scope
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        assert await leases_svc.live_lease(s, task_id=task_id) is None
        released = (
            await s.execute(select(TaskLease.release_reason).where(TaskLease.task_id == task_id))
        ).scalar_one()
    assert released == "explicit"


# ----- the acceptance: no agent closes or takes a task that waits ----------


async def test_no_agent_moves_takes_or_is_handed_a_waiting_task(_embedder: None) -> None:
    """An agent holding the task when it comes back (a person set a budget
    already spent) can no longer move it; nobody takes it or is handed it
    by the queue; an agent cannot resolve it. After a person does, the
    agents carry on.

    theory/Escalate.sym, ``MSTEP_IDLE`` and ``WAITING_STOPS_AGENTS``, the service's half:
    observed failing on 2026-12-08 with assert_not_waiting answering nothing; the triggers'
    half is the database test below.
    """
    o = await _org()
    task_id = await o.task()
    worker = await o.worker("author")
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=0, credits=None, seconds=None
        )
    assert await _open(o, task_id) is not None
    with pytest.raises(ConflictError) as exc:
        await o.move(AGENT, task_id, "checking", worker)
    assert exc.value.code is MessageCode.TASK_ESCALATED
    with pytest.raises(ConflictError) as exc:
        await o.take(task_id, worker)
    assert exc.value.code is MessageCode.TASK_ESCALATED
    # The queue: a waiting task nobody holds is the only one in "working"
    # besides the held one, and nobody is handed it.
    unheld, _, _ = await _waiting(o, threshold=1)
    other = await o.worker("other")
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(NotFoundError):
            await leases_svc.pull(
                s,
                org_id=o.org,
                actor_id=o.user,
                state_id=o.states["working"],
                worker_id=other,
                exclude_own_handoffs=False,
            )
    await resolve(o, unheld)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        pulled, _ = await leases_svc.pull(
            s,
            org_id=o.org,
            actor_id=o.user,
            state_id=o.states["working"],
            worker_id=other,
            exclude_own_handoffs=False,
        )
    assert pulled.id == unheld
    with pytest.raises(ForbiddenError):
        await resolve(o, task_id, who=AGENT)

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            tokens=None,
            credits=None,
            seconds=None,
        )
    await resolve(o, task_id)
    await o.move(AGENT, task_id, "checking", worker)


async def test_a_person_closing_a_waiting_task_has_decided(_embedder: None) -> None:
    """The move into a state that ends the work is the person's decision;
    any other move by them leaves the task waiting."""
    o = await _org()
    task_id, _, _ = await _waiting(o, threshold=1)
    await o.move(PERSON, task_id, "checking")
    assert await _open(o, task_id) is not None
    await o.move(PERSON, task_id, "closed")
    st = await _state(o, task_id)
    asked = await _asked(o, st.escalations[0])
    assert (asked.answered_via, asked.answer_text) == ("move", "closed")


async def test_a_person_closing_a_task_decides_every_reason_open(_embedder: None) -> None:
    """Several reasons open together, each its own escalation: the person's
    close is the decision on all of them."""
    o = await _org()
    task_id, _, _ = await _waiting(o, threshold=1)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=0, credits=None, seconds=None
        )
    st = await _state(o, task_id)
    assert {e.reason for e in st.escalations if e.resolved_at is None} == {"rounds", "budget"}
    await o.move(PERSON, task_id, "checking")
    await o.move(PERSON, task_id, "closed")
    st = await _state(o, task_id)
    for e in st.escalations:
        asked = await _asked(o, e)
        assert (asked.answered_via, asked.answer_text) == ("move", "closed")


async def test_no_model_deletes_archives_or_rehomes_a_waiting_task(_embedder: None) -> None:
    """While the task waits, a model neither takes it out of the person's
    sight (deleting, archiving) nor moves it to another project, even one
    on the same workflow; the person still may. Second verification of
    f17b0650.

    theory/Escalate.sym, ``ESC_STEP_KEEPS`` for delete, archive and rehome: observed failing on
    2026-12-08 only with both assert_not_waiting and the waiting_guard triggers off; either
    alone refuses.
    """
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_core.services.taxonomy import create_project

    o = await _org()
    task_id, _, _ = await _waiting(o)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        project = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
    version = await o.version(task_id)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        with pytest.raises(ConflictError) as exc:
            await tasks_svc.archive_task(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=version
            )
        assert exc.value.code == MessageCode.TASK_ESCALATED
    for act in ("delete", "rehome"):
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            with pytest.raises(ConflictError):
                if act == "delete":
                    await tasks_svc.soft_delete_task(
                        s, org_id=o.org, actor_id=o.user, task_id=task_id, expected_version=version
                    )
                else:
                    await tasks_svc.attach_tag(
                        s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
                    )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.archive_task(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            expected_version=await o.version(task_id),
        )


async def _budget_seconds(o: _Org, task_id: uuid.UUID, seconds: int) -> None:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await esc_svc.set_budget(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            tokens=None,
            credits=None,
            seconds=seconds,
        )


async def _lease_row(o: _Org, lease_id: uuid.UUID) -> TaskLease:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (await s.execute(select(TaskLease).where(TaskLease.id == lease_id))).scalar_one()


async def test_a_renewal_past_the_seconds_budget_is_refused_and_ends_the_possession(
    _embedder: None,
) -> None:
    """The time of a possession still held is counted when it is renewed: a
    renewal that would hold the task past its budget in seconds is refused
    with ``task.lease.budget_spent`` and the escalation's id, the possession
    ends, and the escalation outlives the refusal; one within the budget is
    granted. Taking again what one holds is renewing. Second and third
    verifications of f17b0650.

    theory/Escalate.sym, ``HSTEP_KEEPS``, for a model's renewal: observed
    failing on 2026-12-09 with ``renewal_over_budget`` answering never, so
    the renewal was granted past the budget (verification of task
    afe570cd)."""
    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 10**7)
    w = await o.worker("holder")
    await o.take(task_id, w)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        kept = await leases_svc.renew(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w
        )
        assert kept.released_at is None
    assert await _open(o, task_id) is None
    await _budget_seconds(o, task_id, 60)
    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.renew(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w, ttl_seconds=3600
            )
    assert exc.value.code == MessageCode.LEASE_BUDGET_SPENT
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.budget.value
    assert exc.value.params == {"escalation_id": str(esc.id)}
    assert esc.detail["over"]["seconds"]["budget"] == 60
    ended = await _lease_row(o, kept.id)
    assert ended.released_at is not None and ended.release_reason == "expired"

    again = await o.task()
    await o.move(PERSON, again, "working")
    w2 = await o.worker("again")
    await o.take(again, w2)
    await _budget_seconds(o, again, 60)
    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=o.org, actor_id=o.user, task_id=again, worker_id=w2, ttl_seconds=3600
            )
    assert exc.value.code == MessageCode.LEASE_BUDGET_SPENT
    assert await _open(o, again) is not None


async def test_a_take_is_granted_no_more_than_the_budget_leaves(_embedder: None) -> None:
    """A model asking for a day on a task with two minutes of budget left is
    granted two minutes, by acquire and by pull, so nothing it holds can run
    past the budget; a person is not bound by it (third verification of
    f17b0650 measured 86400 seconds over through a pull).

    theory/Escalate.sym, ``HSTEP_KEEPS``: observed failing on 2026-12-08 with seconds_left
    answering no budget.
    """
    o = await _org()
    for door in ("acquire", "pull"):
        task_id = await o.task()
        await o.move(PERSON, task_id, "working")
        await _budget_seconds(o, task_id, 120)
        w = await o.worker(door)
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            if door == "acquire":
                lease = await leases_svc.acquire(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    worker_id=w,
                    ttl_seconds=86400,
                )
            else:
                _, lease = await leases_svc.pull(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    state_id=o.states["working"],
                    worker_id=w,
                    ttl_seconds=86400,
                    tag_id=None,
                    assignee_id=None,
                )
                assert lease.task_id == task_id
        granted = (lease.expires_at - lease.acquired_at).total_seconds()
        assert 0 < granted <= 120, (door, granted)
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            from mycelium_core.models.task_lease import LeaseRelease

            await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=w)
            await leases_svc.release(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                reason=LeaseRelease.explicit,
                worker_id=w,
            )
    by_person = await o.task()
    await o.move(PERSON, by_person, "working")
    await _budget_seconds(o, by_person, 120)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.acquire(
            s, org_id=o.org, actor_id=o.user, task_id=by_person, ttl_seconds=3600
        )
    assert (lease.expires_at - lease.acquired_at).total_seconds() > 120


async def test_the_sweep_counts_a_possession_nobody_renewed(_embedder: None) -> None:
    """A possession that ran out is counted against the budget when the
    sweep ends it, not only when its holder gives it back."""
    import datetime as dt

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    await _budget_seconds(o, task_id, 10**7)
    w = await o.worker("gone")
    await o.take(task_id, w)
    # A minute, not a second: the spend is rounded up to the whole second,
    # so the milliseconds since the take already count as one, and a budget
    # of 1 escalated when it was set (third round of task df71c84f).
    await _budget_seconds(o, task_id, 60)
    from test_task_close_check import as_owner  # type: ignore[import-not-found]

    # An hour held, planted: the application never moves a lease's start.
    as_owner(
        TaskLease.__table__.update()
        .where(TaskLease.task_id == task_id)
        .values(acquired_at=dt.datetime.now(dt.UTC) - dt.timedelta(hours=1))
    )
    # Held for an hour and still held: counted, though nothing ended it.
    assert (await _state(o, task_id)).spend.seconds >= 3600
    assert await _open(o, task_id) is None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.sweep_expired(s, now=dt.datetime.now(dt.UTC) + dt.timedelta(days=1))
    esc = await _open(o, task_id)
    assert esc is not None and esc.reason == EscalationReason.budget.value


async def test_a_waiting_task_is_not_extended_by_the_model_that_holds_it(
    _embedder: None,
) -> None:
    """A model holding a task that another session escalated neither renews
    it nor takes it again: ``task.escalated``, and the possession is left as
    it was, not ended as a renewal past the budget would end it. The rule is
    a trigger on ``task_leases`` too, so a write that skips the services is
    refused: moving the deadline. Changing the holder and reviving a released
    row are refused to every session, a person's too, by privilege and by
    ``task_leases_only_forward`` (migration 0063, tenth correction): before
    the waiting guard is asked, so with permission denied rather than
    ``task.escalated``. The holder still gives the task back, and a person
    still moves the deadline (fourth verification of f17b0650;
    theory/Escalate.sym, MRENEW)."""
    import datetime as dt

    from sqlalchemy import update

    o = await _org()
    task_id = await o.task()
    await o.move(PERSON, task_id, "working")
    holder, other = await o.worker("holder"), await o.worker("other")
    await o.take(task_id, holder)
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await esc_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=EscalationReason.scope,
            request=asking("split it"),
            worker_id=other,
        )
    await _budget_seconds(o, task_id, 60)
    for door in ("renew", "acquire"):
        with pytest.raises(ConflictError) as exc:
            async with o.session(AGENT) as s:  # type: ignore[attr-defined]
                await getattr(leases_svc, door)(
                    s,
                    org_id=o.org,
                    actor_id=o.user,
                    task_id=task_id,
                    worker_id=holder,
                    ttl_seconds=3600,
                )
        assert exc.value.code == MessageCode.TASK_ESCALATED, door
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        lease = await leases_svc.live_lease(s, task_id=task_id)
    assert lease is not None and lease.holder_worker_id == holder
    later = dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)
    with pytest.raises(ConflictError) as exc:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await s.execute(
                update(TaskLease).where(TaskLease.id == lease.id).values(expires_at=later)
            )
    assert exc.value.code == MessageCode.TASK_ESCALATED
    for who in (AGENT, PERSON):
        with pytest.raises(DBAPIError) as denied:
            async with o.session(who) as s:  # type: ignore[attr-defined]
                await s.execute(
                    update(TaskLease).where(TaskLease.id == lease.id).values(holder_worker_id=other)
                )
        assert "permission denied" in str(denied.value), who
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(update(TaskLease).where(TaskLease.id == lease.id).values(expires_at=later))
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=task_id, worker_id=holder)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            reason=LeaseRelease.explicit,
            worker_id=holder,
        )
    for who in (AGENT, PERSON):
        with pytest.raises(DBAPIError) as denied:
            async with o.session(who) as s:  # type: ignore[attr-defined]
                await s.execute(
                    update(TaskLease).where(TaskLease.id == lease.id).values(released_at=None)
                )
        assert "released lease stays released" in str(denied.value), who


async def test_the_database_refuses_a_model_what_a_waiting_task_forbids(
    _embedder: None,
) -> None:
    """The rule is a trigger on ``tasks`` and ``task_tags`` (migration 0062),
    so a write that skips every service is refused all the same: a model
    does not move the state of a waiting task, archive it, soft-delete it,
    delete it or change its project, and is told ``task.escalated``; a
    person and the system do all of it (third verification of f17b0650).
    Since migration 0093 the model does not rename it either: its content is
    held too, and ``test_a_model_writes_only_comments_on_a_waiting_task``
    covers the rest of it (task bbc79ac7).

    theory/Escalate.sym, ``MSTEP_IDLE``, ``WAITING_STOPS_AGENTS`` and Escalate.sym
    ``ESC_STEP_KEEPS``, the triggers' half: observed failing on 2026-12-08 with the three
    waiting_guard triggers disabled.
    """
    import datetime as dt

    from sqlalchemy import delete, update

    from mycelium_core.models.task import Task
    from mycelium_core.models.task_tag import TaskTag
    from mycelium_core.services import taxonomy as taxonomy_svc

    o = await _org()
    task_id, _, _ = await _waiting(o)
    # A model writes on a task as a worker of its own (docs/adr/0115).
    agent_worker = await o.worker("raw")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        project = await taxonomy_svc.create_project(
            s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8]
        )
    writes = {
        "state": update(Task).where(Task.id == task_id).values(state_id=o.states["queued"]),
        "archive": update(Task).where(Task.id == task_id).values(is_archived=True),
        "soft delete": update(Task)
        .where(Task.id == task_id)
        .values(deleted_at=dt.datetime.now(dt.UTC)),
        "delete": delete(Task).where(Task.id == task_id),
        "project": TaskTag.__table__.insert().values(
            task_id=task_id, tag_id=project.id, org_id=o.org
        ),
        "title": update(Task).where(Task.id == task_id).values(title="renamed"),
    }
    for name, stmt in writes.items():
        with pytest.raises(ConflictError) as exc:
            async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
                await s.execute(stmt)
        assert exc.value.code == MessageCode.TASK_ESCALATED, name
    from mycelium_core.services import tasks as tasks_svc

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await tasks_svc.attach_tag(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=project.id
        )
    with pytest.raises(ConflictError):
        async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
            await s.execute(
                delete(TaskTag).where(TaskTag.task_id == task_id, TaskTag.tag_id == project.id)
            )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(writes["archive"])
    async with o.session({"actor_kind": "system"}) as s:  # type: ignore[attr-defined]
        await s.execute(update(Task).where(Task.id == task_id).values(is_archived=False))


async def test_a_model_writes_only_comments_on_a_waiting_task(_embedder: None) -> None:
    """Migration 0093: with an escalation open, a model's raw write on the
    task's content is refused by the database, whatever door it took: a
    column of the task, its checklist, a generic tag, a collaborator, and a
    dependency with the waiting task at either end. A write that moves only
    the version passes, and so does the model's comment. A person does all
    of it, and once the escalation is resolved the model does too.

    theory/Escalate.sym, ``CONTENT_STEP_HELD`` (each write a step),
    ``CONTENT_HELD_WHILE_WAITING``, ``COMMENT_WHILE_WAITING`` and ``EDIT_AFTER_RESOLUTION``.
    Observed failing on 2026-12-14 at 656e93d7, before migration 0093: the
    description, checklist, tag, collaborator and dependency writes were
    admitted.
    """
    import sqlalchemy as sa

    from mycelium_core.models.annotation import Annotation
    from mycelium_core.models.dependency import TaskDependency
    from mycelium_core.models.tag import TagKind
    from mycelium_core.models.task import Task
    from mycelium_core.models.task_checklist_item import TaskChecklistItem
    from mycelium_core.models.task_collaborator import TaskCollaborator
    from mycelium_core.models.task_tag import TaskTag
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_core.services import taxonomy as taxonomy_svc

    o = await _org()
    task_id, _, _ = await _waiting(o)
    other = await o.task()
    agent_worker = await o.worker("raw")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        tag = await taxonomy_svc.create_tag(
            s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8], kind=TagKind.generic
        )
        item_id = uuid.uuid4()
        await s.execute(
            sa.insert(TaskChecklistItem).values(
                id=item_id, org_id=o.org, task_id=task_id, text="export", position=1
            )
        )
    writes: dict[str, Any] = {
        "description": sa.update(Task).where(Task.id == task_id).values(description="cut"),
        "checklist edit": sa.update(TaskChecklistItem)
        .where(TaskChecklistItem.id == item_id)
        .values(text="nothing"),
        "checklist add": sa.insert(TaskChecklistItem).values(
            org_id=o.org, task_id=task_id, text="more", position=2
        ),
        "checklist delete": sa.delete(TaskChecklistItem).where(TaskChecklistItem.id == item_id),
        "generic tag": sa.insert(TaskTag).values(task_id=task_id, tag_id=tag.id, org_id=o.org),
        "collaborator": sa.insert(TaskCollaborator).values(
            task_id=task_id, user_id=o.user, org_id=o.org
        ),
        "edge in": sa.insert(TaskDependency).values(
            org_id=o.org, predecessor_id=other, successor_id=task_id, type="FS"
        ),
        "edge out": sa.insert(TaskDependency).values(
            org_id=o.org, predecessor_id=task_id, successor_id=other, type="FS"
        ),
    }
    for name, stmt in writes.items():
        with pytest.raises(ConflictError) as exc:
            async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
                await s.execute(stmt)
        assert exc.value.code == MessageCode.TASK_ESCALATED, name

    async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
        await s.execute(sa.update(Task).where(Task.id == task_id).values(version=Task.version + 1))
        await tasks_svc.add_comment(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, body="the proposal, again"
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        comments = (
            await s.execute(
                sa.select(sa.func.count())
                .select_from(Annotation)
                .where(Annotation.task_id == task_id)
            )
        ).scalar_one()
        assert comments >= 1
        await s.execute(writes["description"])
        await s.execute(writes["generic tag"])

    await resolve(o, task_id)
    async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
        await s.execute(writes["checklist edit"])
        await s.execute(writes["edge in"])


async def test_a_model_records_time_on_a_waiting_task(_embedder: None) -> None:
    """The time a model records is bookkeeping, not what the person decides
    on, and stays open while the task waits (ADR-0104, amendment of
    2026-12-14): a finished entry dated before any start stamps the task's
    ``actual_start``, a marker derived from the entries, and is admitted.
    Found by the author's own attack on 2026-12-14, before delivery: with
    only ``version`` and ``updated_at`` free, migration 0093 refused it with
    ``task.escalated``.
    """
    import datetime as dt

    from mycelium_core.services import time_tracking as time_svc

    o = await _org()
    task_id, _, _ = await _waiting(o)
    agent_worker = await o.worker("timer")
    worked = dt.datetime(2026, 1, 5, 9, tzinfo=dt.UTC)
    async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
        await time_svc.add_manual_entry(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=task_id,
            started_at=worked,
            duration_seconds=1800,
            memo="the person's morning, logged for them",
        )
    assert await _open(o, task_id) is not None


async def test_a_model_neither_splits_nor_reschedules_a_waiting_task(_embedder: None) -> None:
    """Round 2 of task bbc79ac7, migration 0095. While an escalation is open
    a model does not change which live tasks have the waiting task as their
    parent (it creates no child under it, moves no task in or out, deletes
    or restores none of its children), does not change the rule of its
    recurrence, and does not pin or unpin its participants. Spawning the
    recurrence stays open, and so does a model's work on a child itself. A
    person does all of it, and once the escalation is resolved a model does
    too.

    theory/Escalate.sym, ``CONTENT_HELD_WHILE_WAITING``: the children, the
    recurrence rule and the participants are content of the task.
    Observed failing on 2026-12-14 at d37414b1, before migration 0095: the
    child created, the task moved in and the recurrence and participant
    written were all admitted (verification of round 1, comment bc8fc0b7).
    """
    import datetime as dt

    import sqlalchemy as sa

    from mycelium_core.models.notification import RecurrenceFreq, TaskRecurrence
    from mycelium_core.models.task import Task
    from mycelium_core.services import notifications as notif_svc
    from mycelium_core.services import tasks as tasks_svc

    o = await _org()
    task_id, _, _ = await _waiting(o)
    other = await o.task()
    agent_worker = await o.worker("splitter")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        child = (
            await tasks_svc.create_task(
                s, org_id=o.org, actor_id=o.user, title="a part", parent_task_id=task_id
            )
        ).id
        gone = (
            await tasks_svc.create_task(
                s, org_id=o.org, actor_id=o.user, title="a dropped part", parent_task_id=task_id
            )
        ).id
        await s.execute(sa.update(Task).where(Task.id == gone).values(deleted_at=sa.func.now()))
        await s.execute(
            sa.insert(TaskRecurrence).values(
                task_id=task_id,
                org_id=o.org,
                freq=RecurrenceFreq.weekly,
                next_run=dt.datetime(2026, 1, 5, 9, tzinfo=dt.UTC),
            )
        )
        identity = (
            await s.execute(
                sa.text("SELECT id FROM identities WHERE org_id = :o ORDER BY created_at LIMIT 1"),
                {"o": o.org},
            )
        ).scalar_one()

    async def create_child(s: Any) -> None:
        await tasks_svc.create_task(
            s, org_id=o.org, actor_id=o.user, title="split off", parent_task_id=task_id
        )

    def raw(stmt: Any) -> Any:
        async def run(s: Any) -> None:
            await s.execute(stmt)

        return run

    def at(when: dt.datetime) -> Any:
        return (
            sa.update(TaskRecurrence).where(TaskRecurrence.task_id == task_id).values(next_run=when)
        )

    participant = sa.text(
        "INSERT INTO task_participants (task_id, identity_id, org_id, start_at, duration_minutes)"
        " VALUES (:t, :i, :o, now(), 30)"
    ).bindparams(t=task_id, i=identity, o=o.org)
    writes: dict[str, Any] = {
        "create a child": create_child,
        "move a task in": raw(
            sa.update(Task).where(Task.id == other).values(parent_task_id=task_id)
        ),
        "move a child out": raw(
            sa.update(Task).where(Task.id == child).values(parent_task_id=None)
        ),
        "delete a child": raw(
            sa.update(Task).where(Task.id == child).values(deleted_at=sa.func.now())
        ),
        "restore a child": raw(sa.update(Task).where(Task.id == gone).values(deleted_at=None)),
        "hard-delete a child": raw(sa.delete(Task).where(Task.id == child)),
        "recurrence rule": raw(
            sa.update(TaskRecurrence)
            .where(TaskRecurrence.task_id == task_id)
            .values(freq=RecurrenceFreq.daily)
        ),
        "recurrence held back": raw(at(dt.datetime(2025, 1, 5, 9, tzinfo=dt.UTC))),
        "recurrence deleted": raw(
            sa.delete(TaskRecurrence).where(TaskRecurrence.task_id == task_id)
        ),
        "participant": raw(participant),
    }
    admitted = []
    for name, write in writes.items():
        try:
            async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
                await write(s)
        except ConflictError as exc:
            assert exc.code == MessageCode.TASK_ESCALATED, name
        else:
            admitted.append(name)
    assert admitted == []

    # Open to a model while the task waits: its work on a child, and the
    # recurrence's own schedule, which a spawn moves forward.
    async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
        await s.execute(sa.update(Task).where(Task.id == child).values(title="a part, done"))
        spawned = await notif_svc.spawn_due(s, org_id=o.org, actor_id=o.user)
    assert spawned >= 1
    assert await _open(o, task_id) is not None

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await create_child(s)
        await s.execute(participant)
    await resolve(o, task_id)
    async with o.session(AGENT, agent_worker) as s:  # type: ignore[attr-defined]
        await create_child(s)
        await writes["move a task in"](s)
