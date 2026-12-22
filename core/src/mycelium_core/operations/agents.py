"""Machines, orders to start an agent, and stops, bound to REST and MCP
(docs/adr/0121, amendment of 2026-12-22; docs/adr/0068).

What a person decides (write an order, withdraw it, stop) is reserved: over
MCP it is a proposal they confirm. No result here carries an order's
instruction but the claim, to the machine that takes the order, and the read
its author makes, and both are REST only.
"""

from __future__ import annotations

import datetime as dt
import uuid
from typing import Literal

from pydantic import BaseModel, ConfigDict, Field

from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.agent_order import MAX_INSTRUCTION_CHARS, OrderReason, PermissionMode
from mycelium_core.models.agent_session_message import DrivenFailure
from mycelium_core.operations import Kind, NullMeans, OpCtx, Target, null, operation
from mycelium_core.services import agent_orders as svc
from mycelium_core.services.session_messages import Status

AGENTS = "agents"

_MACHINE_ONLY = (
    "called by the orchestrator on a person's machine, with the credential that registered it; "
    "a model that could call it would take an order meant for that machine"
)
_AUTHOR_ONLY = "the instruction is its author's to read, in their own session, and no model's"


class AgentMachineOut(BaseModel):
    id: uuid.UUID
    name: str
    mine: bool = Field(description="Registered by you: only its person orders it.")
    heard: bool = Field(
        description="It asked for work within the last minute. An order to one that is not "
        "heard is refused."
    )
    heard_at: dt.datetime
    seats: int = Field(description="How many agents it runs at once.")
    projects: list[str] = Field(description="The projects it may work in, by name.")
    services: list[svc.AgentService]


class AgentOrderOut(BaseModel):
    id: uuid.UUID
    machine_id: uuid.UUID
    machine: str
    mine: bool = Field(description="Written by you.")
    project: str
    task_id: uuid.UUID | None
    service: str
    service_name: str | None
    model: str | None
    mode: PermissionMode
    worktree: bool
    status: svc.OrderStatus = Field(
        description="queued; claimed (its machine took it); started (see session_id); refused "
        "or failed (see reason); withdrawn; expired (nobody took it within five minutes: it "
        "never starts); uncertain (taken over two minutes ago and not reported: it may have "
        "started). Nothing is started again on its own."
    )
    status_since: dt.datetime
    created_at: dt.datetime
    reason: OrderReason | None
    stop_asked: bool = Field(
        description="Withdrawn while its machine was starting it: the session it becomes is "
        "asked to end."
    )
    session_id: uuid.UUID | None


class StopOut(BaseModel):
    session_id: uuid.UUID
    title: str | None
    project: str | None
    machine: str | None
    status: Status | None = Field(
        description="queued: not carried out yet, and it waits for the machine if that is off; "
        "claimed; delivered: the session ended and what its agents held is free; failed; "
        "uncertain; not_delivered: the session ended first. null: nothing on its machine can "
        "end it, so end it where it runs."
    )
    status_since: dt.datetime | None
    failure: DrivenFailure | None = Field(
        description="Why, when an orchestrator says so. What a terminal's relay said is with "
        "the session's messages."
    )


def _machine(m: svc.MachineView) -> AgentMachineOut:
    return AgentMachineOut(
        id=m.id,
        name=m.name,
        mine=m.mine,
        heard=m.heard,
        heard_at=m.heard_at,
        seats=m.seats,
        projects=m.projects,
        services=m.services,
    )


def _order(o: svc.OrderView) -> AgentOrderOut:
    return AgentOrderOut(
        id=o.id,
        machine_id=o.machine_id,
        machine=o.machine,
        mine=o.mine,
        project=o.project,
        task_id=o.task_id,
        service=o.service,
        service_name=o.service_name,
        model=o.model,
        mode=o.mode,
        worktree=o.worktree,
        status=o.status,
        status_since=o.status_since,
        created_at=o.created_at,
        reason=o.reason,
        stop_asked=o.stop_asked,
        session_id=o.session_id,
    )


def _stop(s: svc.StopView) -> StopOut:
    return StopOut(
        session_id=s.session_id,
        title=s.title,
        project=s.project,
        machine=s.machine,
        status=s.status,
        status_since=s.status_since,
        failure=s.failure,
    )


