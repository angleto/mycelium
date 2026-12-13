"""What the boundary rule reads and writes (docs/adr/0119).

``session_reset_projects`` is a person's standing authorization: in this
project, sessions they open may be restarted by the rule. Only a person
writes it (``services.session_resets``); the CLI's token, which every process
of the user can read, never does, because it is what lets a rule end that
person's sessions and free what they held.

``agent_session_boundaries`` is one successful boundary of one session: the
task whose work note must carry the handoff, whether the session held it
(and so whether its successor takes it back), when the boundary opened, and
how it ended. A boundary ends in a reset only when the server, asked at the
end of a turn, found its handoff; the row then names that turn
(``prompt_id``), and is what the session's successor is accepted against. A
boundary lapses when a turn of the session begins after it. Rows go with
their session.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid

from sqlalchemy import (
    Boolean,
    CheckConstraint,
    DateTime,
    ForeignKey,
    String,
    UniqueConstraint,
    text,
)
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin

#: The longest project name the sessions table keeps (``agent_sessions.project``).
MAX_PROJECT_CHARS = 128


class SessionResetProject(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "session_reset_projects"
    __table_args__ = (
        UniqueConstraint("org_id", "user_id", "project", name="uq_session_reset_projects"),
        CheckConstraint(
            f"char_length(project) BETWEEN 1 AND {MAX_PROJECT_CHARS}",
            name="ck_session_reset_projects_project",
        ),
    )

    #: The person who authorized it, and whose sessions it covers: the rule
    #: acts only on sessions this person opened.
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    #: The name the hooks send for a session's project (docs/adr/0078 section
    #: 1): a directory's name, never a path.
    project: Mapped[str] = mapped_column(String(MAX_PROJECT_CHARS), nullable=False)
    authorized_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )


class BoundaryCause(enum.StrEnum):
    #: ``HEAD``'s reflog moved during the turn (said by the hook).
    HEAD_MOVED = "head_moved"
    #: A worker of the session moved a task into a state that checks work or
    #: ends it during the turn (read by the server).
    TASK_DELIVERED = "task_delivered"


class BoundaryEnd(enum.StrEnum):
    #: The server found the handoff at the end of the turn ``prompt_id`` and
    #: answered the hook with a reset.
    RESET = "reset"
    #: The hook reported a failure in the turn.
    FAILED = "failed"
    #: A turn of the session began after the boundary: the person, or the
    #: session, went on.
    LAPSED = "lapsed"


class AgentSessionBoundary(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "agent_session_boundaries"
    __table_args__ = (
        CheckConstraint(
            "cause IN ('head_moved', 'task_delivered')", name="ck_agent_session_boundaries_cause"
        ),
        CheckConstraint(
            "ended IS NULL OR ended IN ('reset', 'failed', 'lapsed')",
            name="ck_agent_session_boundaries_ended",
        ),
        CheckConstraint(
            "(ended IS NULL) = (ended_at IS NULL)", name="ck_agent_session_boundaries_ended_at"
        ),
        CheckConstraint(
            # Exactly a boundary that ended in a reset names its turn.
            "(prompt_id IS NOT NULL) = (ended IS NOT DISTINCT FROM 'reset')",
            name="ck_agent_session_boundaries_prompt",
        ),
        CheckConstraint(
            # Exactly a reset carries the order's token and its turn's start.
            "(order_token_hash IS NOT NULL) = (ended IS NOT DISTINCT FROM 'reset') "
            "AND (turn_started_at IS NOT NULL) = (ended IS NOT DISTINCT FROM 'reset')",
            name="ck_agent_session_boundaries_order",
        ),
        CheckConstraint(
            "redeemed_at IS NULL OR ended = 'reset'",
            name="ck_agent_session_boundaries_redeemed",
        ),
    )

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=False
    )
    #: The task whose work note carries the handoff.
    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    #: A worker of the session held the task when the boundary opened: the
    #: fresh session takes it back. False for a task the turn delivered,
    #: which moving into a checking station already gave back.
    held: Mapped[bool] = mapped_column(Boolean, nullable=False)
    cause: Mapped[str] = mapped_column(String(16), nullable=False)
    begun_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    ended: Mapped[str | None] = mapped_column(String(8), nullable=True)
    ended_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Claude Code's id of the turn at whose end the reset was decided
    #: (the ``prompt_id`` of its ``Stop``). Set exactly when ``ended`` is
    #: ``reset``.
    prompt_id: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: SHA-256 (hex) of the single-use token the decision handed the
    #: ``Stop`` hook for the launcher's order. The token itself is never
    #: stored: whoever holds it got it from the decision.
    order_token_hash: Mapped[str | None] = mapped_column(String(64), nullable=True)
    #: When the turn ``prompt_id`` began, as the ``Stop`` hook read it from
    #: the transcript (the machine's clock): what the launcher compares the
    #: Enters it saw with, never a time the order's sender gives it.
    turn_started_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When the launcher redeemed the order, right before typing ``/clear``.
    #: Set once: a second redemption finds it set and is refused.
    redeemed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
