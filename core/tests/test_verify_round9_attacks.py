"""Ninth adversarial verification of tasks b871a510, f17b0650 and 17559804.

Written by a verifier that is not an author of the change and ran none of the
eight earlier verifications. Each test states what the task, its ADR or the
eighth correction claims, and fails when the delivery does not hold it. A
test that passes is an attack that found nothing.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid

import pytest
from sqlalchemy import select, text, update
from sqlalchemy.exc import DBAPIError
from test_escalation import asking  # type: ignore[import-not-found]
from test_task_close_check import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    REST_AGENT,
    SENT_BACK,
    TELEGRAM,
    _assistant_session,
    _close,
    _decide,
    _embedder,
    _Org,
    _org,
)
from test_verify_round6_attacks import _run_moves_into_station  # type: ignore[import-not-found]
from tests_helpers import refusal_params

from mycelium_core.db import tenant_session
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason, TaskEscalation
from mycelium_core.models.identity import Identity
from mycelium_core.models.person_decision import DecisionKind
from mycelium_core.models.project_profile import ProjectProfile
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import person_decisions as decisions_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import create_project

__all__ = ["_embedder"]

AGENT_RUN = {"actor_kind": "agent_run", "actor_subject_id": str(uuid.uuid4())}
SYSTEM = {"actor_kind": "system"}


async def _person_identity(o: _Org) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await s.execute(
                select(Identity.id).where(
                    Identity.org_id == o.org, Identity.user_id == o.user, Identity.kind == "user"
                )
            )
        ).scalar_one()


async def _in_station(o: _Org, task_id: uuid.UUID) -> uuid.UUID:
    author, checker = await o.worker("author"), await o.worker("checker")
    await o.work_and_hand_off(task_id, author)
    await o.take(AGENT, task_id, checker)
    return checker


# ----- 1. a person's decision is a person's act -----------------------------


@pytest.mark.parametrize(
    "who", [AGENT, REST_AGENT, TELEGRAM, AGENT_RUN, SYSTEM], ids=lambda w: w["actor_kind"]
)
async def test_no_session_but_a_persons_own_records_a_decision(
    _embedder: None, who: dict[str, str]
) -> None:
    """Through the service and by SQL from the application's role, naming the
    person as decider: refused for every session that is not a person's own."""
    o = await _org()
    victim = await o.task()
    with pytest.raises(ForbiddenError):
        await _decide(o, who, [victim])
    person = await _person_identity(o)
    with pytest.raises(DBAPIError, match="written by the person who decides"):
        async with o.session(who) as s:  # type: ignore[attr-defined]
            await s.execute(
                text(
                    "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, "
                    "reason) VALUES (:i, :o, :p, 'wontfix', 'drop it')"
                ),
                {"i": uuid.uuid4(), "o": o.org, "p": person},
            )


async def test_no_task_joins_a_decision_after_it_was_made(_embedder: None) -> None:
    """Not by the person in a later transaction, not by a model."""
    o = await _org()
    first, later = await o.task(), await o.task()
    decision = await _decide(o, PERSON, [first])
    for who in (PERSON, AGENT):
        with pytest.raises(DBAPIError, match="written with it"):
            async with o.session(who) as s:  # type: ignore[attr-defined]
                await s.execute(
                    text(
                        "INSERT INTO person_decision_tasks (org_id, decision_id, task_id) "
                        "VALUES (:o, :d, :t)"
                    ),
                    {"o": o.org, "d": decision, "t": later},
                )


async def test_a_decision_lists_no_task_of_another_workspace(_embedder: None) -> None:
    o, other = await _org(), await _org()
    foreign = await other.task()
    with pytest.raises(DomainError):
        await _decide(o, PERSON, [foreign])
    person = await _person_identity(o)
    with pytest.raises(DBAPIError):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            d = uuid.uuid4()
            await s.execute(
                text(
                    "INSERT INTO person_decisions (id, org_id, decided_by_identity_id, kind, "
                    "reason) VALUES (:i, :o, :p, 'wontfix', 'drop it')"
                ),
                {"i": d, "o": o.org, "p": person},
            )
            await s.execute(
                text(
                    "INSERT INTO person_decision_tasks (org_id, decision_id, task_id) "
                    "VALUES (:o, :d, :t)"
                ),
                {"o": o.org, "d": d, "t": foreign},
            )


