"""The machines that start agents for a person, and the orders to start one
(docs/adr/0121, amendment of 2026-12-22, decisions 3, 4 and 8).

An orchestrator is a process on the person's machine. It registers what the
machine offers and asks, every few seconds, whether there is something to do;
nothing here reaches into the machine. An order is a record: a person writes
it, one machine takes it at most once, and nothing starts it again. An agent
started twice on one instruction does its work twice, and one never started
is visible on the page.

No path of a folder is stored: a project is a name, and why an order did not
start is a value of :class:`OrderReason`, not the words of a program, which
name folders ("fatal: '/home/x/y' already exists").
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    Index,
    Integer,
    String,
    Text,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import ARRAY, JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.agent_session import SERVICE_KEY_PATTERN
from mycelium_core.models.agent_session_message import MAX_BODY_CHARS
from mycelium_core.models.base import Base, OrgScopedMixin, TimestampMixin, UUIDPKMixin

#: An instruction is the first message of its session, and as long as one.
MAX_INSTRUCTION_CHARS = MAX_BODY_CHARS


class PermissionMode(enum.StrEnum):
    """What an agent may do without asking, ours and not a service's: each
    driver maps it to its own. Declared from the tightest to the loosest, and
    :meth:`within` reads that order."""

    READ_ONLY = "read_only"
    ASK = "ask"
    EDIT = "edit"
    NEVER_ASK = "never_ask"

    def within(self, ceiling: PermissionMode) -> bool:
        order = list(PermissionMode)
        return order.index(self) <= order.index(ceiling)


class OrderState(enum.StrEnum):
    """What is stored. ``expired`` and ``uncertain`` are read off the time
    (``services.agent_orders.OrderStatus``): no sweep has to run for an order
    to stop being startable."""

    QUEUED = "queued"
    CLAIMED = "claimed"
    STARTED = "started"
    #: The machine would not: outside its own limits.
    REFUSED = "refused"
    #: The machine tried and could not.
    FAILED = "failed"
    WITHDRAWN = "withdrawn"


class OrderReason(enum.StrEnum):
    """Why a machine did not start an order."""

    PROJECT_NOT_ALLOWED = "project_not_allowed"
    SERVICE_NOT_ALLOWED = "service_not_allowed"
    MODE_NOT_ALLOWED = "mode_not_allowed"
    NO_FREE_SEAT = "no_free_seat"
    #: Another driven session works in the folder, and no worktree was asked.
    FOLDER_IN_USE = "folder_in_use"
    WORKTREE_FAILED = "worktree_failed"
    SERVICE_NOT_FOUND = "service_not_found"
    SERVICE_NOT_SIGNED_IN = "service_not_signed_in"
    SERVICE_FAILED = "service_failed"


#: The reasons of a refusal; the others are of a failure.
REFUSALS = frozenset(
    {
        OrderReason.PROJECT_NOT_ALLOWED,
        OrderReason.SERVICE_NOT_ALLOWED,
        OrderReason.MODE_NOT_ALLOWED,
        OrderReason.NO_FREE_SEAT,
        OrderReason.FOLDER_IN_USE,
    }
)


def _in(column: str, values: type[enum.StrEnum]) -> str:
    return f"{column} IN ({', '.join(repr(v.value) for v in values)})"


class AgentMachine(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "agent_machines"
    __table_args__ = (
        UniqueConstraint("org_id", "token_id", "name", name="uq_agent_machines_token_name"),
        CheckConstraint("seats BETWEEN 1 AND 64", name="ck_agent_machines_seats"),
    )

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: The credential that registered it, and the only one that takes its
    #: orders. No foreign key, as ``agent_sessions.opened_by_token_id``.
    token_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    #: The label its sessions carry (``agent_sessions.machine``).
    name: Mapped[str] = mapped_column(String(128), nullable=False)
    #: The projects it may work in, by name.
    projects: Mapped[list[str]] = mapped_column(ARRAY(String(128)), nullable=False)
    #: How many agents it runs at once.
    seats: Mapped[int] = mapped_column(Integer, nullable=False)
    #: What it offers: ``services.agent_orders.AgentService``, one per service.
    services: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    heard_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: Moves when what it offers changes, not when it is heard: an order a
    #: person is asked to confirm is compared with this.
    version: Mapped[int] = mapped_column(Integer, nullable=False, server_default=text("1"))


class AgentOrder(UUIDPKMixin, OrgScopedMixin, TimestampMixin, Base):
    __tablename__ = "agent_orders"
    __table_args__ = (
        CheckConstraint(_in("state", OrderState), name="ck_agent_orders_state"),
        CheckConstraint(_in("mode", PermissionMode), name="ck_agent_orders_mode"),
        CheckConstraint(_in("reason", OrderReason), name="ck_agent_orders_reason"),
        CheckConstraint(f"service ~ '{SERVICE_KEY_PATTERN}'", name="ck_agent_orders_service"),
        CheckConstraint(
            f"char_length(instruction) BETWEEN 1 AND {MAX_INSTRUCTION_CHARS}",
            name="ck_agent_orders_instruction",
        ),
        Index("ix_agent_orders_machine", "machine_id", "created_at"),
        Index("ix_agent_orders_org", "org_id", "created_at"),
    )

    machine_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_machines.id", ondelete="CASCADE"), nullable=False
    )
    author_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    project: Mapped[str] = mapped_column(String(128), nullable=False)
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="SET NULL"), nullable=True
    )
    #: Read by its author and by the credential that takes the order only.
    instruction: Mapped[str | None] = mapped_column(Text, nullable=True)
    service: Mapped[str] = mapped_column(String(32), nullable=False)
    #: NULL: the service's own default.
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)
    mode: Mapped[str] = mapped_column(String(16), nullable=False)
    worktree: Mapped[bool] = mapped_column(Boolean, nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    state_since: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    reason: Mapped[str | None] = mapped_column(String(32), nullable=True)
    #: The person took it back after a machine had taken it: the session it
    #: becomes is asked to end as soon as it is reported.
    stop_asked: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false"), default=False
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )
