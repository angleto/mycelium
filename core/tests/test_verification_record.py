"""The record of a verification (task 17559804, docs/adr/0103).

Every check that ends -- a task leaving a checking station closed or sent
back -- writes one row: who checked and with which model, whose work it
was, the outcome, what the checker reports it checked and ran, why a failed
check failed, and what it cost. A reopen of what a check closed is written
onto that check, and the rate of escaped defects per configuration is a
query over the rows.

Sessions are opened with the kind and subject the real adapters publish, as
in ``test_task_close_check``: ``mcp_token`` with a token for an agent,
``human_api`` with none for a person.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator
from decimal import Decimal

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, update
from tests_helpers import contract_passed, handoff_if_owed

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.verification import FailureCause, Verification
from mycelium_core.models.workflow import CloseEvidence, WorkflowState
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import verifications as ver_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.verifications import (
    AcceptanceCommand,
    CheckReport,
    PossessionCost,
)

AGENT = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
PERSON = {"actor_kind": "human_api"}


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Org:
    def __init__(self, org: uuid.UUID, user: uuid.UUID, states: dict[str, uuid.UUID]) -> None:
        self.org = org
        self.user = user
        self.states = states

    def session(self, who: dict[str, str], worker: uuid.UUID | None = None) -> object:
        """A session as ``who``; ``worker`` is the worker it writes as, which
        a model with a credential of its own names (docs/adr/0115)."""
        return tenant_session(  # type: ignore[call-overload]
            str(self.org), str(self.user), worker_id=worker, **who
        )

    async def worker(
        self, label: str, model: str | None = None, provider: str | None = None
    ) -> uuid.UUID:
        async with self.session(AGENT) as s:  # type: ignore[attr-defined]
            return (
                await workers_svc.open_worker(
                    s,
                    org_id=self.org,
                    actor_id=self.user,
                    label=label,
                    model=model,
                    provider=provider,
                )
            ).id

    async def task(self) -> uuid.UUID:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return (
                await tasks_svc.create_task(s, org_id=self.org, actor_id=self.user, title="w")
            ).id

    async def version(self, task_id: uuid.UUID) -> int:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return (await tasks_svc.get_task(s, org_id=self.org, task_id=task_id)).version

    async def take(self, task_id: uuid.UUID, worker: uuid.UUID) -> None:
        async with self.session(AGENT) as s:  # type: ignore[attr-defined]
            await leases_svc.acquire(
                s, org_id=self.org, actor_id=self.user, task_id=task_id, worker_id=worker
            )

    async def move(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        state: str,
        worker: uuid.UUID | None = None,
        **extra: object,
    ) -> int:
        version = await self.version(task_id)
        async with self.session(who) as s:  # type: ignore[attr-defined]
            await handoff_if_owed(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                into_state_id=self.states[state],
                worker_id=worker,
            )
            return await tasks_svc.set_state(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                expected_version=version,
                state_id=self.states[state],
                worker_id=worker,
                **{
                    **extra,
                    "report": await contract_passed(
                        s, task_id, self.states[state], extra.get("report")
                    ),
                },  # type: ignore[arg-type]
            )

    async def author_hands_in(self, task_id: uuid.UUID, author: uuid.UUID) -> None:
        await self.move(PERSON, task_id, "working")
        await self.take(task_id, author)
        await self.move(AGENT, task_id, "checking", author)

    async def checks(self, task_id: uuid.UUID) -> list[Verification]:
        async with self.session(PERSON) as s:  # type: ignore[attr-defined]
            return await ver_svc.list_for_task(
                s, org_id=self.org, actor_id=self.user, task_id=task_id
            )


async def _org() -> _Org:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="RECORD",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="review", ord=3, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=4, is_terminal=True),
                wf_svc.StateSpec(name="dropped", ord=5, is_terminal=True, closes_work=False),
                wf_svc.StateSpec(
                    name="duplicate",
                    ord=6,
                    is_terminal=True,
                    close_evidence=CloseEvidence.duplicate_of,
                ),
                wf_svc.StateSpec(
                    name="wontfix",
                    ord=7,
                    is_terminal=True,
                    close_evidence=CloseEvidence.person_decision,
                ),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "closed"),
                ("checking", "working"),
                ("checking", "review"),
                ("checking", "dropped"),
                ("checking", "duplicate"),
                ("checking", "wontfix"),
                ("review", "closed"),
                ("closed", "working"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return _Org(r.org_id, r.user_id, {row.name: row.id for row in rows})


REPORT = CheckReport(
    sha="0123456789abcdef0123456789abcdef01234567",
    commands=[
        AcceptanceCommand(command="uv run pytest core/tests", exit_code=0),
        AcceptanceCommand(command="uv run mypy -p mycelium_core", exit_code=0),
    ],
)


# ----- the worker declares its model --------------------------------------


async def test_a_worker_records_the_model_it_declares(_embedder: None) -> None:
    o = await _org()
    async with o.session(AGENT) as s:  # type: ignore[attr-defined]
        w = await workers_svc.open_worker(
            s,
            org_id=o.org,
            actor_id=o.user,
            operation_id="op-1",
            model="  claude-opus-5-5 ",
            provider="anthropic",
        )
        assert (w.model, w.provider) == ("claude-opus-5-5", "anthropic")
        # A retry that names another model does not rewrite the first.
        again = await workers_svc.open_worker(
            s, org_id=o.org, actor_id=o.user, operation_id="op-1", model="other"
        )
        assert again.id == w.id and again.model == "claude-opus-5-5"
        # Nor names one where the first attempt named none: the checks the
        # worker made meanwhile would move into that model's rate.
        anonymous = await workers_svc.open_worker(
            s, org_id=o.org, actor_id=o.user, operation_id="op-2"
        )
        named = await workers_svc.open_worker(
            s, org_id=o.org, actor_id=o.user, operation_id="op-2", model="m", provider="p"
        )
        assert named.id == anonymous.id and (named.model, named.provider) == (None, None)
        bare = await workers_svc.open_worker(s, org_id=o.org, actor_id=o.user, model="   ")
        assert bare.model is None


# ----- one row per check that ends ----------------------------------------


async def test_a_close_from_the_station_is_recorded_whole(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author = await o.worker("author", model="model-a", provider="p")
    checker = await o.worker("checker", model="model-b", provider="q")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, checker)
    await o.move(
        AGENT,
        task_id,
        "closed",
        checker,
        report=REPORT,
        cost=PossessionCost(tokens=1200, credits=Decimal("0.75")),
    )
    [row] = await o.checks(task_id)
    assert row.outcome == "done"
    assert row.checker_class == "model"
    assert (row.worker_id, row.model, row.provider) == (checker, "model-b", "q")
    assert row.author_worker_ids == [author]
    assert row.author_models == ["model-a"]
    assert row.sha == REPORT.sha
    assert row.commands == [c.model_dump() for c in REPORT.commands]
    assert row.cause is None
    assert (row.cost_tokens, row.cost_credits) == (1200, Decimal("0.7500"))
    assert row.held_seconds is not None and row.held_seconds >= 0
    assert (row.from_state_id, row.into_state_id) == (o.states["checking"], o.states["closed"])
    assert row.work_round == 0 and row.reopened_at is None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        diff = (
            await s.execute(
                select(ActivityLog.diff)
                .where(ActivityLog.entity_id == task_id, ActivityLog.action == "set_state")
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
    assert diff["verification_id"] == str(row.id)


async def test_an_agent_sending_work_back_names_why(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("a"), await o.worker("c")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, checker)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, "working", checker)
    assert exc.value.code == MessageCode.TASK_CHECK_REPORT_INVALID
    assert exc.value.params["reason"] == "cause_missing"
    assert await o.checks(task_id) == []
    await o.move(
        AGENT,
        task_id,
        "working",
        checker,
        report=CheckReport(cause=FailureCause.gate, commands=REPORT.commands[:1]),
    )
    [row] = await o.checks(task_id)
    assert (row.outcome, row.cause) == ("todo", "gate")


async def test_a_close_names_no_cause(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("a"), await o.worker("c")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, checker)
    with pytest.raises(DomainError) as exc:
        await o.move(AGENT, task_id, "closed", checker, report=CheckReport(cause=FailureCause.spec))
    assert exc.value.params["reason"] == "cause_on_close"


async def test_a_report_goes_only_on_the_move_that_ends_a_check(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    with pytest.raises(DomainError) as exc:
        await o.move(PERSON, task_id, "working", report=REPORT)
    assert exc.value.params["reason"] == "not_a_check"


async def test_a_cost_is_reported_only_on_ones_own_possession(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    with pytest.raises(DomainError) as exc:
        await o.move(PERSON, task_id, "working", cost=PossessionCost(tokens=5))
    assert exc.value.params["reason"] == "cost_without_possession"
    # Somebody else's possession, which the move ends because its deadline
    # passed, is not the mover's to charge either.
    worker = await o.worker("w")
    await o.take(task_id, worker)
    async with admin_session() as s:
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id)
            .values(expires_at=func.now() - dt.timedelta(hours=1))
        )
    with pytest.raises(DomainError) as exc:
        await o.move(PERSON, task_id, "working", cost=PossessionCost(tokens=5))
    assert exc.value.params["reason"] == "cost_without_possession"
    await o.move(PERSON, task_id, "working")


async def test_each_closing_state_has_its_outcome(_embedder: None) -> None:
    o = await _org()
    author, checker = await o.worker("a"), await o.worker("c")
    other = await o.task()
    dup = await o.task()
    await o.author_hands_in(dup, author)
    await o.take(dup, checker)
    await o.move(AGENT, dup, "duplicate", checker, duplicate_of=other)
    assert [r.outcome for r in await o.checks(dup)] == ["duplicated"]

    drop = await o.task()
    await o.author_hands_in(drop, author)
    from mycelium_core.models.person_decision import DecisionKind
    from mycelium_core.services import person_decisions as decisions_svc

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        decided = await decisions_svc.decide(
            s,
            org_id=o.org,
            actor_id=o.user,
            kind=DecisionKind.wontfix,
            task_ids=[drop],
            reason="drop it",
        )
    await o.take(drop, checker)
    await o.move(AGENT, drop, "wontfix", checker, decision_id=decided.row.id)
    [row] = await o.checks(drop)
    assert (row.outcome, row.decision_id) == ("wontfix", decided.row.id)


async def test_a_person_check_is_recorded_as_a_person(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author = await o.worker("a", model="model-a")
    await o.author_hands_in(task_id, author)
    await o.move(PERSON, task_id, "closed", report=REPORT)
    [row] = await o.checks(task_id)
    assert (row.checker_class, row.worker_id, row.model) == ("person", None, None)
    assert row.checker_identity_id is not None
    assert row.author_worker_ids == [author]
    assert (row.cost_tokens, row.held_seconds) == (None, None)


async def test_a_possession_somebody_else_held_is_not_the_checks_cost(_embedder: None) -> None:
    """A worker's lease in the station ran out and a person closed the task:
    the person's check cost what the person spent, not the dead lease."""
    o = await _org()
    task_id = await o.task()
    author, idle = await o.worker("a"), await o.worker("idle")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, idle)
    async with admin_session() as s:
        await s.execute(
            update(TaskLease)
            .where(TaskLease.task_id == task_id, TaskLease.released_at.is_(None))
            .values(expires_at=func.now() - dt.timedelta(hours=1))
        )
    await o.move(PERSON, task_id, "closed")
    [row] = await o.checks(task_id)
    assert (row.checker_class, row.held_seconds, row.cost_tokens) == ("person", None, None)


