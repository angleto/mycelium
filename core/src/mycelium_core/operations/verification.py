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
from mycelium_core.services import economics
from mycelium_core.services import verifications as svc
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
    commands: list[dict[str, Any]]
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
    with their exit codes, why a failed one failed, what it cost, and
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