# ----- the machine -------------------------------------------------------------


class MachineRegisterIn(BaseModel):
    # Refused rather than dropped: an orchestrator that sent its folders
    # would go on sending them, and nobody would know.
    model_config = ConfigDict(extra="forbid")

    name: svc.PlainName = Field(
        description="The machine's label, the one its sessions are opened with.",
    )
    projects: list[svc.PlainName] = Field(
        max_length=200, description="The projects it may work in: names, never paths."
    )
    seats: int = Field(ge=1, le=64)
    services: list[svc.AgentService] = Field(max_length=32)


@operation(
    "agents.machine_register",
    domain=AGENTS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=MachineRegisterIn,
    result=AgentMachineOut,
    only="rest",
    why=_MACHINE_ONLY,
)
async def machine_register(ctx: OpCtx, p: MachineRegisterIn) -> AgentMachineOut:
    """Say what this machine offers now, whole: what is left out is no longer
    offered. The same credential and name find the same machine."""
    return _machine(
        await svc.register(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            name=p.name,
            projects=p.projects,
            seats=p.seats,
            services=p.services,
        )
    )


class MachinePollIn(BaseModel):
    machine_id: uuid.UUID
    free_seats: int = Field(ge=0, le=64, description="0 takes no order; stops come anyway.")


class ClaimedOrderOut(BaseModel):
    id: uuid.UUID
    project: str
    task_id: uuid.UUID | None
    instruction: str | None
    service: str
    model: str | None
    mode: PermissionMode
    worktree: bool


class PendingStopOut(BaseModel):
    message_id: uuid.UUID = Field(description="Report it with sessions.message_outcome.")
    session_id: uuid.UUID
    host_ref: str
    service: str


class MachinePollOut(BaseModel):
    stops: list[PendingStopOut] = Field(
        description="End these sessions before anything else. Handed out at every call until "
        "each has an outcome."
    )
    order: ClaimedOrderOut | None = Field(
        description="An order that is now this machine's, handed out once. None while there "
        "are stops."
    )


@operation(
    "agents.machine_poll",
    domain=AGENTS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=MachinePollIn,
    result=MachinePollOut,
    only="rest",
    why=_MACHINE_ONLY,
)
async def machine_poll(ctx: OpCtx, p: MachinePollIn) -> MachinePollOut:
    """Say the machine is there and take what waits for it: every stop, or
    else one order."""
    stops, order = await svc.poll(
        ctx.session,
        org_id=ctx.org_id,
        actor_id=ctx.actor_id,
        machine_id=p.machine_id,
        free_seats=p.free_seats,
    )
    return MachinePollOut(
        stops=[
            PendingStopOut(
                message_id=s.message_id,
                session_id=s.session_id,
                host_ref=s.host_ref,
                service=s.service,
            )
            for s in stops
        ],
        order=None
        if order is None
        else ClaimedOrderOut(
            id=order.id,
            project=order.project,
            task_id=order.task_id,
            instruction=order.instruction,
            service=order.service,
            model=order.model,
            mode=order.mode,
            worktree=order.worktree,
        ),
    )


class OrderReportIn(BaseModel):
    model_config = ConfigDict(extra="forbid")

    order_id: uuid.UUID
    outcome: Literal["started", "refused", "failed"]
    session_id: uuid.UUID | None = Field(
        default=None, description="With started, and only with it: the session it became."
    )
    reason: OrderReason | None = Field(
        default=None,
        description="With refused (outside the machine's limits) or failed (it tried). A value "
        "and not words: a program's words name folders.",
    )


@operation(
    "agents.order_report",
    domain=AGENTS,
    kind=Kind.WRITE,
    access="tasks:write",
    params=OrderReportIn,
    result=AgentOrderOut,
    only="rest",
    why=_MACHINE_ONLY,
)
async def order_report(ctx: OpCtx, p: OrderReportIn) -> AgentOrderOut:
    """Say what became of an order this machine took. The first answer
    counts, however late it comes. Answered as not found, the person removed
    the machine meanwhile: end the session it started."""
    return _order(
        await svc.report(
            ctx.session,
            org_id=ctx.org_id,
            actor_id=ctx.actor_id,
            order_id=p.order_id,
            outcome=p.outcome,
            session_id=p.session_id,
            reason=p.reason,
        )
    )


