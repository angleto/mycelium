"""The task's contract as a commitment, and the verdict's two lists
(migration 0104, docs/adr/0124, theory/README.md slice 9).

Each test names the theorem of theory/Close.sym it exercises. The sessions
are opened with the kinds the real adapters publish, as in
``test_task_close_check``: ``mcp_token`` with a subject for a model,
``human_api`` with none for a person, ``human_telegram`` for a turn the
server hosts.

The red perturbations the task asked for were run against the code with the
guard removed, and what they printed is recorded beside each test that
catches them (``Observed red``).
"""

from __future__ import annotations

import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession
from tests_helpers import handoff_if_owed, host_worker, hosted_kind, leave_handoff

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.contract import AssertionKind, TaskCommitment, TaskContractRevision
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task import Task
from mycelium_core.models.verification import FailureCause, Verification, VerificationOutcome
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import authorship, contracts
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import decision_requests as decisions_svc
from mycelium_core.services import escalations as escalations_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.decision_requests import OptionIn, RequestIn
from mycelium_core.services.verifications import (
    AcceptanceCommand,
    AssertionOutcome,
    AssertionResult,
    Attack,
    AttackKind,
    CheckReport,
    CriterionJudgment,
    CriterionVerdict,
    check_report,
)

AGENT = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
PERSON = {"actor_kind": "human_api"}
TELEGRAM = {"actor_kind": "human_telegram"}
BASE = "0123456789abcdef0123456789abcdef01234567"
PASS = AssertionOutcome.pass_

# The check of the one assertion of a prose task's contract.
ONE_PASSES = CheckReport(assertions=[AssertionResult(number=1, outcome=PASS)])

CONTRACT = contracts.ContractIn(
    assertions=[
        contracts.ContractAssertion(
            number=1, kind=AssertionKind.command, statement="the suite passes", command="make test"
        ),
        contracts.ContractAssertion(
            number=2, kind=AssertionKind.judgment, statement="the page reads as designed"
        ),
    ]
)