async def _org_with_reopen_of_wontfix() -> _Org:
    """The org of test_task_close_check, plus the arc a person uses to reopen
    a task closed as wontfix (the Default workflow reopens closed work)."""
    from mycelium_core.db import admin_session as _admin

    async with _admin() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="R9",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"r9-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
                wf_svc.StateSpec(
                    name="wontfix",
                    ord=4,
                    is_terminal=True,
                    close_evidence=CloseEvidence.person_decision,
                ),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "working"),
                ("checking", "closed"),
                ("checking", "wontfix"),
                ("wontfix", "working"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return _Org(r.org_id, r.user_id, {row.name: row.id for row in rows})


async def test_a_person_who_reopens_a_task_is_not_overruled_by_their_old_decision(
    _embedder: None,
) -> None:
    """ADR-0102, Limits: "A person who changes their mind reopens the task an
    agent closed under it." After that reopen, the same decision must not let
    a model close the reworked task as wontfix again: otherwise reopening is
    no withdrawal at all, and the decision outlives the person's later act.

    theory/Close.sym, ``REOPEN_RETIRES_THE_DECISIONS``: observed failing on 2026-12-08 with
    check_for_close not comparing the rounds.
    """
    o = await _org_with_reopen_of_wontfix()
    task_id = await o.task()
    checker = await _in_station(o, task_id)
    decision = await _decide(o, PERSON, [task_id])
    await _close(o, task_id, "wontfix", checker, decision_id=decision)
    # The person changes their mind: the task is to be done after all.
    await o.move(PERSON, task_id, "working")
    second = await _in_station(o, task_id)
    with pytest.raises(DomainError):
        await _close(o, task_id, "wontfix", second, decision_id=decision)


# ----- 2. the view of what waits for a person ---------------------------------


async def test_the_view_lists_every_task_waiting_for_the_person(_embedder: None) -> None:
    """ADR-0104: the view "lists every live task of the workspace with an
    escalation open or in such a station in such a round". The web page asks
    it with the operation's default; a round only a person closes must not
    drop off it because other tasks escalated more recently."""
    o = await _org()
    hidden = await o.task()
    await _run_moves_into_station(o, hidden, None)
    for _ in range(100):
        t = await o.task()
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await escalations_svc.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=t,
                reason=EscalationReason.scope,
                request=asking("split it"),
            )
    from mycelium_core.operations.escalation import WaitingIn

    default_limit = WaitingIn().limit
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = await escalations_svc.waiting_for_a_person(
            s, org_id=o.org, actor_id=o.user, limit=default_limit
        )
    assert hidden in {t.id for t, _, _ in rows}


async def test_a_model_does_not_take_a_round_only_a_person_closes_out_of_sight(
    _embedder: None,
) -> None:
    """HIDDEN_ONLY_BY_A_PERSON (Escalate.sym): "No model deletes it,
    soft-deletes it, or takes it out by any other step." A checker sends the
    work back (allowed, one send-back counted) and then soft-deletes the
    task, which is no longer in a station: the round nobody can be named for
    is gone without the person ever being shown it."""
    o = await _org()
    task_id = await o.task()
    await _run_moves_into_station(o, task_id, None)
    checker = await o.worker("checker")
    await o.take(AGENT, task_id, checker)
    await o.move(AGENT, task_id, "working", checker, report=SENT_BACK)
    await o.release(AGENT, task_id, checker)
    refused = False
    try:
        async with o.session(AGENT) as s:  # type: ignore[attr-defined]
            await tasks_svc.soft_delete_task(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=await o.version(task_id),
            )
    except (DomainError, ForbiddenError):
        refused = True
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    assert refused or task_id in {t.id for t, _, _ in rows}


# ----- 3. leaving a station through other projects ----------------------------


async def _project_on(o: _Org, threshold: int | None, stations: bool) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        states = [
            wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
            wf_svc.StateSpec(name="working", ord=1),
        ]
        arcs = [("queued", "working")]
        if stations:
            states.append(wf_svc.StateSpec(name="checking", ord=2, checks_work=True))
            arcs += [("working", "checking"), ("checking", "working")]
        states.append(wf_svc.StateSpec(name="closed", ord=3, is_terminal=True))
        arcs.append(("working", "closed"))
        wid = (
            await wf_svc.create_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                name=f"wf-{uuid.uuid4().hex[:8]}",
                states=states,
                transitions=arcs,
            )
        ).id
        if threshold is not None:
            await escalations_svc.set_threshold(
                s, org_id=o.org, actor_id=o.user, workflow_id=wid, failures=threshold
            )
        p = await create_project(s, org_id=o.org, actor_id=o.user, name=uuid.uuid4().hex[:8])
        version = (
            await s.execute(select(ProjectProfile.version).where(ProjectProfile.tag_id == p.id))
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=p.id,
            workflow_id=wid,
            expected_version=version,
        )
    return p.id


