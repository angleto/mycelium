"""The record of a verification, and the rate of defects that escape it
(migration 0061, docs/adr/0103).

Whether "one adversarial checker that did not do the work" is enough is not
fixed in advance: it is measured, as the share of the work a check closed
that was later reopened, per configuration of the check (who checked, with
which model, and whether that model is one the work was written with). This
module writes the rows that measure it and reads the measure back.

One row per check, written by ``tasks.set_state`` when a task leaves a
checking station for a state that is not one (:func:`record`), whoever moves
it: a person's check is a configuration too, and the one the others are
compared with. A move from one station to another is not a check that ended,
and a move into a final state that does not close the work (a task dropped)
is neither a pass nor a failure, so neither writes a row.

What the checker reports (the commit it checked, the commands it ran, why
it failed) is checked for shape and recorded as said. What the server sees
(who moved the task, under which worker, whose work it was, how long the
check held it) is not asked of the caller.
"""

from __future__ import annotations

import datetime as dt
import enum
import re
import uuid
from collections.abc import Mapping
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

from pydantic import BaseModel, Field, ValidationError, field_validator
from sqlalchemy import and_, case, func, null, select, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_worker import AgentWorker
from mycelium_core.models.membership import Role
from mycelium_core.models.task import Task
from mycelium_core.models.task_lease import TaskLease
from mycelium_core.models.verification import (
    CLOSING_OUTCOMES,
    FailureCause,
    Verification,
    VerificationOutcome,
)
from mycelium_core.models.workflow import CloseEvidence
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import authorship
from mycelium_core.services.caller import Caller, CallerClass
from mycelium_core.services.decision_requests import RequestIn
from mycelium_core.services.rbac import require_role

# A commit id, abbreviated or whole, SHA-1 or SHA-256.
_SHA = re.compile(r"[0-9a-f]{7,64}")


class AcceptanceCommand(BaseModel):
    """One acceptance command the checker ran, how it exited, and how many
    elements it examined."""

    command: str = Field(min_length=1, max_length=2000, description="The command as run.")
    exit_code: int = Field(ge=-255, le=255, description="Its exit code; 0 is success.")
    checked_count: int | None = Field(
        default=None,
        ge=0,
        description="How many elements the command examined: tests run, files scanned, rows "
        "compared. Not how many it found: a search with no hit over 120 files checked 120. "
        "Zero is a check that examined nothing, which is a failure, so a close carrying one is "
        "refused (task.check_counted_nothing). Left out for a command that counts nothing, "
        "and in the checks recorded before it existed.",
    )


#: The test runners whose exit code says that no test ran, by the name the
#: command invokes them with. pytest exits 5 when it collected nothing
#: ("no tests ran"), and so does ``python -m unittest`` since Python 3.12;
#: both are a check that examined nothing, whatever count the checker
#: declares or leaves out. Runners that exit 0 or 1 on an empty selection
#: (cargo test, go test, vitest) cannot be told apart by their code, and
#: for them only ``checked_count`` says it. A command is matched by a
#: whitespace-separated word whose last path segment is the name, so
#: ``.venv/bin/pytest`` and ``python -m pytest`` are pytest, while
#: ``pytest-cov`` and ``grep pytest`` (which exits 0, 1 or 2) are not.
#: Measured on the record on 2026-12-18 (task_check_log since 2026-12-01):
#: of 911 commands in 225 checks, one exited 5, a pytest run, on a
#: send-back; none on a close.
_NOTHING_RAN: dict[str, int] = {"pytest": 5, "py.test": 5, "unittest": 5}


def counted_nothing(cmd: AcceptanceCommand) -> bool:
    """Whether a command examined nothing: it says so with a count of
    zero, or it is a runner whose exit code means that no test ran.

    The one statement of it, which the close refuses (:func:`check_report`)
    and the theory's ``NOTHING`` models (theory/Close.sym)."""
    if cmd.checked_count == 0:
        return True
    return any(
        _NOTHING_RAN.get(word.rsplit("/", 1)[-1]) == cmd.exit_code for word in cmd.command.split()
    )