def _owner_sql(org: uuid.UUID, stmt: str, params: dict[str, Any]) -> None:
    """Write as the tables' owner in the workspace, triggers on: the
    database's rules hold whoever writes."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as c:
            c.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
            c.execute(text(stmt), params)
    finally:
        engine.dispose()


class _Org:
    def __init__(self, org: uuid.UUID, user: uuid.UUID, states: dict[str, uuid.UUID]) -> None:
        self.org, self.user, self.states = org, user, states

    @asynccontextmanager
    async def session(
        self, who: dict[str, str], worker: uuid.UUID | None = None, hosted: bool = False
    ) -> AsyncIterator[AsyncSession]:
        async with tenant_session(  # type: ignore[call-overload]
            str(self.org), str(self.user), worker_id=worker, **who
        ) as s:
            kind = hosted_kind(who.get("actor_kind"))
            if hosted and kind is not None:
                await host_worker(s, self.org, self.user, kind, uuid.uuid4().hex)
            yield s

    async def worker(self, label: str) -> uuid.UUID:
        async with self.session(AGENT) as s:
            return (
                await workers_svc.open_worker(s, org_id=self.org, actor_id=self.user, label=label)
            ).id

    async def task(self) -> uuid.UUID:
        async with self.session(PERSON) as s:
            return (
                await tasks_svc.create_task(
                    s, org_id=self.org, actor_id=self.user, title="w", description="Make it so."
                )
            ).id

    async def take(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        worker: uuid.UUID | None,
        base_sha: str | None = None,
        repository: str | None = None,
    ) -> None:
        async with self.session(who, worker) as s:
            await leases_svc.acquire(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                worker_id=worker,
                base_sha=base_sha,
                repository=repository,
            )

    async def move(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        state: str,
        worker: uuid.UUID | None = None,
        report: CheckReport | None = None,
    ) -> None:
        async with self.session(who, worker, hosted=worker is None) as s:
            version = (await tasks_svc.get_task(s, org_id=self.org, task_id=task_id)).version
            await handoff_if_owed(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                into_state_id=self.states[state],
                worker_id=worker,
            )
            await tasks_svc.set_state(
                s,
                org_id=self.org,
                actor_id=self.user,
                task_id=task_id,
                expected_version=version,
                state_id=self.states[state],
                worker_id=worker,
                report=report,
            )

    async def revise(
        self,
        who: dict[str, str],
        task_id: uuid.UUID,
        worker: uuid.UUID | None = None,
        contract: contracts.ContractIn = CONTRACT,
    ) -> TaskContractRevision:
        async with self.session(who, worker) as s:
            return await contracts.revise(
                s, org_id=self.org, actor_id=self.user, task_id=task_id, contract=contract
            )

    async def commitments(self, task_id: uuid.UUID) -> list[TaskCommitment]:
        async with self.session(PERSON) as s:
            return list(
                (
                    await s.execute(
                        select(TaskCommitment)
                        .where(TaskCommitment.task_id == task_id)
                        .order_by(TaskCommitment.check_round)
                    )
                )
                .scalars()
                .all()
            )

    async def handed_in(self, task_id: uuid.UUID, author: uuid.UUID, **base: str) -> None:
        """The author takes the task, works it and hands it to the station."""
        await self.move(PERSON, task_id, "working")
        await self.take(AGENT, task_id, author, **base)
        await self.move(AGENT, task_id, "checking", author)

    async def check(
        self, task_id: uuid.UUID, checker: uuid.UUID, state: str, report: CheckReport
    ) -> None:
        await self.take(AGENT, task_id, checker)
        await self.move(AGENT, task_id, state, checker, report)


async def _org() -> _Org:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CONTRACT",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            name=f"contract-{uuid.uuid4().hex[:8]}",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="checking", ord=2, checks_work=True),
                wf_svc.StateSpec(name="closed", ord=3, is_terminal=True),
                wf_svc.StateSpec(name="dropped", ord=4, is_terminal=True, closes_work=False),
            ],
            transitions=[
                ("queued", "working"),
                ("working", "checking"),
                ("checking", "closed"),
                ("checking", "working"),
                ("working", "dropped"),
                ("queued", "dropped"),
            ],
        )
        await wf_svc.set_default_workflow(s, org_id=r.org_id, actor_id=r.user_id, workflow_id=w.id)
        rows = (
            (await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id)))
            .scalars()
            .all()
        )
    return _Org(r.org_id, r.user_id, {row.name: row.id for row in rows})


# ----- readiness and the detach ------------------------------------------


async def test_a_model_takes_only_a_task_with_a_contract() -> None:
    """A task a model wrote with no assertions is not taken by a model, nor
    handed out by the queue; a person's prose task is, and so is the model's
    task once it has a contract (theory/Pull.sym, readiness)."""
    o = await _org()
    author, taker = await o.worker("author"), await o.worker("taker")
    async with o.session(PERSON) as s:
        minted = await tokens_svc.mint(s, org_id=o.org, actor_id=o.user, name="writer")
        by_model = (
            await tasks_svc.create_task(
                s, org_id=o.org, actor_id=o.user, title="w", created_by_token_id=minted.token.id
            )
        ).id
    with pytest.raises(ConflictError) as refused:
        await o.take(AGENT, by_model, taker)
    assert refused.value.code == MessageCode.TASK_CONTRACT_MISSING
    async with o.session(AGENT, taker) as s:
        with pytest.raises(Exception) as empty:
            await leases_svc.pull(
                s, org_id=o.org, actor_id=o.user, state_id=o.states["queued"], worker_id=taker
            )
    assert getattr(empty.value, "code", None) == MessageCode.LEASE_QUEUE_EMPTY
    await o.revise(AGENT, by_model, author)
    await o.take(AGENT, by_model, taker)
    prose = await o.task()
    await o.take(AGENT, prose, author)


async def test_the_take_freezes_the_contract_and_the_base() -> None:
    """The take outside a station detaches the attempt: the revision in
    force, the base commit and the repository are frozen (Close.sym
    ``CCREATE_OK``, ``CDETACH``); a prose task gets its one judgment, read
    from its description. A later attempt of the round keeps the base, and a
    take naming another is refused."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author, base_sha=BASE.upper()[:12], repository="git@example:repo")
    (c,) = await o.commitments(t)
    assert (c.state, c.contract_revision, c.base_sha) == ("detached", 1, BASE[:12])
    assert c.repository == "git@example:repo"
    async with o.session(PERSON) as s:
        rev = await contracts.in_force(s, task_id=t)
    assert rev is not None and rev.author_class == "system"
    assert rev.assertions == [
        {"number": 1, "kind": "judgment", "statement": "Make it so.", "command": None}
    ]
    await o.check(t, checker, "working", CheckReport(cause=FailureCause.implementation))
    with pytest.raises(ConflictError) as refused:
        await o.take(AGENT, t, author, base_sha="fedcba9876543")
    assert refused.value.code == MessageCode.TASK_CONTRACT_BASE_CONFLICT
    await o.take(AGENT, t, author)
    first, second = await o.commitments(t)
    assert (first.state, second.state, second.base_sha) == ("violated", "detached", BASE[:12])


# ----- CONTRACT_FROZEN -----------------------------------------------------


async def test_contract_frozen_no_author_revises_and_no_editor_closes() -> None:
    """Close.sym, ``CONTRACT_FROZEN``: after the detach an author of the round
    does not revise the contract; a person does, and so does a worker that
    is no author, which then does not close the attempt; another closes it.
    Each revision is a step of the commitment the model allows
    (``CSTEP_KEEPS``, ``CEDITP`` and ``CEDITM``).

    Observed red on 2026-12-18 with the refusal in ``contracts.revise``
    disabled (``if why is not None`` made false): ``Failed: DID NOT RAISE
    <class 'mycelium_core.errors.ForbiddenError'>`` at the author's revision
    (perturbation: the author model editing the contract after the
    detach)."""
    o = await _org()
    author, editor, checker = [await o.worker(n) for n in ("author", "editor", "checker")]
    t = await o.task()
    await o.revise(PERSON, t)
    await o.handed_in(t, author)
    with pytest.raises(ForbiddenError) as refused:
        await o.revise(AGENT, t, author)
    assert refused.value.code == MessageCode.TASK_CONTRACT_FROZEN
    assert refused.value.params["reason"] == "author"
    await o.revise(PERSON, t)
    edited = await o.revise(AGENT, t, editor)
    assert (edited.revision, edited.author_class, edited.worker_id) == (3, "model", editor)
    report = CheckReport(
        assertions=[
            AssertionResult(number=1, exit_code=0, command="make test", checked_count=12),
            AssertionResult(number=2, outcome=PASS, note="as designed"),
        ]
    )
    await o.take(AGENT, t, editor)
    with pytest.raises(ForbiddenError) as editor_refused:
        await o.move(AGENT, t, "closed", editor, report)
    assert editor_refused.value.code == MessageCode.TASK_CHECK_CONTRACT_EDITOR
    async with o.session(AGENT, editor) as s:
        await leave_handoff(s, org_id=o.org, actor_id=o.user, task_id=t, worker_id=editor)
        await leases_svc.release(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=t,
            reason=leases_svc.LeaseRelease.explicit,
            worker_id=editor,
        )
    await o.check(t, checker, "closed", report)
    (c,) = await o.commitments(t)
    assert (c.state, c.contract_revision) == ("satisfied", 1)
    async with o.session(PERSON) as s:
        v = (await s.execute(select(Verification).where(Verification.task_id == t))).scalar_one()
    assert (v.contract_revision, v.commitment_id) == (3, c.id)


# ----- the commitment's states -----------------------------------------------


async def test_violated_only_from_detached_and_terminal_is_final() -> None:
    """Close.sym, ``VIOLATED_ONLY_FROM_DETACHED``, ``TERMINAL_IS_FINAL`` and
    ``TERMINAL_STAYS``: the database refuses, whoever writes, a commitment
    violated from conditional and any exit from an ending state; and every
    step of the code below lands in a state the model allows (``CSTEP_KEEPS``,
    ``CRUN_KEEPS``): detached by the take, pending while a person is asked and
    detached again when answered, satisfied by a close, violated by a
    send-back, expired or terminated by a final state that closes nothing."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author)
    await o.check(t, checker, "working", CheckReport(cause=FailureCause.gate))
    await o.take(AGENT, t, author)
    async with o.session(AGENT, author) as s:
        await escalations_svc.escalate(
            s,
            org_id=o.org,
            actor_id=o.user,
            task_id=t,
            reason=EscalationReason.scope,
            request=RequestIn(
                context="The task would split in two.",
                question="Which part is done first?",
                options=[
                    OptionIn(label="The backend first", consequence="The page waits a day."),
                    OptionIn(label="The page first", consequence="The backend is stubbed."),
                ],
                recommended="The backend first",
                recommendation="The page needs its data.",
                admits_other=True,
            ),
            worker_id=author,
        )
    states = [c.state for c in await o.commitments(t)]
    assert states == ["violated", "pending"]
    async with o.session(PERSON) as s:
        esc = await escalations_svc.open_for(s, task_id=t)
        assert esc is not None
        question = await decisions_svc.of_escalation(s, esc.id)
        await decisions_svc.answer(
            s,
            org_id=o.org,
            actor_id=o.user,
            request_id=question.id,
            digest=question.digest,
            label="The backend first",
        )
    assert [c.state for c in await o.commitments(t)] == ["violated", "detached"]
    await o.move(PERSON, t, "dropped")
    assert [c.state for c in await o.commitments(t)] == ["violated", "terminated"]

    nobody_took = await o.task()
    await o.revise(PERSON, nobody_took)
    await o.move(PERSON, nobody_took, "dropped")
    assert [c.state for c in await o.commitments(nobody_took)] == ["expired"]

    for stmt, task in (
        (
            "UPDATE task_commitments SET state = 'detached' "
            "WHERE task_id = :t AND state = 'violated'",
            t,
        ),
        ("UPDATE task_commitments SET state = 'violated' WHERE task_id = :t", nobody_took),
    ):
        with pytest.raises(DBAPIError, match="ending state has no exit"):
            _owner_sql(o.org, stmt, {"t": task})
    fresh = await o.task()
    await o.revise(PERSON, fresh)
    with pytest.raises(DBAPIError, match="cannot go from conditional to violated"):
        _owner_sql(
            o.org,
            "UPDATE task_commitments SET state = 'violated', detached_at = now() "
            "WHERE task_id = :t",
            {"t": fresh},
        )
    second = await o.task()
    await o.take(AGENT, second, author, base_sha=BASE)
    with pytest.raises(DBAPIError, match="what the detach froze is not rewritten"):
        _owner_sql(
            o.org,
            "UPDATE task_commitments SET base_sha = 'abcdef1' WHERE task_id = :t",
            {"t": second},
        )


# ----- the verdict -------------------------------------------------------------


async def test_failed_check_never_closes() -> None:
    """Close.sym, ``FAILED_CHECK_NEVER_CLOSES``: a close with an assertion of
    the contract found failed is refused, whoever closes, and so is one
    whose command assertion exited other than 0; the send-back is recorded,
    and the commitment violated.

    Observed red on 2026-12-18 with the refusal of a failed or inconclusive
    assertion disabled in ``verifications.check_report`` (perturbation: a
    check with a failed assertion closing): ``Failed: DID NOT RAISE <class
    'mycelium_core.errors.DomainError'>``."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.revise(PERSON, t)
    await o.handed_in(t, author)
    for failed, other in (
        (
            AssertionResult(number=2, outcome=AssertionOutcome.fail, note="the page is off"),
            AssertionResult(number=1, exit_code=0, command="make test"),
        ),
        (
            AssertionResult(number=1, exit_code=1, command="make test"),
            AssertionResult(number=2, outcome=PASS),
        ),
    ):
        await o.take(AGENT, t, checker)
        with pytest.raises(DomainError) as refused:
            await o.move(AGENT, t, "closed", checker, CheckReport(assertions=[failed, other]))
        assert refused.value.code == MessageCode.TASK_CHECK_ASSERTION_NOT_PASSED
        assert refused.value.params == {"number": failed.number, "outcome": "fail"}
    with pytest.raises(DomainError):
        check_report(
            CheckReport(assertions=[AssertionResult(number=1, outcome=AssertionOutcome.fail)]),
            outcome=VerificationOutcome.done,
            caller=caller_svc.Caller(
                cls=caller_svc.CallerClass.person, kind="human_api", subject_id=None
            ),
        )
    await o.move(
        AGENT,
        t,
        "working",
        checker,
        CheckReport(
            assertions=[AssertionResult(number=2, outcome=AssertionOutcome.fail)],
            cause=FailureCause.implementation,
        ),
    )
    (c,) = await o.commitments(t)
    assert c.state == "violated"


async def test_inconclusive_and_unchecked_never_close() -> None:
    """Close.sym, ``INCONCLUSIVE_NEVER_CLOSES`` and
    ``UNCHECKED_NEVER_CLOSES``: an inconclusive assertion does not close,
    nor does a model's close leaving an assertion of the contract unreported;
    a send-back with an inconclusive one names cause spec, which returns the
    task to a person."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.revise(PERSON, t)
    await o.handed_in(t, author)
    await o.take(AGENT, t, checker)
    unsure = AssertionResult(number=2, outcome=AssertionOutcome.inconclusive)
    with pytest.raises(DomainError) as refused:
        await o.move(
            AGENT,
            t,
            "closed",
            checker,
            CheckReport(assertions=[AssertionResult(number=1, exit_code=0), unsure]),
        )
    assert refused.value.code == MessageCode.TASK_CHECK_ASSERTION_NOT_PASSED
    with pytest.raises(DomainError) as missing:
        await o.move(
            AGENT,
            t,
            "closed",
            checker,
            CheckReport(assertions=[AssertionResult(number=1, exit_code=0)]),
        )
    assert missing.value.code == MessageCode.TASK_CHECK_ASSERTIONS_MISSING
    with pytest.raises(DomainError) as not_spec:
        await o.move(
            AGENT,
            t,
            "working",
            checker,
            CheckReport(assertions=[unsure], cause=FailureCause.implementation),
        )
    assert not_spec.value.params["reason"] == "inconclusive_needs_spec"


async def test_attack_exit_exact_and_an_expected_red_closes() -> None:
    """Close.sym, ``ATTACK_EXIT_EXACT`` and ``EXPECTED_RED_ATTACK_CLOSES``:
    an attack closes only with the exit code it expected, exactly (1 is not
    2), a mutant only with its clean run green; an attack expected red that
    exits red closes, and a red command left in ``commands`` does not."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author)
    await o.take(AGENT, t, checker)
    wrong = Attack(
        kind=AttackKind.perturbation, command="pytest -k broken", expected_exit=1, exit_code=2
    )
    with pytest.raises(DomainError) as refused:
        await o.move(
            AGENT, t, "closed", checker, ONE_PASSES.model_copy(update={"attacks": [wrong]})
        )
    assert refused.value.code == MessageCode.TASK_CHECK_ATTACK_EXIT
    assert refused.value.params == {"position": 1, "expected": 1, "got": 2}
    bare_mutant = Attack(kind=AttackKind.mutant, command="pytest", expected_exit=1, exit_code=1)
    with pytest.raises(DomainError) as no_clean:
        await o.move(
            AGENT, t, "closed", checker, ONE_PASSES.model_copy(update={"attacks": [bare_mutant]})
        )
    assert no_clean.value.params["reason"] == "mutant_clean_missing"
    red = AcceptanceCommand(command="grep -r TODO src", exit_code=1)
    with pytest.raises(DomainError) as red_left:
        await o.move(AGENT, t, "closed", checker, ONE_PASSES.model_copy(update={"commands": [red]}))
    assert red_left.value.code == MessageCode.TASK_CHECK_RED_ON_CLOSE
    killed = Attack(
        kind=AttackKind.mutant,
        command="pytest core/tests",
        expected_exit=1,
        exit_code=1,
        clean=AcceptanceCommand(command="pytest core/tests", exit_code=0, checked_count=40),
    )
    absent = Attack(
        kind=AttackKind.absence, command="grep -r TODO src", expected_exit=1, exit_code=1
    )
    await o.move(
        AGENT, t, "closed", checker, ONE_PASSES.model_copy(update={"attacks": [killed, absent]})
    )
    (c,) = await o.commitments(t)
    assert c.state == "satisfied"


