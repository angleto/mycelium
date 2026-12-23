"""A session a person steers: one process of an agent host, with what it is
working on and whether it is waiting for them (docs/adr/0078).

A worker (``agent_worker``) answers "which of the sessions on this
credential holds this task". It cannot answer the question a person running
ten agents at once asks, "which of them needs me", for two reasons measured
on 2026-11-26: a worker is opened only by an agent about to take a task, so
a session that is reading or waiting for a permission has none (12 sessions
alive, 3 workers open); and one Claude Code session speaks through two
credentials, the CLI's in its hooks and the connector's in the agent, which
:func:`agent_workers.belongs_to` correctly refuses to merge. The session is
the row above both.

It is opened by the host's hooks, through the CLI, and it is a CLAIM with a
date: ``attention`` is what the host last said, ``attention_since`` when,
and the server derives nothing from it. Workers join it by presenting the
``join_key`` the opening returned, which only that session was given; see
``services/agent_sessions.join``.

What it does not hold, on purpose: a filesystem path (it would carry the
user's home directory into a store every member reads), a terminal address
(only the machine it is on can use one), or anything a decision reads.
"""

from __future__ import annotations

import datetime as dt
import enum
import hashlib
import uuid
from collections.abc import Iterable

from sqlalchemy import Boolean, CheckConstraint, DateTime, ForeignKey, String, text
from sqlalchemy.dialects.postgresql import ARRAY
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


def hash_join_key(key: str) -> str:
    """What is stored of a join key, and what a presented key is compared as."""
    return hashlib.sha256(key.strip().encode("utf-8")).hexdigest()


#: How a session's service names itself: a key, stored and compared, never
#: branched on (docs/adr/0121, amendment of 2026-12-22). Which services exist
#: is not known here, so a new one needs no migration and no release; the
#: form is bounded because the key identifies the session with ``host_ref``.
SERVICE_KEY_PATTERN = r"^[a-z0-9][a-z0-9_-]{0,31}$"

#: Shown as the service of a worker opened outside any session, so the page
#: stays complete. Reserved: no session may carry it.
UNKNOWN_SERVICE = "unknown"

MAX_SERVICE_NAME_CHARS = 64


class HostCapability(enum.StrEnum):
    """What a session's service can do, as whoever opens the session declares
    it (docs/adr/0078, amendment of 2026-12-17). Closed, unlike the services:
    the page has words for each and the server acts on some."""

    LIVE_REGISTRY = "live_registry"
    LIFECYCLE_EVENTS = "lifecycle_events"
    CONTEXT_INJECTION = "context_injection"
    WAKE = "wake"
    USAGE_EXPORT = "usage_export"
    HUB_SESSION_ID = "hub_session_id"
    #: The three of a driver (docs/adr/0121, amendment of 2026-12-22): the
    #: session can be taken up again by its id, asks its person through the
    #: orchestrator before acting, and takes a message during a turn.
    RESUME = "resume"
    PERMISSION_PROMPTS = "permission_prompts"
    MESSAGES_IN_TURN = "messages_in_turn"


class SessionReporter(enum.StrEnum):
    """Who tells the server about the session. One at a time: what the last
    opening said. A person who takes a session from the orchestrator to a
    terminal opens it again there, and its hooks report it from then on."""

    #: The host's own hooks, in a session a person started.
    HOOKS = "hooks"
    #: The orchestrator on the person's machine, which drives the session.
    ORCHESTRATOR = "orchestrator"


#: The capabilities that mean something for each reporter, so a gap shown is
#: one the person can feel. In a terminal the person answers a prompt, sends
#: a message and resumes by hand: the three of a driver do not apply. A
#: driven session is reported by the orchestrator, which knows what it runs:
#: the service's own registry and hooks do not apply.
_CAPABILITIES_OF: dict[SessionReporter, frozenset[HostCapability]] = {
    SessionReporter.HOOKS: frozenset(HostCapability)
    - {
        HostCapability.RESUME,
        HostCapability.PERMISSION_PROMPTS,
        HostCapability.MESSAGES_IN_TURN,
    },
    SessionReporter.ORCHESTRATOR: frozenset(HostCapability)
    - {HostCapability.LIVE_REGISTRY, HostCapability.LIFECYCLE_EVENTS},
}


