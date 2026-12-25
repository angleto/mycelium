"""A task's contract and the commitment each attempt at it makes (migration
0104, docs/adr/0124, theory/Close.sym ``CSTEP`` and ``VEND``).

The contract says what "done" means for a task, as numbered assertions: each
binds an acceptance command, passing when it exits 0, or is a judgment the
checker decides. A task a person wrote in prose has a contract all the same,
of one judgment: the acceptance its description states (:func:`ready`).

Each attempt (``tasks.check_round``) makes a commitment. It is conditional
while nobody has taken the work, and detached by the first take outside a
checking station (:func:`detach`), which freezes the contract in force and
the base commit and repository the work starts from. After it, an author of
the round does not revise the contract (:func:`revise`, ``CONTRACT_FROZEN``),
and a worker that revised it does not close the attempt
(:func:`check_close`). A check that ends the attempt ends the commitment
(:func:`end_check`): satisfied by a close, violated by a send-back. A move
into a final state that closes nothing ends it too (:func:`end_by_move`):
expired when nobody took the work, terminated otherwise. Pending, while a
person is asked, is the database's: an escalation opened or resolved moves
it (trigger ``task_commitments_follow_escalation``).

What it does not cover: an author revising the contract under a second
worker it opened as another principal (``authorship.round_author`` cannot
see that either, docs/adr/0102); a checker whose report lies about the exit
codes it saw (the report is recorded as said, and a reopen measures it,
``verifications.escape_rates``); a test changed outside the paths the checker
reports (the paths are reported, not computed from a repository the server
does not hold).
"""

from __future__ import annotations

import fnmatch
import re
import uuid
from dataclasses import dataclass
from typing import Any

from pydantic import BaseModel, Field, field_validator, model_validator
from sqlalchemy import ColumnElement, and_, exists, func, or_, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import ConflictError, DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.contract import (
    ENDING_COMMITMENT_STATES,
    LIVE_COMMITMENT_STATES,
    AssertionKind,
    CommitmentState,
    ContractSection,
    RevisionAuthor,
    TaskCommitment,
    TaskContractRevision,
)
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.verification import CLOSING_OUTCOMES, VerificationOutcome
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import audit, authorship
from mycelium_core.services import caller as caller_svc
from mycelium_core.services.rbac import require_role
from mycelium_core.services.verifications import AssertionOutcome, CheckReport

# After this many send-backs since a person last decided on the task, a
# legitimate change to a criterion carries a written reason
# (``escalations.failures_since_last``): the task's second send-back is the
# one the threshold of most workflows lets pass before a person is asked.
STRICT_AFTER_SEND_BACKS = 2
STRICT_REASON_MIN_CHARS = 40

# A commit id, abbreviated or whole, SHA-1 or SHA-256.
_SHA = re.compile(r"[0-9a-f]{7,64}")


class ContractAssertion(BaseModel):
    """One numbered assertion of a contract."""

    number: int = Field(ge=1, le=1000)
    kind: AssertionKind
    statement: str = Field(min_length=1, max_length=4000, description="What it asserts.")
    command: str | None = Field(
        default=None,
        max_length=2000,
        description="The acceptance command a command assertion passes by, exiting 0.",
    )


class ContractIn(BaseModel):
    """A revision of a task's contract: its assertions and, optionally, the
    sections the completeness score reads."""

    assertions: list[ContractAssertion] = Field(min_length=1, max_length=100)
    sections: dict[ContractSection, str] = Field(default_factory=dict)

    @field_validator("sections")
    @classmethod
    def _sections(cls, v: dict[ContractSection, str]) -> dict[ContractSection, str]:
        if any(not text.strip() or len(text) > 8000 for text in v.values()):
            raise ValueError("a section is 1 to 8000 characters")
        return v

    @model_validator(mode="after")
    def _numbered(self) -> ContractIn:
        numbers = [a.number for a in self.assertions]
        if len(numbers) != len(set(numbers)):
            raise DomainError(MessageCode.TASK_CONTRACT_INVALID, reason="number_duplicate")
        for a in self.assertions:
            if a.kind is AssertionKind.command and not (a.command or "").strip():
                raise DomainError(MessageCode.TASK_CONTRACT_INVALID, reason="command_missing")
            if a.kind is AssertionKind.judgment and a.command is not None:
                raise DomainError(MessageCode.TASK_CONTRACT_INVALID, reason="command_on_judgment")
        return self