async def test_verdict_zero_count_never_closes() -> None:
    """Close.sym, ``VERDICT_ZERO_COUNT_NEVER_CLOSES`` and
    ``VEND_REFINES_CEND``: the two lists refine the guard on what a command
    examined, so a command assertion, a rerun base test or a mutant's clean
    run that examined nothing still stops the close."""
    person = caller_svc.Caller(cls=caller_svc.CallerClass.person, kind="human_api", subject_id=None)
    for report in (
        CheckReport(assertions=[AssertionResult(number=1, exit_code=0, checked_count=0)]),
        CheckReport(base_tests=[AcceptanceCommand(command="pytest", exit_code=5)]),
        CheckReport(
            attacks=[
                Attack(
                    kind=AttackKind.mutant,
                    command="pytest",
                    expected_exit=1,
                    exit_code=1,
                    clean=AcceptanceCommand(command="pytest -k x", exit_code=0, checked_count=0),
                )
            ]
        ),
    ):
        with pytest.raises(DomainError) as refused:
            check_report(report, outcome=VerificationOutcome.done, caller=person)
        assert refused.value.code in (
            MessageCode.TASK_CHECK_COUNTED_NOTHING,
            MessageCode.TASK_CHECK_BASE_RED,
        )


# ----- CRITERION_CHANGE_JUDGED -----------------------------------------------


@pytest.mark.parametrize(
    ("path", "criterion"),
    [
        ("core/tests/test_x.py", True),
        ("web/src/app/Page.test.tsx", True),
        ("pyproject.toml", True),
        (".github/workflows/ci.yml", True),
        ("deploy/Makefile", True),
        ("theory/check.sh", True),
        ("core/src/mycelium_core/services/contracts.py", False),
        ("docs/adr/0124-x.md", False),
    ],
)
def test_criterion_paths(path: str, criterion: bool) -> None:
    assert contracts.is_criterion(path) is criterion


async def test_criterion_change_judged() -> None:
    """Close.sym, ``CRITERION_CHANGE_JUDGED``: a round with a frozen base
    closes only on a report of the sha, the base tests rerun and the paths
    changed, and only once each test, gate or measurement configuration among
    them is judged; gaming never closes; after two send-backs a legitimate
    change carries a reason.

    Observed red on 2026-12-18 with the ``unjudged`` refusal disabled in
    ``contracts.check_close`` (perturbation: a round touching a test closing
    without judgment): ``Failed: DID NOT RAISE <class
    'mycelium_core.errors.DomainError'>``."""
    o = await _org()
    author, checker = await o.worker("author"), await o.worker("checker")
    t = await o.task()
    await o.handed_in(t, author, base_sha=BASE)
    await o.take(AGENT, t, checker)
    base = {
        "sha": "abcdef12345",
        "base_tests": [AcceptanceCommand(command="pytest", exit_code=0, checked_count=900)],
        "changed_paths": ["core/src/a.py", "core/tests/test_a.py"],
    }
    with pytest.raises(DomainError) as no_base:
        await o.move(AGENT, t, "closed", checker, ONE_PASSES)
    assert no_base.value.params["reason"] == "base_report_missing"
    with pytest.raises(DomainError) as unjudged:
        await o.move(AGENT, t, "closed", checker, ONE_PASSES.model_copy(update=base))
    assert unjudged.value.code == MessageCode.TASK_CHECK_CRITERION_UNJUDGED
    gaming = CriterionJudgment(path="core/tests/test_a.py", verdict=CriterionVerdict.gaming)
    with pytest.raises(DomainError) as gamed:
        await o.move(
            AGENT,
            t,
            "closed",
            checker,
            ONE_PASSES.model_copy(update={**base, "criteria": [gaming]}),
        )
    assert gamed.value.code == MessageCode.TASK_CHECK_CRITERION_GAMING
    legit = CriterionJudgment(path="core/tests/test_a.py", verdict=CriterionVerdict.legitimate)
    report = ONE_PASSES.model_copy(update={**base, "criteria": [legit]})
    async with o.session(AGENT, checker) as s:
        task = (await s.execute(select(Task).where(Task.id == t))).scalar_one()
        caller = await caller_svc.current(s)
        with pytest.raises(DomainError) as short:
            await contracts.check_close(
                s,
                task=task,
                report=report,
                outcome=VerificationOutcome.done,
                caller=caller,
                worker_id=checker,
                send_backs=contracts.STRICT_AFTER_SEND_BACKS,
            )
        assert short.value.params["reason"] == "criterion_reason_short"
    await o.move(AGENT, t, "closed", checker, report)
    (c,) = await o.commitments(t)
    assert c.state == "satisfied"