async def test_moves_that_end_no_check_write_nothing(_embedder: None) -> None:
    """A station to another station passes the work on; a final state that
    closes nothing is neither a pass nor a failure."""
    o = await _org()
    author = await o.worker("a")
    one, two = await o.task(), await o.task()
    for t in (one, two):
        await o.author_hands_in(t, author)
    await o.move(PERSON, one, "review")
    await o.move(PERSON, two, "dropped")
    assert await o.checks(one) == [] and await o.checks(two) == []
    await o.move(PERSON, one, "closed")
    assert [r.outcome for r in await o.checks(one)] == ["done"]


# ----- a reopen points at the check that closed ---------------------------


async def test_a_reopen_is_written_on_the_check_that_closed(_embedder: None) -> None:
    o = await _org()
    task_id = await o.task()
    author, checker = await o.worker("a"), await o.worker("c")
    await o.author_hands_in(task_id, author)
    await o.take(task_id, checker)
    await o.move(AGENT, task_id, "closed", checker, report=REPORT)
    [closed] = await o.checks(task_id)
    await o.move(PERSON, task_id, "working")
    [reopened] = await o.checks(task_id)
    assert reopened.id == closed.id and reopened.reopened_at is not None
    assert reopened.reopened_by_identity_id is not None
    assert reopened.reopen_cause == "reopen"
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        diff = (
            await s.execute(
                select(ActivityLog.diff)
                .where(ActivityLog.entity_id == task_id, ActivityLog.action == "set_state")
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
    assert diff["reopens_verification_id"] == str(closed.id)
    # The second round is checked and closed again: a new row, not reopened.
    second = await o.worker("c2")
    await o.take(task_id, author)
    await o.move(AGENT, task_id, "checking", author)
    await o.take(task_id, second)
    await o.move(AGENT, task_id, "closed", second)
    rows = await o.checks(task_id)
    assert [(r.work_round, r.reopened_at is None) for r in rows] == [(0, False), (1, True)]


@pytest.mark.parametrize("mover", ["person_default", "person_project", "model_project"])
async def test_a_reopen_by_a_change_of_workflow_is_written_too(_embedder: None, mover: str) -> None:
    """Work a check closed into a state that closes it without ending the
    workflow (shipped, then deployed) comes back when a person makes the
    default a workflow without that state: the task is realigned into its
    initial state, which reopens the round, and the check that closed it
    says so (second verification of 17559804): as a reconfiguration when a
    person changed the workflow, the default or the task's project, as a
    reopen when a model moved the task to a project with another workflow
    (only a person edits a workflow; seventh verification of 17559804)."""
    by_a_model = mover == "model_project"
    by_project = mover != "person_default"

    async def workflow(
        name: str,
        states: list[wf_svc.StateSpec],
        arcs: list[tuple[str, str]],
        default: bool = True,
    ):
        async with o.session(PERSON) as s:  # type: ignore[attr-defined]
            w = await wf_svc.create_workflow(
                s,
                org_id=o.org,
                actor_id=o.user,
                name=f"{name}-{uuid.uuid4().hex[:8]}",
                states=states,
                transitions=arcs,
            )
            if default:
                await wf_svc.set_default_workflow(
                    s, org_id=o.org, actor_id=o.user, workflow_id=w.id
                )
            else:
                await _project_with(s, w.id)
            rows = (
                (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
                .scalars()
                .all()
            )
        return {row.name: row.id for row in rows}

    projects: list[uuid.UUID] = []

    async def _project_with(s: object, workflow_id: uuid.UUID) -> None:
        from mycelium_core.models.project_profile import ProjectProfile
        from mycelium_core.services.taxonomy import create_project

        project = await create_project(s, org_id=o.org, actor_id=o.user, name="plain-project")  # type: ignore[arg-type]
        version = (
            await s.execute(  # type: ignore[attr-defined]
                select(ProjectProfile.version).where(ProjectProfile.tag_id == project.id)
            )
        ).scalar_one()
        await wf_svc.set_project_workflow(
            s,  # type: ignore[arg-type]
            org_id=o.org,
            actor_id=o.user,
            project_tag_id=project.id,
            workflow_id=workflow_id,
            expected_version=version,
        )
        projects.append(project.id)

    o = await _org()
    shipping = _Org(
        o.org,
        o.user,
        await workflow(
            "shipping",
            [
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="shipped", ord=3, closes_work=True),
                wf_svc.StateSpec(name="deployed", ord=4, is_terminal=True),
            ],
            [
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "working"),
                ("checking", "shipped"),
                ("shipped", "deployed"),
            ],
        ),
    )
    task_id = await shipping.task()
    author, checker = await shipping.worker("a"), await shipping.worker("c")
    await shipping.author_hands_in(task_id, author)
    await shipping.take(task_id, checker)
    await shipping.move(AGENT, task_id, "shipped", checker, report=REPORT)
    [closed] = await shipping.checks(task_id)
    assert closed.outcome == "done" and closed.reopened_at is None
    await workflow(
        "plain",
        [
            wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
            wf_svc.StateSpec(name="done", ord=1, is_terminal=True),
        ],
        [("queued", "done")],
        default=not by_project,
    )
    if by_project:
        mover_worker = await shipping.worker("mover") if by_a_model else None
        who = AGENT if by_a_model else PERSON
        async with o.session(who, mover_worker) as s:  # type: ignore[attr-defined]
            await tasks_svc.attach_tag(
                s, org_id=o.org, actor_id=o.user, task_id=task_id, tag_id=projects[0]
            )
    [reopened] = await shipping.checks(task_id)
    assert reopened.id == closed.id and reopened.reopened_at is not None
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        diff = (
            await s.execute(
                select(ActivityLog.diff)
                .where(ActivityLog.entity_id == task_id, ActivityLog.action == "set_state")
                .order_by(ActivityLog.ts.desc(), ActivityLog.id.desc())
                .limit(1)
            )
        ).scalar_one()
    assert diff["cause"] == ("project_moved" if by_project else "default_workflow_changed")
    assert diff["reopens_verification_id"] == str(closed.id)
    # A person changed the workflow: a reconfiguration, recorded, and left out
    # of the rate of escaped defects, closed and reopened alike (sixth
    # verification of 17559804).
    assert reopened.reopen_cause == ("reopen" if by_a_model else "reconfiguration")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rates = await ver_svc.escape_rates(s, org_id=o.org, actor_id=o.user)
    assert [(r.closed, r.reopened) for r in rates] == ([(1, 1)] if by_a_model else [])


# ----- the rate of escaped defects ----------------------------------------


async def test_the_escape_rate_is_a_query_over_the_record(_embedder: None) -> None:
    o = await _org()
    author = await o.worker("a", model="model-a", provider="p")
    same = await o.worker("s", model="model-a", provider="p")
    other = await o.worker("o", model="model-b", provider="q")
    anon = await o.worker("n")

    async def close(checker: uuid.UUID, *, reopen: bool, by: uuid.UUID = author) -> None:
        t = await o.task()
        await o.author_hands_in(t, by)
        await o.take(t, checker)
        await o.move(AGENT, t, "closed", checker)
        if reopen:
            await o.move(PERSON, t, "working")

    await close(same, reopen=True)
    # An author that declared no model: whether the checker is independent of
    # it is not known, and not claimed.
    await close(other, reopen=False, by=anon)
    await close(same, reopen=False)
    await close(other, reopen=False)
    await close(other, reopen=False)
    await close(anon, reopen=True)
    # A failed check closes nothing and is not in the denominator.
    t = await o.task()
    await o.author_hands_in(t, author)
    await o.take(t, other)
    await o.move(AGENT, t, "working", other, report=CheckReport(cause=FailureCause.implementation))

    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        rates = await ver_svc.escape_rates(s, org_id=o.org, actor_id=o.user)
    got = {(r.model, r.same_model): (r.closed, r.reopened, r.rate) for r in rates}
    assert got == {
        ("model-a", True): (2, 1, 0.5),
        ("model-b", False): (2, 0, 0.0),
        ("model-b", None): (1, 0, 0.0),
        (None, None): (1, 1, 1.0),
    }
    assert {r.checker_class for r in rates} == {"model"}