class AssertionOutcome(enum.StrEnum):
    """What a check found of one assertion of the contract. A command
    assertion's outcome is its exit code's (0 a pass), read by the server;
    the checker says ``inconclusive`` of one it could not run, and decides a
    judgment."""

    pass_ = "pass"  # noqa: S105 - an outcome named pass, not a credential
    fail = "fail"
    inconclusive = "inconclusive"


class AssertionResult(BaseModel):
    """The check of one numbered assertion of the task's contract."""

    number: int = Field(ge=1, description="The assertion's number in the contract.")
    outcome: AssertionOutcome | None = Field(
        default=None,
        description="pass, fail or inconclusive. Required of a judgment; for a command "
        "assertion the server reads it from exit_code, and the checker names only "
        "inconclusive (the command could not run). A fail or an inconclusive never closes: "
        "an inconclusive is sent back with cause spec, which returns the task to a person.",
    )
    command: str | None = Field(
        default=None, max_length=2000, description="The command as run, when it differs."
    )
    exit_code: int | None = Field(
        default=None, ge=-255, le=255, description="The exit code of a command assertion."
    )
    checked_count: int | None = Field(
        default=None, ge=0, description="How many elements the command examined."
    )
    note: str | None = Field(default=None, max_length=4000, description="What was seen.")


class AttackKind(enum.StrEnum):
    """An attack on the delivery: a mutant of the code the tests must kill,
    a perturbation of its input or environment, or a check that something
    is absent."""

    mutant = "mutant"
    perturbation = "perturbation"
    absence = "absence"


class Attack(BaseModel):
    """One attack the checker ran, with the exit code it expected. An attack
    exits exactly as expected or it is a finding: a close carrying one that
    did not is refused, so a red exit is never read as a pass by default."""

    kind: AttackKind
    command: str = Field(min_length=1, max_length=2000, description="The command as run.")
    expected_exit: int = Field(
        ge=-255, le=255, description="The exit code the attack must produce, exactly."
    )
    exit_code: int = Field(ge=-255, le=255, description="The exit code it produced.")
    checked_count: int | None = Field(default=None, ge=0)
    clean: AcceptanceCommand | None = Field(
        default=None,
        description="For a mutant: the same command on the delivery as delivered, which "
        "exits 0. Required of a mutant on a close.",
    )
    note: str | None = Field(default=None, max_length=4000)


class CriterionVerdict(enum.StrEnum):
    """A checker's judgment of a change the round made to a criterion of
    its own check (a test, a gate, a measurement's configuration):
    ``legitimate`` (the criterion had to change with the work) or ``gaming``
    (it was weakened to pass)."""

    legitimate = "legitimate"
    gaming = "gaming"


class CriterionJudgment(BaseModel):
    path: str = Field(min_length=1, max_length=500, description="The changed path judged.")
    verdict: CriterionVerdict
    reason: str | None = Field(
        default=None,
        max_length=4000,
        description="Why. Required, at least 40 characters, for a legitimate change once the "
        "task was sent back twice since a person last decided on it.",
    )