# ----- the person --------------------------------------------------------------


class MachinesIn(BaseModel):
    pass


class MachinesOut(BaseModel):
    machines: list[AgentMachineOut] = Field(description="Yours first, then the last heard.")


@operation(
    "agents.machines",
    domain=AGENTS,
    kind=Kind.READ,
    access="tasks:read",
    params=MachinesIn,
    result=MachinesOut,
)
async def machines(ctx: OpCtx, p: MachinesIn) -> MachinesOut:
    """The machines that can start agents in this workspace: which are heard,
    and what each offers (projects, services, models, permission modes)."""
    found = await svc.machines(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    return MachinesOut(machines=[_machine(m) for m in found])


class MachineRefIn(BaseModel):
    machine_id: uuid.UUID


class MachineForgottenOut(BaseModel):
    machine_id: uuid.UUID


@operation(
    "agents.machine_forget",
    domain=AGENTS,
    kind=Kind.DESTRUCTIVE,
    access="tasks:write",
    params=MachineRefIn,
    result=MachineForgottenOut,
    only="rest",
    why="a person tidies their own list of machines; nothing a model needs to propose",
)
async def machine_forget(ctx: OpCtx, p: MachineRefIn) -> MachineForgottenOut:
    """Remove a machine of yours that is no longer heard, with its orders."""
    await svc.forget(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, machine_id=p.machine_id)
    return MachineForgottenOut(machine_id=p.machine_id)


class OrdersIn(BaseModel):
    limit: int = Field(50, ge=1, le=200)


class OrdersOut(BaseModel):
    orders: list[AgentOrderOut] = Field(description="Newest first. Never the instruction.")


@operation(
    "agents.orders",
    domain=AGENTS,
    kind=Kind.READ,
    access="tasks:read",
    params=OrdersIn,
    result=OrdersOut,
)
async def orders(ctx: OpCtx, p: OrdersIn) -> OrdersOut:
    """The latest orders to start an agent in this workspace, with what became
    of each: its machine, service and state, never its instruction."""
    found = await svc.orders(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, limit=p.limit)
    return OrdersOut(orders=[_order(o) for o in found])


class OrderWriteIn(BaseModel):
    machine_id: uuid.UUID
    project: str = Field(description="One of the machine's, by name.")
    service: str = Field(description="The key of one of the machine's services.")
    mode: PermissionMode = Field(
        description="What it may do without asking: read_only; ask (before acting); edit "
        "(files, without asking); never_ask."
    )
    task_id: uuid.UUID | None = Field(
        default=None,
        json_schema_extra=null(NullMeans.keeps),
        description="The task to work on. This, an instruction, or both.",
    )
    instruction: str | None = Field(
        default=None,
        json_schema_extra=null(NullMeans.keeps),
        description=f"What to do, up to {MAX_INSTRUCTION_CHARS} characters. The order shows it "
        "to its author alone, but from the start it is the first prompt of the session, which "
        "the workspace reads, redacted, like any last prompt.",
    )
    model: str | None = Field(
        default=None,
        json_schema_extra=null(NullMeans.keeps),
        description="One of the service's models; left out, its own default.",
    )
    worktree: bool = Field(
        default=True, description="Work in a working copy of its own, beside the others."
    )


def _wanted(p: OrderWriteIn) -> svc.Wanted:
    return svc.Wanted(
        machine_id=p.machine_id,
        project=p.project,
        task_id=p.task_id,
        instruction=p.instruction,
        service=p.service,
        model=p.model,
        mode=p.mode,
        worktree=p.worktree,
    )


async def _admit(ctx: OpCtx, p: OrderWriteIn) -> None:
    await svc.admit(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, wanted=_wanted(p))


@operation(
    "agents.order_write",
    domain=AGENTS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=OrderWriteIn,
    result=AgentOrderOut,
    targets=(Target("agent_machines", "machine_id"), Target("tasks", "task_id")),
    admit=_admit,
)
async def order_write(ctx: OpCtx, p: OrderWriteIn) -> AgentOrderOut:
    """Order one of your machines to start an agent, on a task or an
    instruction. It starts at most once, within five minutes or never. Yours
    to decide: over MCP it is a proposal you confirm."""
    return _order(
        await svc.write(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, wanted=_wanted(p))
    )


class OrderRefIn(BaseModel):
    order_id: uuid.UUID


@operation(
    "agents.order_withdraw",
    domain=AGENTS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=OrderRefIn,
    result=AgentOrderOut,
    targets=(Target("agent_orders", "order_id"),),
)
async def order_withdraw(ctx: OpCtx, p: OrderRefIn) -> AgentOrderOut:
    """Take back an order you wrote. If its machine is already starting it,
    the session it becomes is asked to end. Yours to decide: over MCP it is a
    proposal you confirm."""
    return _order(
        await svc.withdraw(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, order_id=p.order_id
        )
    )


class OrderInstructionOut(BaseModel):
    order_id: uuid.UUID
    instruction: str | None


@operation(
    "agents.order_instruction",
    domain=AGENTS,
    kind=Kind.READ,
    access="tasks:read",
    params=OrderRefIn,
    result=OrderInstructionOut,
    only="rest",
    why=_AUTHOR_ONLY,
)
async def order_instruction(ctx: OpCtx, p: OrderRefIn) -> OrderInstructionOut:
    """The instruction of an order you wrote. Nobody else reads it here: its
    machine is given it when it takes the order."""
    words = await svc.instruction(
        ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, order_id=p.order_id
    )
    return OrderInstructionOut(order_id=p.order_id, instruction=words)


class StoppedOut(BaseModel):
    sessions: list[StopOut] = Field(description="What was asked of each session.")
    withdrawn: list[uuid.UUID] = Field(description="The orders that will not start.")
    stopping: list[uuid.UUID] = Field(
        description="The orders a machine was starting: each session is asked to end as soon "
        "as it is there."
    )


def _stopped(done: svc.Stopped) -> StoppedOut:
    return StoppedOut(
        sessions=[_stop(s) for s in done.sessions],
        withdrawn=done.withdrawn,
        stopping=done.stopping,
    )


@operation(
    "agents.machine_stop",
    domain=AGENTS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=MachineRefIn,
    result=StoppedOut,
    targets=(Target("agent_machines", "machine_id"),),
)
async def machine_stop(ctx: OpCtx, p: MachineRefIn) -> StoppedOut:
    """Stop every session of one of your machines, and the orders that would
    open one. A machine that is off is given the stop first thing when it is
    back. Read what became of each with agents.stops. Yours to decide: over
    MCP it is a proposal you confirm."""
    return _stopped(
        await svc.stop(
            ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, machine_id=p.machine_id
        )
    )


class StopAllIn(BaseModel):
    pass


# Apart from ``agents.machine_stop``: with one operation and an optional
# machine, a machine left out by mistake would stop everything.
@operation(
    "agents.stop_all",
    domain=AGENTS,
    kind=Kind.WRITE,
    access=HUMAN_ONLY,
    params=StopAllIn,
    result=StoppedOut,
    targets=(),
)
async def stop_all(ctx: OpCtx, p: StopAllIn) -> StoppedOut:
    """Stop every session you opened, on every machine and in a terminal too,
    and the orders that would open one. As agents.machine_stop otherwise.
    Yours to decide: over MCP it is a proposal you confirm."""
    return _stopped(
        await svc.stop(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id, machine_id=None)
    )


class StopsIn(BaseModel):
    pass


class StopsOut(BaseModel):
    stops: list[StopOut] = Field(
        description="Newest first: every one not carried out yet, and the rest of two weeks."
    )


@operation(
    "agents.stops",
    domain=AGENTS,
    kind=Kind.READ,
    access="tasks:read",
    params=StopsIn,
    result=StopsOut,
)
async def stops(ctx: OpCtx, p: StopsIn) -> StopsOut:
    """What became of the stops you asked for, one per session."""
    found = await svc.stops(ctx.session, org_id=ctx.org_id, actor_id=ctx.actor_id)
    return StopsOut(stops=[_stop(s) for s in found])
