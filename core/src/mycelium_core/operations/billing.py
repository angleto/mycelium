"""Billing on the operation registry (docs/adr/0068, docs/adr/0109).

One operation so far: the autonomous budget's status, the owner's. It was a
garden-health sensor, which every member reads, and the spend and the cap
went with it (task 2d7930d4). It is here, on both surfaces, so the owner and
the owner's agents keep reading it where the money is.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.services import autonomous_budget as budget_svc

BILLING = "billing"


class BillingNoArgs(BaseModel):
    model_config = ConfigDict(extra="forbid")


class AutonomousBudgetOut(BaseModel):
    enabled: bool
    paused: bool
    # None when running; "kill_switch" or "budget_exceeded" when paused.
    reason: str | None
    # Credits the autonomous jobs spent since the start of the UTC day.
    spent_today: Decimal
    # The daily cap, or None when uncapped.
    cap: Decimal | None


@operation(
    "billing.autonomous_budget",
    domain=BILLING,
    kind=Kind.READ,
    access="billing:read",
    params=BillingNoArgs,
    result=AutonomousBudgetOut,
)
async def autonomous_budget(ctx: OpCtx, _p: BillingNoArgs) -> AutonomousBudgetOut:
    """The autonomous jobs' budget today: whether they run, the credits they
    spent since the start of the UTC day and the daily cap. The owner's:
    anyone else is refused with ``economics.owner_only``."""
    st = await budget_svc.status_for(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    return AutonomousBudgetOut(
        enabled=st.enabled,
        paused=st.paused,
        reason=st.reason,
        spent_today=st.spent_today,
        cap=st.cap,
    )