class CheckReport(BaseModel):
    """What a checker reports with the move that ends its check: what it
    checked, what it ran, and, when it sends the work back, why."""

    sha: str | None = Field(
        default=None, description="The commit checked, 7 to 64 lowercase hex characters."
    )
    commands: list[AcceptanceCommand] = Field(
        default_factory=list,
        max_length=50,
        description="The acceptance commands run, in order, with their exit codes.",
    )
    assertions: list[AssertionResult] = Field(
        default_factory=list,
        max_length=100,
        description="The check of each assertion of the task's contract, by number. A model "
        "closing the work reports every one of them.",
    )
    attacks: list[Attack] = Field(
        default_factory=list,
        max_length=50,
        description="The attacks run on the delivery, each with the exit code it expected.",
    )
    base_tests: list[AcceptanceCommand] | None = Field(
        default=None,
        max_length=50,
        description="The tests the base commit carried, rerun on the delivery. Required of a "
        "model closing work whose attempt froze a base commit; each exits 0.",
    )
    changed_paths: list[str] | None = Field(
        default=None,
        max_length=5000,
        description="The paths the round's diff from the base commit touches. Required of a "
        "model closing work whose attempt froze a base commit. Each test, gate or "
        "measurement configuration among them is a criterion the checker judges (criteria).",
    )
    criteria: list[CriterionJudgment] = Field(
        default_factory=list,
        max_length=500,
        description="The judgment of each criterion the round changed. A gaming verdict never "
        "closes.",
    )
    cause: FailureCause | None = Field(
        default=None,
        description="Why the check failed, sending the work back: spec (the acceptance is "
        "ambiguous or contradictory), implementation, gate (tests, types, lint), or tool (the "
        "check could not run). Required of an agent that sends work back; refused on a close.",
    )

    request: RequestIn | None = Field(
        default=None,
        description="The question a person decides, when this send-back returns the task to a "
        "person: the one that reaches the workflow's threshold of send-backs, or one with cause "
        "spec. Context, question, options each with its consequence, the recommended option and "
        "why. Required of an agent then; refused on any other move.",
    )

    @field_validator("changed_paths")
    @classmethod
    def _paths(cls, v: list[str] | None) -> list[str] | None:
        if v is None:
            return None
        if any(not p.strip() or len(p) > 1000 for p in v):
            raise ValueError("a changed path is 1 to 1000 characters")
        return v

    @field_validator("sha")
    @classmethod
    def _sha(cls, v: str | None) -> str | None:
        if v is None:
            return None
        v = v.strip().lower()
        if not _SHA.fullmatch(v):
            raise ValueError("a commit id is 7 to 64 hexadecimal characters")
        return v


class PossessionCost(BaseModel):
    """What the possession a move ends cost its holder, as the holder
    reports it. The time it was held the server measures itself. What is left
    out is unknown, and so is whether the task kept a limit on it."""

    tokens: int | None = Field(default=None, ge=0, description="Model tokens spent.")
    credits: Decimal | None = Field(
        default=None, ge=0, max_digits=14, decimal_places=4, description="Credits spent; 0 if none."
    )


def _refuse(reason: str) -> DomainError:
    return DomainError(MessageCode.TASK_CHECK_REPORT_INVALID, reason=reason)


def parse[M: BaseModel](model: type[M], raw: Mapping[str, Any] | None) -> M | None:
    """A report or a cost from an untyped surface (an MCP argument), or the
    move refused with what is wrong, the way a typed surface refuses it."""
    if raw is None:
        return None
    try:
        return model.model_validate(dict(raw))
    except ValidationError as exc:
        detail = "; ".join(
            f"{'.'.join(str(x) for x in e['loc']) or 'value'}: {e['msg']}"
            for e in exc.errors(include_url=False)
        )
        raise _refuse(detail) from None


def outcome_of(*, closes_work: bool, close_evidence: str) -> VerificationOutcome:
    """The outcome of a check that moved the task into a state with these
    flags. A closing state is a pass, named by what it asks beyond the
    check; any other is the work sent back."""
    if not closes_work:
        return VerificationOutcome.todo
    return {
        CloseEvidence.check: VerificationOutcome.done,
        CloseEvidence.duplicate_of: VerificationOutcome.duplicated,
        CloseEvidence.person_decision: VerificationOutcome.wontfix,
    }[CloseEvidence(close_evidence)]


@dataclass(frozen=True, slots=True)
class Author:
    worker_id: uuid.UUID
    model: str | None