async def test_a_loop_through_projects_of_different_thresholds_reaches_the_person(
    _embedder: None,
) -> None:
    """A model moves the task between a low-threshold project, a
    high-threshold one (same station name, so no send-back there) and one
    with no station. ADR-0104: the bound is the highest threshold a person
    set; past it the task waits."""
    o = await _org()
    low = await _project_on(o, 2, stations=True)
    high = await _project_on(o, 4, stations=True)
    plain = await _project_on(o, None, stations=False)
    bot, _ = await _assistant_session(o, "bot")
    task_id = await o.task()

    # The bot writes as a worker it opened (docs/adr/0115).
    bot_worker = await o.worker("rehome", bot)

    async def rehome(to: uuid.UUID) -> None:
        async with o.session(bot, bot_worker) as s:  # type: ignore[attr-defined]
            await tasks_svc.attach_tag(s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=to)

    async def state_name() -> str:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            t = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
            return (await s.get(WorkflowState, t.state_id)).name  # type: ignore[union-attr]

    async def to(name: str) -> None:
        version = await o.version(task_id)
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            t = await tasks_svc.get_task(s, org_id=o.org, task_id=task_id)
            wid = (await wf_svc.effective_workflow_for_task(s, o.org, task_id)).id
            sid = (
                await s.execute(
                    select(WorkflowState.id).where(
                        WorkflowState.workflow_id == wid, WorkflowState.name == name
                    )
                )
            ).scalar_one()
            assert t.state_id != sid
            await tasks_svc.set_state(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                expected_version=version,
                state_id=sid,
            )

    await rehome(low)
    laps = 0
    while laps < 8:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            if await escalations_svc.open_for(s, task_id=task_id) is not None:
                break
        try:
            if await state_name() == "queued":
                await to("working")
            await to("checking")
            await rehome(high)  # station to same-named station
            await rehome(plain)  # out of the station: a send-back counted against 4
            await rehome(low)
        except ConflictError as exc:
            # The task waits: the model's next rehome is refused.
            assert exc.code == MessageCode.TASK_ESCALATED
        laps += 1
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        esc = await escalations_svc.open_for(s, task_id=task_id)
    assert esc is not None and laps <= 4


# ----- 4. _raise on the sweep, concurrently -------------------------------------


async def test_the_sweep_raising_a_reason_another_writer_holds_does_not_fail(
    _embedder: None,
) -> None:
    """The sweep ends an expired possession of a task whose budget is spent
    while a person's transaction has just raised the same reason and not yet
    committed: the sweep waits on the index and reads that escalation back;
    it does not fail its whole batch."""
    o = await _org()
    task_id = await o.task()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await escalations_svc.set_budget(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, tokens=10, credits=None, seconds=None
        )
        await s.execute(
            text("UPDATE tasks SET budget_tokens = 0 WHERE id = :t"), {"t": str(task_id)}
        )
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await leases_svc.acquire(s, org_id=o.org, actor_id=o.user, task_id=task_id)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=1))
        )
    raised = asyncio.Event()
    go = asyncio.Event()
    errors: list[BaseException] = []
    swept: list[uuid.UUID] = []

    async def person() -> None:
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            await escalations_svc.after_spend(s, org_id=o.org, actor_id=o.user, task_id=task_id)
            raised.set()
            await go.wait()

    async def sweep() -> None:
        await raised.wait()
        try:
            # As the worker opens it (mycelium_worker.task_leases.run_once).
            async with tenant_session(str(o.org), str(o.user), actor_kind="system") as s:
                swept.extend(await leases_svc.sweep_expired(s))
        except BaseException as exc:
            errors.append(exc)

    async def let_go() -> None:
        await raised.wait()
        await asyncio.sleep(0.5)
        go.set()

    await asyncio.gather(person(), sweep(), let_go())
    assert errors == []
    assert task_id in swept
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rows = (
            (
                await s.execute(
                    select(TaskEscalation).where(
                        TaskEscalation.task_id == task_id,
                        TaskEscalation.reason == EscalationReason.budget.value,
                    )
                )
            )
            .scalars()
            .all()
        )
    assert len(rows) == 1


# ----- 5. the runtime ------------------------------------------------------------


async def test_the_workspace_runtime_is_not_deleted_by_sql(_embedder: None) -> None:
    """Comment 284d5dd5 on b871a510: "Il runtime è immutabile e non
    cancellabile." The service refuses the delete; the application's role,
    from a model's session, must not delete it either (the flag itself is
    held by a trigger for the same reason)."""
    o = await _org()
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        await identities_svc.workspace_runtime(s, org_id=o.org, owner_id=o.user)
    bot, _ = await _assistant_session(o, "bot")
    deleted = 0
    try:
        async with o.session(bot) as s:  # type: ignore[attr-defined]
            deleted = (
                await s.execute(
                    text("DELETE FROM ai_assistants WHERE is_workspace_runtime AND org_id = :o"),
                    {"o": o.org},
                )
            ).rowcount
    except DBAPIError:
        deleted = 0
    assert deleted == 0


async def test_a_decision_is_listed_for_its_kind_only(_embedder: None) -> None:
    """The close check reads the task list of the decision cited, not any
    decision about the task."""
    o = await _org()
    victim, other = await o.task(), await o.task()
    checker = await _in_station(o, victim)
    await _decide(o, PERSON, [victim])
    about_other = await _decide(o, PERSON, [other])
    with pytest.raises(DomainError) as exc:
        await _close(o, victim, "wontfix", checker, decision_id=about_other)
    assert refusal_params(exc.value.params) == {"reason": "decision_not_about_the_task"}
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        listed = await decisions_svc.about_task(s, org_id=o.org, actor_id=o.user, task_id=victim)
    assert [d.row.kind for d in listed] == [DecisionKind.wontfix.value]
