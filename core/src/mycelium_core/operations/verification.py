"""The verification operations on the registry (ADR-0068): the record of a
task's checks, and the rate of defects that escape them (migration 0061,
docs/adr/0103).

The record itself is written by the move that ends a check
(``tasks.set_state``), never by an operation of its own: a row a caller
could write without moving the task would record a check nothing ended.
"""

from __future__ import annotations

import datetime as dt
import uuid
from decimal import Decimal
from typing import Any

from pydantic import AwareDatetime, BaseModel, Field

from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.operations.paging import decode_cursor, invalid, page
from mycelium_core.services import economics
from mycelium_core.services import task_moves as moves_svc
from mycelium_core.services import verifications as svc
from mycelium_core.services.caller import CallerClass
from mycelium_core.services.economics import Economic

TASKS = "tasks"


class TaskChecksIn(BaseModel):
    task_id: uuid.UUID = Field(description="The task whose checks are listed.")


class CheckOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    work_round: int
    outcome: str
    from_state_id: uuid.UUID | None
    into_state_id: uuid.UUID | None
    checker_class: str
    checker_identity_id: uuid.UUID | None
    worker_id: uuid.UUID | None
    model: str | None
    provider: str | None
    author_worker_ids: list[uuid.UUID]
    author_models: list[str]
    authors_known: bool = Field(
        description="False when a model nobody can be named for worked in the round: the "
        "authors are then not listed, and only a person closes it."
    )
    sha: str | None
    commands: list[svc.AcceptanceCommand] = Field(
        description="The acceptance commands, in the order they ran, with their exit codes and, "
        "where the checker counted it, how many elements each examined (checked_count; null "
        "when it counts nothing and in checks recorded before it existed)."
    )
    assertions: list[svc.AssertionResult] = Field(
        default_factory=list,
        description="The check of each assertion of the task's contract, by number.",
    )
    attacks: list[svc.Attack] = Field(
        default_factory=list,
        description="The attacks run on the delivery, each with the exit code it expected.",
    )
    base_tests: list[svc.AcceptanceCommand] | None = Field(
        default=None, description="The base commit's tests, rerun on the delivery."
    )
    changed_paths: list[str] | None = Field(
        default=None, description="The paths the round's diff touches, as reported."
    )
    criteria: list[svc.CriterionJudgment] = Field(
        default_factory=list,
        description="The judgment of each criterion (test, gate, measurement configuration) "
        "the round changed.",
    )
    commitment_id: uuid.UUID | None = Field(
        default=None, description="The attempt's commitment the check ended."
    )
    contract_revision: int | None = Field(
        default=None, description="The revision of the contract the check was judged against."
    )
    cause: str | None = Field(
        description="spec, implementation, gate or tool, as the checker classified it; "
        "realigned: a change of the task's workflow took it out of the station."
    )
    decision_id: uuid.UUID | None = Field(
        default=None, description="The person's decision a wontfix close carried out."
    )
    # What the possession cost: the owner's (docs/adr/0109), null for anyone else.
    cost_tokens: Economic[int]
    cost_credits: Economic[Decimal]
    held_seconds: int | None
    recorded_at: dt.datetime
    reopened_at: dt.datetime | None
    reopen_cause: str | None = Field(
        description="reopen, or reconfiguration: a person changed the workflow, which the "
        "escape rate leaves out."
    )


@operation(
    "tasks.checks",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=TaskChecksIn,
    result=list[CheckOut],
)
async def checks(ctx: OpCtx, p: TaskChecksIn) -> list[CheckOut]:
    """The checks of one task, oldest first: who checked it, with which model,
    whose work it was, the outcome, the commit and the acceptance commands
    with their exit codes and what each examined, why a failed one failed, what it cost, and
    whether the work it closed was reopened afterwards."""
    rows = await svc.list_for_task(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, task_id=p.task_id
    )
    grant = await ctx.economic_grant()
    return [_check_out(r, grant) for r in rows]


_ECONOMIC_CHECK_FIELDS = frozenset({"cost_tokens", "cost_credits"})


def _check_out(r: Any, grant: economics.EconomicGrant | None) -> CheckOut:
    plain = {f: getattr(r, f) for f in CheckOut.model_fields if f not in _ECONOMIC_CHECK_FIELDS}
    return CheckOut(
        **plain,
        cost_tokens=Economic.of(grant, r.cost_tokens),
        cost_credits=Economic.of(grant, r.cost_credits),
    )


def _keyset(operation_name: str, cursor: str | None) -> tuple[dt.datetime, uuid.UUID] | None:
    if cursor is None:
        return None
    try:
        at, last_id = decode_cursor(cursor)
        return dt.datetime.fromisoformat(at), uuid.UUID(last_id)
    except (ValueError, TypeError) as exc:
        raise invalid(operation_name, "cursor") from exc


_SINCE = Field(
    default=None, description="From this instant on, inclusive. ISO-8601 with a UTC offset."
)
_UNTIL = Field(
    default=None, description="Before this instant, exclusive. ISO-8601 with a UTC offset."
)
_CURSOR = Field(
    default=None, description="The next_cursor the previous page gave; none starts at the oldest."
)
_LIMIT = Field(default=100, ge=1, le=500, description="Rows per page.")
_NEXT = Field(default=None, description="Pass it as cursor for the next page; none on the last.")


class CheckLogIn(BaseModel):
    since: AwareDatetime | None = _SINCE
    until: AwareDatetime | None = _UNTIL
    cursor: str | None = _CURSOR
    limit: int = _LIMIT


class CheckLogOut(BaseModel):
    items: list[CheckOut]
    next_cursor: str | None = _NEXT
    truncated: bool