# The paths that are criteria of a check: tests, the gates that run them and
# the configuration of what they measure. A change the round makes to one is
# judged by the checker (``CriterionJudgment``, theory/Close.sym
# ``CRITERION_CHANGE_JUDGED``). Matched on the path's last segments with
# ``fnmatch``; an enumerated set, so a path is never passed to an
# interpreter. Measured against this repository on 2026-12-18: every file
# under core/tests, api/tests, web/src/**/*.test.ts, theory/*.sh, scripts/
# lint_* and .github/workflows matches, and no file under core/src or api/src
# does. What it does not cover: a gate implemented in a source file with an
# ordinary name, which the checker lists in ``criteria`` by hand.
_CRITERION_PATTERNS: tuple[str, ...] = (
    "test_*.py",
    "*_test.py",
    "conftest.py",
    "*.test.ts",
    "*.test.tsx",
    "*.test.js",
    "*.spec.ts",
    "*.spec.tsx",
    "*.spec.js",
    "*_test.go",
    "*_test.rs",
    "pyproject.toml",
    "setup.cfg",
    "tox.ini",
    "pytest.ini",
    ".coveragerc",
    "ruff.toml",
    ".ruff.toml",
    "mypy.ini",
    ".pre-commit-config.yaml",
    "package.json",
    "tsconfig*.json",
    "eslint.config.*",
    ".eslintrc*",
    "vitest.config.*",
    "jest.config.*",
    "playwright.config.*",
    "Cargo.toml",
    "deny.toml",
    "clippy.toml",
    "Makefile",
    "coverage-floor.txt",
)
_CRITERION_DIRS = re.compile(
    r"(^|/)(tests?|__tests__|e2e|\.github/workflows|theory|scripts/lint[^/]*)(/|$)"
)


def is_criterion(path: str) -> bool:
    """Whether a changed path is a criterion of the check: a test, a gate or
    a measurement's configuration. The one statement of it, read by the
    close (:func:`check_close`)."""
    p = path.strip()
    while p.startswith("./"):
        p = p[2:]
    name = p.rsplit("/", 1)[-1]
    if _CRITERION_DIRS.search(p):
        return True
    return any(fnmatch.fnmatchcase(name, pattern) for pattern in _CRITERION_PATTERNS)


@dataclass(frozen=True, slots=True)
class Completeness:
    """How much of what a contract may say this one says, of eight: the seven
    sections and its acceptance (an assertion somebody wrote, not the one the
    server reads from a prose description). It informs; nothing refuses a
    contract or a take for it."""

    score: int
    of: int
    missing: list[str]


def completeness(revision: TaskContractRevision | None) -> Completeness:
    parts = [s.value for s in ContractSection]
    present = set((revision.sections or {}).keys()) if revision is not None else set()
    missing = [p for p in parts if p not in present]
    if revision is None or revision.author_class == RevisionAuthor.system.value:
        missing.append("acceptance")
    of = len(parts) + 1
    return Completeness(score=of - len(missing), of=of, missing=missing)


def _persons_prose() -> ColumnElement[bool]:
    """Whether the task, as a clause correlated on ``Task``, was written by a
    person: no token created it, and its creator, if recorded, is a user."""
    return and_(
        Task.created_by_token_id.is_(None),
        or_(
            Task.created_by_identity_id.is_(None),
            exists().where(
                Identity.id == Task.created_by_identity_id, Identity.kind == IdentityKind.user
            ),
        ),
    )


def ready() -> ColumnElement[bool]:
    """Whether the task has a contract, as a clause correlated on ``Task``:
    one written as assertions, or the description of a task a person wrote.
    A model takes only such a task (:func:`assert_ready`, the queue's
    ``task_leases.pull``; theory/Pull.sym)."""
    return or_(
        exists().where(TaskContractRevision.task_id == Task.id),
        _persons_prose(),
    )


async def assert_ready(session: AsyncSession, *, task_id: uuid.UUID) -> None:
    """Refuse a model's take of a task with no contract."""
    has = (await session.execute(select(ready()).where(Task.id == task_id))).scalar_one()
    if not has:
        raise ConflictError(MessageCode.TASK_CONTRACT_MISSING)