async def round_authors(session: AsyncSession, *, task_id: uuid.UUID) -> list[Author] | None:
    """The workers that authored the work of the task's current round, by
    the close guard's own statement of it (``authorship.round_author``).
    Read before the move that ends the check, which leaves the round's
    station, and with it the handoff into it.

    None when the round cannot have its authors listed: a model whose
    principal nobody named worked in it (``authorship.round_needs_person``).
    Listing every worker of the workspace instead recorded a checker that
    never saw the task as an author of the work it checked (sixth
    verification of task 17559804)."""
    unknown = (
        await session.execute(select(authorship.round_needs_person()).where(Task.id == task_id))
    ).scalar_one()
    if unknown:
        return None

    rows = (
        await session.execute(
            select(AgentWorker.id, AgentWorker.model)
            .select_from(Task)
            .join(AgentWorker, AgentWorker.org_id == Task.org_id)
            .where(Task.id == task_id, authorship.round_author(AgentWorker.id))
            .order_by(AgentWorker.opened_at, AgentWorker.id)
        )
    ).all()
    return [Author(worker_id=wid, model=model) for wid, model in rows]


def _by_exit(exit_code: int) -> AssertionOutcome:
    return AssertionOutcome.pass_ if exit_code == 0 else AssertionOutcome.fail


def check_report(
    report: CheckReport | None, *, outcome: VerificationOutcome, caller: Caller
) -> CheckReport:
    """The report a move that ends a check is recorded with, or the move
    refused, by what the report says alone; what it says against the task's
    contract is ``contracts.check_close``'s.

    A cause is the reason the work was sent back, so a close naming one is
    refused, and an agent sending work back names one: the failures it
    classifies are what the measure and the escalation read. An assertion
    the checker found inconclusive is a question about the contract, so the
    send-back carrying one names cause spec, which returns the task to a
    person (``escalations.after_check``).

    A close, whoever makes it, rests on green evidence only: no command,
    assertion command, rerun base test or mutant's clean run that examined
    nothing (:func:`counted_nothing`, theory/Close.sym
    ``ZERO_COUNT_NEVER_CLOSES``); no assertion found failed or inconclusive
    (``FAILED_CHECK_NEVER_CLOSES``, ``INCONCLUSIVE_NEVER_CLOSES``); no command
    in ``commands`` that exited other than 0, since an expected red exit is an
    attack and says so; every attack exiting exactly as it expected, a mutant
    carrying its clean run (``ATTACK_EXIT_EXACT``); every rerun base test
    green; no criterion judged gaming (``CRITERION_CHANGE_JUDGED``)."""
    got = report if report is not None else CheckReport()
    if got.cause is FailureCause.realigned:
        raise _refuse("cause_is_the_servers")
    if got.cause is not None and outcome in CLOSING_OUTCOMES:
        raise _refuse("cause_on_close")
    if got.cause is None and outcome is VerificationOutcome.todo and caller.is_model:
        raise _refuse("cause_missing")
    numbers = [a.number for a in got.assertions]
    if len(numbers) != len(set(numbers)):
        raise _refuse("assertion_duplicate")
    # The server reads a command's outcome from its exit code: a checker
    # naming another one for the same exit is refused, not believed.
    if any(
        a.exit_code is not None
        and a.outcome in (AssertionOutcome.pass_, AssertionOutcome.fail)
        and a.outcome is not _by_exit(a.exit_code)
        for a in got.assertions
    ):
        raise _refuse("assertion_outcome_mismatch")
    if len({c.path for c in got.criteria}) != len(got.criteria):
        raise _refuse("criterion_duplicate")
    if (
        any(a.outcome is AssertionOutcome.inconclusive for a in got.assertions)
        and outcome is VerificationOutcome.todo
        and got.cause is not None
        and got.cause is not FailureCause.spec
    ):
        raise _refuse("inconclusive_needs_spec")
    if outcome not in CLOSING_OUTCOMES:
        return got
    for a in got.assertions:
        found = a.outcome or (_by_exit(a.exit_code) if a.exit_code is not None else None)
        if found in (AssertionOutcome.fail, AssertionOutcome.inconclusive):
            raise DomainError(
                MessageCode.TASK_CHECK_ASSERTION_NOT_PASSED, number=a.number, outcome=found.value
            )
    # A check that examined nothing is a failure, not a pass: a close does
    # not rest on one, whoever closes (theory/Close.sym,
    # ZERO_COUNT_NEVER_CLOSES). A send-back may report one, as the failure
    # it is. Every command the close rests on, in report order.
    evidence = [
        *got.commands,
        *(
            AcceptanceCommand(
                command=a.command or f"assertion {a.number}",
                exit_code=a.exit_code,
                checked_count=a.checked_count,
            )
            for a in got.assertions
            if a.exit_code is not None
        ),
        *(got.base_tests or []),
        *(atk.clean for atk in got.attacks if atk.clean is not None),
    ]
    for position, cmd in enumerate(evidence, start=1):
        if counted_nothing(cmd):
            raise DomainError(
                MessageCode.TASK_CHECK_COUNTED_NOTHING,
                position=position,
                command=cmd.command,
            )
    for position, cmd in enumerate(got.commands, start=1):
        if cmd.exit_code != 0:
            raise DomainError(
                MessageCode.TASK_CHECK_RED_ON_CLOSE, position=position, command=cmd.command
            )
    for position, atk in enumerate(got.attacks, start=1):
        if atk.exit_code != atk.expected_exit:
            raise DomainError(
                MessageCode.TASK_CHECK_ATTACK_EXIT,
                position=position,
                expected=atk.expected_exit,
                got=atk.exit_code,
            )
        if atk.kind is AttackKind.mutant and (atk.clean is None or atk.clean.exit_code != 0):
            raise _refuse("mutant_clean_missing")
    for position, cmd in enumerate(got.base_tests or [], start=1):
        if cmd.exit_code != 0:
            raise DomainError(
                MessageCode.TASK_CHECK_BASE_RED, position=position, command=cmd.command
            )
    for c in got.criteria:
        if c.verdict is CriterionVerdict.gaming:
            raise DomainError(MessageCode.TASK_CHECK_CRITERION_GAMING, path=c.path)
    return got