def missing_capabilities(
    declared: Iterable[str] | None,
    *,
    reported_by: SessionReporter = SessionReporter.HOOKS,
    accepts_messages: bool = True,
) -> list[HostCapability] | None:
    """The capabilities a session lacks, in declaration order, out of those
    that apply to its reporter. None when nothing was declared (a CLI older
    than the declaration, a worker outside any session): not known is not
    the same as missing. Without a relay (``accepts_messages`` False) ``wake``
    is missing even on a service that has it."""
    if declared is None:
        return None
    supported = {HostCapability(c) for c in declared}
    if not accepts_messages:
        supported.discard(HostCapability.WAKE)
    applies = _CAPABILITIES_OF[reported_by]
    return [cap for cap in HostCapability if cap in applies and cap not in supported]


class SessionStart(enum.StrEnum):
    """Why the host started the session now, as its start hook says.

    ``startup``: a new conversation. ``resume``: the person reopened an
    earlier one. ``clear``: the person cleared the conversation and began
    another under the same terminal. ``compact``: the host compacted the
    conversation and goes on with it, often in the middle of a run."""

    STARTUP = "startup"
    RESUME = "resume"
    CLEAR = "clear"
    COMPACT = "compact"


class Attention(enum.StrEnum):
    """What the session last said about whether it needs its person.

    ``blocked``: a prompt is open in it (a permission, a question) and it
    cannot go on without an answer. ``your_turn``: it finished what it was
    asked and waits for the next instruction. ``working``: neither."""

    WORKING = "working"
    BLOCKED = "blocked"
    YOUR_TURN = "your_turn"


class BlockedOn(enum.StrEnum):
    PERMISSION = "permission"
    QUESTION = "question"


class SessionCloseReason(enum.StrEnum):
    #: The host said it ended (Claude Code's ``SessionEnd``).
    ENDED = "ended"
    #: The host on its machine no longer lists it among the live sessions:
    #: the process is gone without saying so (a killed terminal, a crash).
    GONE = "gone"
    #: Nothing was heard from it for the idle bound and no worker of it is
    #: open, and its machine ran nothing that could say it is gone.
    IDLE = "idle"


class ResetArm(enum.StrEnum):
    """The arm of the restart experiment a session was assigned to
    (docs/adr/0119 section 2). A session outside it has none."""

    #: Sessions go on as they do without the rule.
    AS_NOW = "A"
    #: The rule restarts the session at a successful boundary.
    RESTART = "B"