@operation(
    "tasks.check_log",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=CheckLogIn,
    result=CheckLogOut,
)
async def check_log(ctx: OpCtx, p: CheckLogIn) -> CheckLogOut:
    """The checks of the whole workspace recorded in a window, oldest first,
    a page at a time: the same rows task_checks gives for one task, so a
    reading of verification (where work goes out of the checking station,
    and after how long) is a script rather than a call per task."""
    rows = await svc.list_recorded(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        since=p.since,
        until=p.until,
        after=_keyset("tasks.check_log", p.cursor),
        limit=p.limit + 1,
    )
    items, next_cursor, truncated = page(rows, p.limit, lambda r: [r.recorded_at, r.id])
    grant = await ctx.economic_grant()
    return CheckLogOut(
        items=[_check_out(r, grant) for r in items], next_cursor=next_cursor, truncated=truncated
    )


class TaskMovesIn(BaseModel):
    task_id: uuid.UUID | None = Field(default=None, description="Only this task's moves.")
    since: AwareDatetime | None = _SINCE
    until: AwareDatetime | None = _UNTIL
    from_state_id: uuid.UUID | None = Field(default=None, description="Only moves out of it.")
    into_state_id: uuid.UUID | None = Field(default=None, description="Only moves into it.")
    kind: moves_svc.MoveKind | None = Field(
        default=None,
        description="move: a change of state; take: a possession taken; handoff: the holder "
        "passing the work into the checking station the move entered.",
    )
    cursor: str | None = _CURSOR
    limit: int = _LIMIT


class MoveOut(BaseModel):
    id: uuid.UUID
    task_id: uuid.UUID
    work_round: int
    kind: moves_svc.MoveKind
    from_state_id: uuid.UUID | None
    from_state: str | None = Field(description="The state's name now; null if it was deleted.")
    into_state_id: uuid.UUID | None
    into_state: str | None = Field(description="The state's name now; null if it was deleted.")
    from_station: bool = Field(
        description="The state it left was a checking station at the move: leaving one is a "
        "check's outcome, not work."
    )
    mover_class: CallerClass = Field(
        description="person; agent, any credential that is not a person's (the CLI's "
        "token included); mediated, a model turning a person's instruction into calls "
        "(Telegram); system, the server acting on its own."
    )
    worker_id: uuid.UUID | None
    principal_identity_id: uuid.UUID | None
    moved_at: dt.datetime


class TaskMovesOut(BaseModel):
    items: list[MoveOut]
    next_cursor: str | None = _NEXT
    truncated: bool


@operation(
    "tasks.moves",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=TaskMovesIn,
    result=TaskMovesOut,
)
async def moves(ctx: OpCtx, p: TaskMovesIn) -> TaskMovesOut:
    """Who moved which task from where to where, and when, oldest first, a
    page at a time: every change of state, possession taken and handoff into
    a checking station, with the worker and the class of the mover. Narrow it
    by task, window, the state left or entered, and kind. Entering verify and
    the first move out of it are how long work waited for its check."""
    rows = await moves_svc.list_moves(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        task_id=p.task_id,
        since=p.since,
        until=p.until,
        from_state_id=p.from_state_id,
        into_state_id=p.into_state_id,
        kind=p.kind,
        after=_keyset("tasks.moves", p.cursor),
        limit=p.limit + 1,
    )
    items, next_cursor, truncated = page(rows, p.limit, lambda r: [r.move.moved_at, r.move.id])
    return TaskMovesOut(
        items=[
            MoveOut(
                id=r.move.id,
                task_id=r.move.task_id,
                work_round=r.move.work_round,
                kind=moves_svc.MoveKind(r.move.kind),
                from_state_id=r.move.from_state_id,
                from_state=r.from_state,
                into_state_id=r.move.into_state_id,
                into_state=r.into_state,
                from_station=r.move.from_station,
                mover_class=CallerClass(r.move.mover_class),
                worker_id=r.move.worker_id,
                principal_identity_id=r.move.principal_identity_id,
                moved_at=r.move.moved_at,
            )
            for r in items
        ],
        next_cursor=next_cursor,
        truncated=truncated,
    )


class EscapeRatesIn(BaseModel):
    since: AwareDatetime | None = Field(
        default=None,
        description="Count only checks recorded from this instant on. ISO-8601 with a UTC offset.",
    )


class EscapeRateOut(BaseModel):
    checker_class: str = Field(description="person, model or system.")
    model: str | None
    provider: str | None
    same_model: bool | None = Field(
        description="Whether the checker's model is one the work was written with. Null where "
        "the checker or an author declared no model."
    )
    closed: int = Field(
        description="Work this configuration closed, but for what a person's change of "
        "workflow reopened."
    )
    reopened: int = Field(description="Of it, reopened afterwards.")
    rate: float | None = Field(description="reopened / closed.")


@operation(
    "tasks.escape_rates",
    domain=TASKS,
    kind=Kind.READ,
    access="tasks:read",
    params=EscapeRatesIn,
    result=list[EscapeRateOut],
)
async def escape_rates(ctx: OpCtx, p: EscapeRatesIn) -> list[EscapeRateOut]:
    """How many defects escape the check, per configuration of the check: of
    the work each closed, the share reopened afterwards. A configuration is
    who checked (person or model), the model and provider, and whether that
    model is one the work was written with. A reopen is the escape this
    counts; a defect fixed under another task is not seen."""
    rows = await svc.escape_rates(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, since=p.since
    )
    return [
        EscapeRateOut(
            checker_class=r.checker_class,
            model=r.model,
            provider=r.provider,
            same_model=r.same_model,
            closed=r.closed,
            reopened=r.reopened,
            rate=r.rate,
        )
        for r in rows
    ]