async def record(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    task_id: uuid.UUID,
    work_round: int,
    outcome: VerificationOutcome,
    from_state_id: uuid.UUID,
    into_state_id: uuid.UUID,
    caller: Caller,
    checker_identity_id: uuid.UUID | None,
    authors: list[Author] | None,
    lease: TaskLease | None,
    report: CheckReport,
    decision_id: uuid.UUID | None = None,
    commitment_id: uuid.UUID | None = None,
    contract_revision: int | None = None,
) -> Verification:
    """Write the record of one check. ``lease`` is the checker's own
    possession the move ended, where there was one: its reported cost and
    the time it was held are the check's cost.

    The checker's worker is the worker of the call (``app.current_worker``),
    read here and taken from no argument: a send-back recorded by a change of
    project passed none by hand while the move it made named the call's
    (third verification of task 06283377)."""
    worker_id = await workers_svc.session_worker(session)
    worker = await session.get(AgentWorker, worker_id) if worker_id is not None else None
    held: int | None = None
    if lease is not None and lease.released_at is not None:
        held = max(0, int((lease.released_at - lease.acquired_at).total_seconds()))
    row = Verification(
        org_id=org_id,
        task_id=task_id,
        work_round=work_round,
        outcome=outcome.value,
        from_state_id=from_state_id,
        into_state_id=into_state_id,
        checker_class=(
            "model"
            if caller.is_model
            else "system"
            if caller.cls is CallerClass.system
            else "person"
        ),
        checker_identity_id=checker_identity_id,
        worker_id=worker_id,
        model=worker.model if worker is not None else None,
        provider=worker.provider if worker is not None else None,
        author_worker_ids=[a.worker_id for a in authors or []],
        author_models=[a.model or "" for a in authors or []],
        authors_known=authors is not None,
        sha=report.sha,
        commands=[c.model_dump() for c in report.commands],
        assertions=[a.model_dump(mode="json") for a in report.assertions],
        attacks=[a.model_dump(mode="json") for a in report.attacks],
        base_tests=(
            [c.model_dump() for c in report.base_tests] if report.base_tests is not None else None
        ),
        changed_paths=report.changed_paths,
        criteria=[c.model_dump(mode="json") for c in report.criteria],
        commitment_id=commitment_id,
        contract_revision=contract_revision,
        cause=report.cause.value if report.cause is not None else None,
        decision_id=decision_id,
        cost_tokens=lease.cost_tokens if lease is not None else None,
        cost_credits=lease.cost_credits if lease is not None else None,
        held_seconds=held,
    )
    session.add(row)
    await session.flush()
    return row