class AgentSession(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "agent_sessions"
    __table_args__ = (
        CheckConstraint(
            f"agent ~ '{SERVICE_KEY_PATTERN}' AND agent <> '{UNKNOWN_SERVICE}'",
            name="ck_agent_sessions_agent",
        ),
        CheckConstraint(
            f"capabilities <@ ARRAY[{', '.join(repr(c.value) for c in HostCapability)}]::varchar[]",
            name="ck_agent_sessions_capabilities",
        ),
        CheckConstraint(
            "reported_by IN ('hooks', 'orchestrator')",
            name="ck_agent_sessions_reported_by",
        ),
        CheckConstraint(
            "attention IN ('working', 'blocked', 'your_turn')",
            name="ck_agent_sessions_attention",
        ),
        CheckConstraint(
            "(attention = 'blocked') = (blocked_on IS NOT NULL)",
            name="ck_agent_sessions_blocked_on",
        ),
        CheckConstraint(
            "blocked_on IS NULL OR blocked_on IN ('permission', 'question')",
            name="ck_agent_sessions_blocked_on_value",
        ),
        CheckConstraint(
            "(closed_at IS NULL) = (closed_reason IS NULL)",
            name="ck_agent_sessions_closed_reason",
        ),
        CheckConstraint(
            "closed_reason IS NULL OR closed_reason IN ('ended', 'gone', 'idle')",
            name="ck_agent_sessions_closed_reason_value",
        ),
        CheckConstraint(
            "reset_arm IS NULL OR reset_arm IN ('A', 'B')", name="ck_agent_sessions_reset_arm"
        ),
        CheckConstraint(
            "person_idle_at IS NULL OR attention <> 'working'", name="person_idle_waits"
        ),
    )

    # Provenance and the binding, the same three columns as a worker and
    # compared the same way: only the credential that opened a session may
    # report on it or close it (``agent_sessions.belongs_to``).
    opened_by_user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    opened_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    opened_by_token_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )

    # The service that runs the session, as whoever opened it declares it:
    # its key, the name a person reads, and what it can do. NULL name or
    # capabilities: not declared, by a CLI that sends the key alone.
    agent: Mapped[str] = mapped_column(String(32), nullable=False)
    agent_name: Mapped[str | None] = mapped_column(String(MAX_SERVICE_NAME_CHARS), nullable=True)
    capabilities: Mapped[list[str] | None] = mapped_column(ARRAY(String(32)), nullable=True)
    reported_by: Mapped[str] = mapped_column(
        String(16), nullable=False, server_default=text("'hooks'")
    )
    # The host's own id for the session, the retry key per opening
    # credential: a resume, or a reply lost to a timeout, finds the same row.
    host_ref: Mapped[str] = mapped_column(String(128), nullable=False)
    project: Mapped[str | None] = mapped_column(String(128), nullable=True)
    machine: Mapped[str | None] = mapped_column(String(128), nullable=True)
    title: Mapped[str | None] = mapped_column(String(200), nullable=True)
    # The model reported by the host's hooks for this session, when available
    # (migration 0103): surfaced alongside host and missing capabilities even
    # before any worker joins the session.
    model: Mapped[str | None] = mapped_column(String(128), nullable=True)

    attention: Mapped[str] = mapped_column(String(16), nullable=False)
    attention_since: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    blocked_on: Mapped[str | None] = mapped_column(String(16), nullable=True)
    #: When the host said its person has not touched the session since the
    #: current wait began (Claude Code's ``idle_prompt``). Belongs to the
    #: wait the row shows: a change of attention clears it.
    person_idle_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: When the person last acted on the session: their prompt, a message
    #: from the page, the session marked seen (migration 0114). A wait of
    #: the person runs from here to their next act, whatever the agent does
    #: in between, and is told once. NULL: no act recorded since the
    #: opening, which stands for one.
    person_acted_at: Mapped[dt.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    #: The host said at the opening that it reports the person's prompts
    #: (``person_prompt_at``), so a prompt it sends is not evidence of the
    #: person by itself: a background task's notification reaches its prompt
    #: hook as one. False: every prompt counts as the person's.
    person_prompts_reported: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    # SHA-256 of the join key. The key itself is returned once, by the
    # opening, and never stored: a reader of this table cannot join a worker
    # to a session it was not given.
    join_key_hash: Mapped[str] = mapped_column(String(64), nullable=False)

    # Said by the host when it opens the session: a relay on its machine
    # delivers the messages a person sends to it (docs/adr/0079). The page
    # offers a composer only where this is true.
    accepts_messages: Mapped[bool] = mapped_column(
        Boolean, nullable=False, server_default=text("false")
    )

    # The arm of the restart experiment, assigned once by the server when it
    # first opens a session in a project its opener authorized, and kept by
    # every reopening (docs/adr/0119 section 2). NULL: not in the experiment.
    reset_arm: Mapped[str | None] = mapped_column(String(1), nullable=True)
    # The session a reset ended to start this one in its window. At most one
    # successor per session (a partial unique index), so a reset cannot be
    # claimed twice by two fresh sessions.
    succeeds_session_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="SET NULL"), nullable=True
    )

    opened_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), server_default=text("now()"), nullable=False
    )
    last_seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    closed_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    closed_reason: Mapped[str | None] = mapped_column(String(16), nullable=True)

    @property
    def is_open(self) -> bool:
        return self.closed_at is None