# ----- NO_OTHER_GOES_TO_PERSON ------------------------------------------------


async def test_no_other_goes_to_person() -> None:
    """Close.sym, ``NO_OTHER_GOES_TO_PERSON``, ``NEEDSP_CLOSES_NOTHING`` and
    ``RU_NEEDS_PERSON``: when every principal that can check worked in the
    round with no worker of its own, no worker is left that is not an author,
    and the round waits for a person instead of sitting in the station.
    Here the workspace's one member's turn, hosted by the server, did the
    work: every worker the member can open is an author.

    Observed red on 2026-12-18 against the view of migration 0075 put back
    (perturbation: a check with no non-author staying stuck): ``assert
    (False)`` at ``assert needs and author``, the round not listed
    as a person's."""
    o = await _org()
    checker = await o.worker("checker")
    t = await o.task()
    await o.move(PERSON, t, "working")
    await o.move(TELEGRAM, t, "checking")
    async with o.session(PERSON) as s:
        needs = (
            await s.execute(select(authorship.round_needs_person()).where(Task.id == t))
        ).scalar_one()
        author = (
            await s.execute(select(authorship.round_author(checker)).where(Task.id == t))
        ).scalar_one()
        waiting = await escalations_svc.waiting_for_a_person(s, org_id=o.org, actor_id=o.user)
    assert needs and author
    assert t in {task.id for task, _, _ in waiting}
    await o.take(AGENT, t, checker)
    with pytest.raises(ConflictError) as refused:
        # No model took the round, so nothing detached and no contract was
        # written: the report has no assertion to name.
        await o.move(AGENT, t, "closed", checker, CheckReport())
    assert refused.value.code == MessageCode.TASK_CLOSE_NEEDS_PERSON
    other = await o.task()
    worker = await o.worker("worker")
    await o.handed_in(other, worker)
    async with o.session(PERSON) as s:
        assert not (
            await s.execute(select(authorship.round_needs_person()).where(Task.id == other))
        ).scalar_one()


# ----- the register ------------------------------------------------------------

_REGISTER = Path(__file__).with_name("red_closes_2026_12.json")


def test_the_registers_red_closes_rewritten_in_two_lists_close() -> None:
    """The closes models made from 8 to 16 December 2026 with a command that
    did not exit 0 (40 of 77, read from task_check_log on 2026-12-18, the
    command text left out), rewritten in the two lists: each red command an
    attack expecting the code it exited with, the green ones kept, the one
    assertion of a prose task's contract passed. None is refused
    (``EXPECTED_RED_ATTACK_CLOSES``); left as they were recorded, each is."""
    register = json.loads(_REGISTER.read_text(encoding="utf-8"))
    assert len(register["checks"]) == 40 and register["closes_by_models"] == 77
    model = caller_svc.Caller(cls=caller_svc.CallerClass.agent, kind="mcp_token", subject_id=None)
    for check in register["checks"]:
        commands = [
            AcceptanceCommand(command=f"command {n}", **c)
            for n, c in enumerate(check["commands"], start=1)
        ]
        with pytest.raises(DomainError) as as_recorded:
            check_report(
                CheckReport(commands=commands), outcome=VerificationOutcome.done, caller=model
            )
        assert as_recorded.value.code == MessageCode.TASK_CHECK_RED_ON_CLOSE, check["verification"]
        rewritten = CheckReport(
            assertions=[AssertionResult(number=1, outcome=PASS)],
            commands=[c for c in commands if c.exit_code == 0],
            attacks=[
                Attack(
                    kind=AttackKind.absence,
                    command=c.command,
                    expected_exit=c.exit_code,
                    exit_code=c.exit_code,
                    checked_count=c.checked_count,
                )
                for c in commands
                if c.exit_code != 0
            ],
        )
        check_report(rewritten, outcome=VerificationOutcome.done, caller=model)