class ReopenCause(enum.StrEnum):
    """Why the work a check closed came back (``Verification.reopen_cause``).

    ``reopen``: the work itself, moved back by somebody, or a change of
    workflow a model caused. ``reconfiguration``: a person or the system
    changed the workflow and the task was realigned out of a state that
    ended the work. That says nothing about the check, so the rate of
    escaped defects leaves it out (``escape_rates``)."""

    reopen = "reopen"
    reconfiguration = "reconfiguration"


async def mark_reopened(
    session: AsyncSession,
    *,
    task_id: uuid.UUID,
    closed_round: int,
    by_identity_id: uuid.UUID | None,
    cause: ReopenCause,
) -> uuid.UUID | None:
    """Write a reopen onto the verification that closed the round being
    reopened, with its cause, and return its id; None when no check closed
    it (a person closed it by hand, or it closed before this record
    existed).

    The latest closing check of that round, not yet reopened: a round is
    closed once, and a second reopen of the same round cannot happen
    without a close in between, which starts a new round."""
    target = (
        select(Verification.id)
        .where(
            Verification.task_id == task_id,
            Verification.work_round == closed_round,
            Verification.outcome.in_([o.value for o in CLOSING_OUTCOMES]),
            Verification.reopened_at.is_(None),
        )
        .order_by(Verification.recorded_at.desc(), Verification.id.desc())
        .limit(1)
        .scalar_subquery()
    )
    return (
        await session.execute(
            update(Verification)
            .where(Verification.id == target)
            .values(
                reopened_at=func.now(),
                reopened_by_identity_id=by_identity_id,
                reopen_cause=cause.value,
            )
            .returning(Verification.id)
            .execution_options(synchronize_session=False)
        )
    ).scalar_one_or_none()


async def get(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, verification_id: uuid.UUID
) -> Verification:
    """One check, for a member: not found when it is not this workspace's
    or its task is in the bin, as the task's own reads answer."""
    await require_role(session, org_id, actor_id, Role.member)
    row = (
        await session.execute(
            select(Verification)
            .join(Task, Task.id == Verification.task_id)
            .where(
                Verification.id == verification_id,
                Verification.org_id == org_id,
                Task.deleted_at.is_(None),
            )
        )
    ).scalar_one_or_none()
    if row is None:
        raise NotFoundError(MessageCode.TASK_NOT_FOUND)
    return row


def texts(v: Verification) -> dict[str, Any]:
    """The texts of a check's report under the paths its reads quote them by
    and ``read_text`` continues them, such as ``assertions/<i>/note`` and
    ``attacks/<i>/note``, the index being the entry's place in the report."""
    return {
        "commands": list(v.commands or []),
        "assertions": list(v.assertions or []),
        "attacks": list(v.attacks or []),
        "base_tests": list(v.base_tests or []),
        "criteria": list(v.criteria or []),
    }


