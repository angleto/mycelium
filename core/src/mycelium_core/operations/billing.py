"""Billing on the operation registry (docs/adr/0068, docs/adr/0109).

The autonomous budget's status, the owner's. It was a garden-health sensor,
which every member reads, and the spend and the cap went with it (task
2d7930d4). It is here, on both surfaces, so the owner and the owner's agents
keep reading it where the money is.

The workspace's model configuration (task 968ae858): which LLM and embedder
its calls reach, who pays for them, and which work the server starts on its
own with them. A member's read, with no secret in it: it says what an act
will spend before the act, which is a question every member and agent asks.
"""

from __future__ import annotations

from decimal import Decimal

from pydantic import BaseModel, ConfigDict

from mycelium_core.models.billing import CostBasis
from mycelium_core.operations import Kind, OpCtx, operation
from mycelium_core.services import autonomous_budget as budget_svc
from mycelium_core.services import workspace_configuration as config_svc
from mycelium_core.services.workspace_configuration import ModelUse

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


class LLMConfigurationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # What the workspace chose: local, openai, anthropic or scaleway.
    configured: str
    # What its calls reach: "local" when the choice cannot run (switched off,
    # or no key of its own and none of the platform's).
    provider: str
    # The model they reach; for local, the open model the server runs, or
    # None when it runs none (calls that need one do not run).
    model: str | None
    # Who pays: local (no tokens billed), our_key (the platform's key,
    # billed in credits) or byok (the workspace's own key).
    basis: CostBasis
    is_active: bool
    has_own_key: bool


class EmbedderConfigurationOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    # The local embedder, which every write and read uses at no token cost.
    local_model: str
    # The hosted tier that runs beside it, or None when there is none.
    hosted_provider: str | None
    hosted_model: str | None
    hosted_basis: CostBasis | None
    configured: str
    is_active: bool
    has_own_key: bool


class AutonomousModelWorkOut(BaseModel):
    model_config = ConfigDict(from_attributes=True)

    job: str
    uses: ModelUse
    # What makes the server start it.
    wakes_on: str
    on: bool
    # On, and the model it uses is billed in tokens.
    spends_tokens: bool


class ModelConfigurationOut(BaseModel):
    llm: LLMConfigurationOut
    embedder: EmbedderConfigurationOut
    autonomous: list[AutonomousModelWorkOut]


@operation(
    "billing.model_configuration",
    domain=BILLING,
    kind=Kind.READ,
    access="billing:read",
    params=BillingNoArgs,
    result=ModelConfigurationOut,
)
async def model_configuration(ctx: OpCtx, _p: BillingNoArgs) -> ModelConfigurationOut:
    """Which LLM and embedder this workspace's calls reach and who pays for
    them, and the work the server starts on its own with a model: what wakes
    each, whether it is on, and whether it spends tokens. Read it before an
    act that changes many bodies or asks many questions, to know what it
    will spend. Carries no key and no URL."""
    c = await config_svc.read(ctx.session, ctx.org_id)
    return ModelConfigurationOut(
        llm=LLMConfigurationOut.model_validate(c.llm),
        embedder=EmbedderConfigurationOut.model_validate(c.embedder),
        autonomous=[AutonomousModelWorkOut.model_validate(w) for w in c.autonomous],
    )