async def in_force(session: AsyncSession, *, task_id: uuid.UUID) -> TaskContractRevision | None:
    """The revision in force: the last one written."""
    return (
        await session.execute(
            select(TaskContractRevision)
            .where(TaskContractRevision.task_id == task_id)
            .order_by(TaskContractRevision.revision.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


def texts(r: TaskContractRevision) -> dict[str, object]:
    """The texts of a revision, under the names its reads answer them by: its
    assertions, its sections, and the description a prose contract was read
    from."""
    return {
        "assertions": list(r.assertions or []),
        "sections": dict(r.sections or {}),
        "description_snapshot": r.description_snapshot,
    }


async def attempt(
    session: AsyncSession, *, task_id: uuid.UUID, check_round: int
) -> TaskCommitment | None:
    return (
        await session.execute(
            select(TaskCommitment).where(
                TaskCommitment.task_id == task_id, TaskCommitment.check_round == check_round
            )
        )
    ).scalar_one_or_none()


async def _lock(session: AsyncSession, task_id: uuid.UUID) -> Task:
    task = (
        await session.execute(
            select(Task).where(Task.id == task_id, Task.deleted_at.is_(None)).with_for_update()
        )
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    return task


def _identity_class(caller: caller_svc.Caller) -> RevisionAuthor:
    return RevisionAuthor.model if caller.is_model else RevisionAuthor.person


async def revise(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    contract: ContractIn,
    reason: str | None = None,
    worker_id: uuid.UUID | None = None,
) -> TaskContractRevision:
    """Append a revision of the task's contract, attributed to its writer.

    Before the take anybody who may write the task revises it. After it,
    while the attempt is live, a person does, and a model only under a
    worker that is not an author of the round (``authorship.round_author``),
    whose authors can be told apart, and that does not hold the task in a
    checking station: theory/Close.sym ``CEDITM``, whose guard is this
    refusal. A model writes no revision of a task waiting for a person
    (trigger ``task_contract_revisions_waiting_guard``)."""
    await require_role(session, org_id, actor_id, Role.member)
    caller = await caller_svc.current(session)
    worker_id = await workers_svc.call_worker(
        session, org_id=org_id, actor_id=actor_id, worker_id=worker_id
    )
    if caller.is_model and worker_id is None:
        raise ForbiddenError(MessageCode.TASK_WRITE_NEEDS_WORKER)
    task = await _lock(session, task_id)
    current = await attempt(session, task_id=task_id, check_round=task.check_round)
    live = current is not None and CommitmentState(current.state) in LIVE_COMMITMENT_STATES
    if live and caller.is_model and worker_id is not None:
        why = await _frozen_for(session, task_id=task_id, worker_id=worker_id)
        if why is not None:
            raise ForbiddenError(MessageCode.TASK_CONTRACT_FROZEN, reason=why)
    last = (
        await session.execute(
            select(func.max(TaskContractRevision.revision)).where(
                TaskContractRevision.task_id == task_id
            )
        )
    ).scalar_one()
    row = TaskContractRevision(
        org_id=org_id,
        task_id=task_id,
        revision=(last or 0) + 1,
        assertions=[a.model_dump(mode="json") for a in contract.assertions],
        sections={k.value: v for k, v in contract.sections.items()},
        description_snapshot=task.description,
        work_round=task.work_round,
        check_round=task.check_round,
        author_class=_identity_class(caller).value,
        author_identity_id=await workers_svc.caller_identity(
            session, org_id=org_id, actor_id=actor_id, token_id=caller.token_id
        ),
        reason=reason,
    )
    session.add(row)
    if current is None:
        # The offer: the attempt's commitment exists, conditional, from the
        # first contract written for it.
        session.add(
            TaskCommitment(
                org_id=org_id,
                task_id=task_id,
                work_round=task.work_round,
                check_round=task.check_round,
                state=CommitmentState.conditional.value,
            )
        )
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="contract_revise",
        diff={
            "revision": row.revision,
            "assertions": len(contract.assertions),
            "after_detach": live,
            "reason": reason,
        },
    )
    await session.refresh(row)
    return row


async def _frozen_for(
    session: AsyncSession, *, task_id: uuid.UUID, worker_id: uuid.UUID
) -> str | None:
    """Why this worker may not revise the live attempt's contract, or None."""
    author, unattributed = (
        await session.execute(
            select(authorship.round_author(worker_id), authorship.round_needs_person()).where(
                Task.id == task_id
            )
        )
    ).one()
    if author:
        return "author"
    if unattributed:
        return "unattributed"
    checking = (
        await session.execute(
            select(
                exists().where(
                    TaskLease.task_id == task_id,
                    TaskLease.holder_worker_id == worker_id,
                    TaskLease.released_at.is_(None),
                    TaskLease.in_station.is_(True),
                )
            )
        )
    ).scalar_one()
    return "checker" if checking else None


async def detach(
    session: AsyncSession,
    *,
    task: Task,
    caller: caller_svc.Caller,
    worker_id: uuid.UUID | None,
    identity_id: uuid.UUID | None,
    base_sha: str | None,
    repository: str | None,
    lease_id: uuid.UUID,
) -> TaskCommitment:
    """Detach the attempt's commitment at a take outside a checking station,
    or return it when a take before this one detached it.

    Freezes the contract in force, writing the one of a prose task (one
    judgment, the description as it reads now) when there is none, and the
    base commit and repository: the ones a take of an earlier attempt of the
    same round froze, which a take naming another refuses, else the ones
    this take names. Called with the task row locked by the take."""
    if base_sha is not None:
        base_sha = base_sha.strip().lower()
        if not _SHA.fullmatch(base_sha):
            raise DomainError(MessageCode.TASK_CONTRACT_INVALID, reason="base_sha")
    if repository is not None and not 0 < len(repository.strip()) <= 500:
        raise DomainError(MessageCode.TASK_CONTRACT_INVALID, reason="repository")
    current = await attempt(session, task_id=task.id, check_round=task.check_round)
    if current is not None and CommitmentState(current.state) is not CommitmentState.conditional:
        if CommitmentState(current.state) in LIVE_COMMITMENT_STATES:
            _same_base(current.base_sha, base_sha, current.repository, repository)
        return current
    earlier = (
        await session.execute(
            select(TaskCommitment)
            .where(
                TaskCommitment.task_id == task.id,
                TaskCommitment.work_round == task.work_round,
                TaskCommitment.check_round < task.check_round,
                TaskCommitment.detached_at.is_not(None),
            )
            .order_by(TaskCommitment.check_round.desc())
            .limit(1)
        )
    ).scalar_one_or_none()
    if earlier is not None:
        _same_base(earlier.base_sha, base_sha, earlier.repository, repository)
        base_sha, repository = earlier.base_sha, earlier.repository
    revision = await in_force(session, task_id=task.id)
    if revision is None:
        revision = TaskContractRevision(
            org_id=task.org_id,
            task_id=task.id,
            revision=1,
            assertions=[
                {
                    "number": 1,
                    "kind": AssertionKind.judgment.value,
                    "statement": task.description or task.title,
                    "command": None,
                }
            ],
            sections={},
            description_snapshot=task.description,
            work_round=task.work_round,
            check_round=task.check_round,
            author_class=RevisionAuthor.system.value,
        )
        session.add(revision)
        await session.flush()
    now = func.now()
    if current is None:
        current = TaskCommitment(
            org_id=task.org_id,
            task_id=task.id,
            work_round=task.work_round,
            check_round=task.check_round,
            state=CommitmentState.detached.value,
        )
        session.add(current)
    current.state = CommitmentState.detached.value
    current.contract_revision = revision.revision
    current.base_sha = base_sha
    current.repository = repository
    current.detached_at = now  # the server clock, read back by refresh
    current.detached_by_worker_id = worker_id
    current.detached_by_identity_id = identity_id
    await session.flush()
    await session.refresh(current)
    await audit.log(
        session,
        org_id=task.org_id,
        actor_id=None,
        # Logged against the take, as part of it: a write on the task would
        # read as the holder's work (``agent_sessions``' stale holds).
        entity="task_lease",
        entity_id=lease_id,
        action="contract_detach",
        diff={
            "task_id": str(task.id),
            "check_round": task.check_round,
            "contract_revision": revision.revision,
            "base_sha": base_sha,
            "repository": repository,
            "by_model": caller.is_model,
        },
    )
    return current


def _same_base(
    frozen_sha: str | None, given_sha: str | None, frozen_repo: str | None, given_repo: str | None
) -> None:
    """A take continuing a round names its frozen base, or none."""
    if given_sha is not None and given_sha != frozen_sha:
        raise ConflictError(
            MessageCode.TASK_CONTRACT_BASE_CONFLICT, frozen=frozen_sha or "none", given=given_sha
        )
    if given_repo is not None and given_repo != frozen_repo:
        raise ConflictError(
            MessageCode.TASK_CONTRACT_BASE_CONFLICT,
            frozen=frozen_repo or "none",
            given=given_repo,
        )


@dataclass(frozen=True, slots=True)
class Judged:
    """What a check was judged against: the attempt's commitment, if it was
    detached, and the revision of the contract in force."""

    commitment: TaskCommitment | None
    revision: TaskContractRevision | None


async def check_close(
    session: AsyncSession,
    *,
    task: Task,
    report: CheckReport,
    outcome: VerificationOutcome,
    caller: caller_svc.Caller,
    worker_id: uuid.UUID | None,
    send_backs: int,
) -> Judged:
    """Judge a check's report against the task's contract, or refuse the
    move; what the report says alone is ``verifications.check_report``'s.

    Every number reported is one of the contract in force. A close by a
    model reports every assertion (theory/Close.sym ``COVERED``), each
    command assertion with its exit code and each judgment with its outcome;
    none of them failed or inconclusive, whoever closes
    (``FAILED_CHECK_NEVER_CLOSES``). When the attempt froze a base commit, a
    model's close reports the sha it checked, the base's tests rerun and the
    paths the round changed; each criterion among them is judged
    (``CRITERION_CHANGE_JUDGED``, :func:`is_criterion`), with a reason once
    the task was sent back ``STRICT_AFTER_SEND_BACKS`` times since a person
    last decided. A worker that revised the contract after the detach does
    not close the attempt (``CONTRACT_FROZEN``)."""
    commitment = await attempt(session, task_id=task.id, check_round=task.check_round)
    revision = await in_force(session, task_id=task.id)
    by_number: dict[int, dict[str, Any]] = (
        {int(a["number"]): a for a in revision.assertions} if revision is not None else {}
    )
    unknown = [r.number for r in report.assertions if r.number not in by_number]
    if unknown:
        raise DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason="assertion_unknown")
    closing = outcome in CLOSING_OUTCOMES
    if not closing:
        return Judged(commitment=commitment, revision=revision)
    reported = {r.number: r for r in report.assertions}
    for number, spec in by_number.items():
        got = reported.get(number)
        if got is None:
            continue
        if (
            spec["kind"] == AssertionKind.command.value
            and got.exit_code is None
            and got.outcome is not AssertionOutcome.inconclusive
        ):
            raise DomainError(
                MessageCode.TASK_CHECK_REPORT_INVALID, reason="assertion_exit_missing"
            )
        if spec["kind"] == AssertionKind.judgment.value and got.outcome is None:
            raise DomainError(
                MessageCode.TASK_CHECK_REPORT_INVALID, reason="judgment_outcome_missing"
            )
    if not caller.is_model or outcome is not VerificationOutcome.done:
        return Judged(commitment=commitment, revision=revision)
    missing = sorted(set(by_number) - set(reported))
    if missing:
        raise DomainError(
            MessageCode.TASK_CHECK_ASSERTIONS_MISSING, numbers=",".join(map(str, missing))
        )
    detached = commitment is not None and commitment.detached_at is not None
    if detached and commitment is not None and worker_id is not None:
        edited = (
            await session.execute(
                select(
                    exists().where(
                        TaskContractRevision.task_id == task.id,
                        TaskContractRevision.worker_id == worker_id,
                        TaskContractRevision.revision > (commitment.contract_revision or 0),
                    )
                )
            )
        ).scalar_one()
        if edited:
            raise ForbiddenError(MessageCode.TASK_CHECK_CONTRACT_EDITOR)
    if detached and commitment is not None and commitment.base_sha is not None:
        left_out = [
            f"report.{name}"
            for name in ("sha", "base_tests", "changed_paths")
            if getattr(report, name) is None
        ]
        if left_out:
            raise DomainError.worded(
                MessageCode.TASK_CHECK_REPORT_INVALID,
                MessageCode.TASK_CHECK_BASE_REPORT_MISSING,
                reason="base_report_missing",
                fields=", ".join(left_out),
            )
    judged = {c.path: c for c in report.criteria}
    criteria = [p for p in report.changed_paths or [] if is_criterion(p)]
    unjudged = [p for p in criteria if p not in judged]
    if unjudged:
        raise DomainError(MessageCode.TASK_CHECK_CRITERION_UNJUDGED, paths=", ".join(unjudged))
    if send_backs >= STRICT_AFTER_SEND_BACKS and any(
        len((c.reason or "").strip()) < STRICT_REASON_MIN_CHARS for c in judged.values()
    ):
        raise DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason="criterion_reason_short")
    return Judged(commitment=commitment, revision=revision)


async def end_check(
    session: AsyncSession,
    *,
    commitment: TaskCommitment | None,
    outcome: VerificationOutcome,
    verification_id: uuid.UUID,
) -> None:
    """End the attempt's commitment with the check that ended the attempt:
    satisfied by a close; violated by a send-back of detached work,
    terminated by one of work a person was being asked about (the person's
    move ended it). A conditional one, an attempt nobody took and somebody
    checked, expires."""
    if commitment is None or CommitmentState(commitment.state) in ENDING_COMMITMENT_STATES:
        return
    state = CommitmentState(commitment.state)
    if state is CommitmentState.conditional:
        ended = CommitmentState.expired
    elif outcome in CLOSING_OUTCOMES:
        ended = CommitmentState.satisfied
    elif state is CommitmentState.pending:
        ended = CommitmentState.terminated
    else:
        ended = CommitmentState.violated
    commitment.state = ended.value
    commitment.ended_at = func.now()  # the server clock
    commitment.verification_id = verification_id
    await session.flush()


async def end_by_move(
    session: AsyncSession, *, task_id: uuid.UUID, check_round: int, closes_work: bool
) -> None:
    """End the attempt's commitment with a move that ends the work and no
    check: expired when nobody took the work; otherwise satisfied by a move
    that closes it (a person's close outside a station, ``CPCLOSE``), and
    terminated by one that closes nothing."""
    commitment = await attempt(session, task_id=task_id, check_round=check_round)
    if commitment is None or CommitmentState(commitment.state) in ENDING_COMMITMENT_STATES:
        return
    if CommitmentState(commitment.state) is CommitmentState.conditional:
        ended = CommitmentState.expired
    elif closes_work:
        ended = CommitmentState.satisfied
    else:
        ended = CommitmentState.terminated
    commitment.state = ended.value
    commitment.ended_at = func.now()  # the server clock
    await session.flush()


@dataclass(frozen=True, slots=True)
class ContractView:
    """A task's contract as read: the revision in force, the current
    attempt's commitment and how complete the contract is."""

    revision: TaskContractRevision | None
    commitment: TaskCommitment | None
    completeness: Completeness
    implicit: bool


async def read(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> ContractView:
    """The task's contract, its current attempt's commitment and its
    completeness. ``implicit``: no revision was written, and the contract is
    the description of a task a person wrote."""
    await require_role(session, org_id, actor_id, Role.member)
    task = (
        await session.execute(select(Task).where(Task.id == task_id, Task.deleted_at.is_(None)))
    ).scalar_one_or_none()
    if task is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    revision = await in_force(session, task_id=task_id)
    implicit = revision is None and bool(
        (await session.execute(select(_persons_prose()).where(Task.id == task_id))).scalar_one()
    )
    return ContractView(
        revision=revision,
        commitment=await attempt(session, task_id=task_id, check_round=task.check_round),
        completeness=completeness(revision),
        implicit=implicit,
    )


async def history(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> tuple[list[TaskContractRevision], list[TaskCommitment]]:
    """Every revision of the task's contract and every commitment of its
    attempts, oldest first."""
    await require_role(session, org_id, actor_id, Role.member)
    revisions = list(
        (
            await session.execute(
                select(TaskContractRevision)
                .where(TaskContractRevision.task_id == task_id)
                .order_by(TaskContractRevision.revision)
            )
        )
        .scalars()
        .all()
    )
    commitments = list(
        (
            await session.execute(
                select(TaskCommitment)
                .where(TaskCommitment.task_id == task_id)
                .order_by(TaskCommitment.check_round)
            )
        )
        .scalars()
        .all()
    )
    return revisions, commitments