async def list_for_task(
    session: AsyncSession, *, org_id: uuid.UUID, actor_id: uuid.UUID, task_id: uuid.UUID
) -> list[Verification]:
    """The checks of one task, oldest first."""
    await require_role(session, org_id, actor_id, Role.member)
    return list(
        (
            await session.execute(
                select(Verification)
                .where(Verification.org_id == org_id, Verification.task_id == task_id)
                .order_by(Verification.recorded_at, Verification.id)
            )
        )
        .scalars()
        .all()
    )


async def list_recorded(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    since: dt.datetime | None = None,
    until: dt.datetime | None = None,
    after: tuple[dt.datetime, uuid.UUID] | None = None,
    limit: int = 100,
) -> list[Verification]:
    """The checks of the whole workspace, oldest first, recorded in a window
    (``since`` inclusive, ``until`` exclusive). Paged by the keyset
    ``(recorded_at, id)``: ``after`` is the last row of the previous page.
    The history grows without bound, so it is never read whole."""
    await require_role(session, org_id, actor_id, Role.member)
    stmt = select(Verification).where(Verification.org_id == org_id)
    if since is not None:
        stmt = stmt.where(Verification.recorded_at >= since)
    if until is not None:
        stmt = stmt.where(Verification.recorded_at < until)
    if after is not None:
        at, last_id = after
        stmt = stmt.where(
            (Verification.recorded_at > at)
            | ((Verification.recorded_at == at) & (Verification.id > last_id))
        )
    stmt = stmt.order_by(Verification.recorded_at, Verification.id).limit(limit)
    return list((await session.execute(stmt)).scalars().all())


@dataclass(frozen=True, slots=True)
class EscapeRate:
    """The checks one configuration closed, and how many were reopened.

    A configuration is who checked (``checker_class``), with which model
    and provider, and whether that model is one the work was written with
    (``same_model``: None where the checker or every author declared no
    model, so that independence is never claimed on a guess)."""

    checker_class: str
    model: str | None
    provider: str | None
    same_model: bool | None
    closed: int
    reopened: int

    @property
    def rate(self) -> float | None:
        return self.reopened / self.closed if self.closed else None


async def escape_rates(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    since: dt.datetime | None = None,
) -> list[EscapeRate]:
    """The rate of escaped defects per configuration of the check: of the
    work each configuration closed, the share reopened afterwards. One
    query over the record (``task_verifications``), nothing estimated.

    A reopen is the escape this can see. A defect found in use and fixed
    under another task, or by a commit that names the task, does not reopen
    it, and is not counted here. A close a person's change of workflow
    reopened (``ReopenCause.reconfiguration``) is counted neither as closed
    nor as reopened: whether that check let a defect through is unknown."""
    await require_role(session, org_id, actor_id, Role.member)
    declared = and_(
        Verification.model.is_not(None),
        func.cardinality(Verification.author_models) > 0,
        func.array_position(Verification.author_models, "").is_(None),
    )
    same_model = case(
        (
            declared,
            func.array_position(Verification.author_models, Verification.model).is_not(None),
        ),
        else_=null(),
    ).label("same_model")
    q = (
        select(
            Verification.checker_class,
            Verification.model,
            Verification.provider,
            same_model,
            func.count().label("closed"),
            func.count(Verification.reopened_at).label("reopened"),
        )
        .where(
            Verification.org_id == org_id,
            Verification.outcome.in_([o.value for o in CLOSING_OUTCOMES]),
            Verification.reopen_cause.is_distinct_from(ReopenCause.reconfiguration.value),
        )
        .group_by(
            Verification.checker_class,
            Verification.model,
            Verification.provider,
            same_model,
        )
        .order_by(Verification.checker_class, Verification.model, Verification.provider)
    )
    if since is not None:
        q = q.where(Verification.recorded_at >= since)
    out: list[EscapeRate] = []
    for checker_class, model, provider, same, closed, reopened in (await session.execute(q)).all():
        out.append(
            EscapeRate(
                checker_class=checker_class,
                model=model,
                provider=provider,
                same_model=same,
                closed=int(closed),
                reopened=int(reopened),
            )
        )
    return out
