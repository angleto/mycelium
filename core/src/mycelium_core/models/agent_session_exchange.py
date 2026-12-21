"""The last exchange of a session, and who has looked at it (docs/adr/0079,
amendment of 2026-12-08).

``agent_session_exchanges`` is a named store of personal data, and its bounds
are the point of it:

- **What**: the person's last prompt to the session and the agent's last
  answer, each with its time, and the time the turn began. Secrets the
  redaction recognises (``mycelium_core.redact``) are removed before the row
  is written, by the server whatever wrote it, and by the hook on the
  machine before it sends them.
- **How long**: one row per session, overwritten at every turn, deleted in
  the transaction that closes the session (by any of the three paths), and
  with the session or the person who opened it. Nothing older than the last
  turn is ever stored.
- **Who reads it**: every member of the workspace who sees the session, as
  they see the session itself; it is part of the sessions list.
- **What it does not protect**: an answer may quote a client's data. It
  stays in the workspace of the session, the boundary every other record
  there has, and no further.

``agent_session_seen`` is a person's mark that they have read a session's
last turn: it moves a finished session out of the group that waits for that
person, and nobody else's. Deleted with the session or the person.

``agent_session_mutes`` is a person's choice that one session tells them
nothing while it waits, and ``session_alert_prefs`` which waiting sessions of
the workspace are told to them at all (docs/adr/0104, amendment of
2026-12-13). Neither changes what the sessions page shows.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid

from sqlalchemy import CheckConstraint, DateTime, ForeignKey, SmallInteger, String, Text, text
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin

#: The longest prompt kept. A prompt is a paragraph; a pasted log is not
#: what the row needs to say what was asked.
MAX_PROMPT_CHARS = 4000

#: The longest answer kept. Measured on 2026-12-08 over 1357 final answers
#: of local sessions: median 768 characters, 99th percentile 2876, longest
#: 4182. Four times the longest; the hook keeps the head and the tail of a
#: longer one, where the status and the question are.
MAX_REPLY_CHARS = 16000

#: The longest turn key kept. Claude Code's ``prompt_id`` is a UUID, 36
#: characters; the bound leaves room for another host's identifier and
#: refuses a text passed where a key was meant.
MAX_TURN_KEY_CHARS = 64


class AgentSessionExchange(OrgScopedMixin, Base):
    __tablename__ = "agent_session_exchanges"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    #: When the last prompt reached the session: what "the last turn" is
    #: measured from, for the tasks the session touched in it.
    turn_started_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    #: The turn's identity, as the host named it with the prompt (Claude
    #: Code's ``prompt_id``, passed to both its prompt and its stop hook). An
    #: answer is stored only when it names the same turn. None for a turn
    #: begun by a message from the page (``delivered_message_id`` names it)
    #: or by a host that names no turn.
    turn_key: Mapped[str | None] = mapped_column(String(MAX_TURN_KEY_CHARS), nullable=True)
    #: For turns with no key: how many began since the last end of a turn,
    #: stopped at 2. An end without a key is taken when it is at most 1; at 2
    #: it may end any of them.
    prompts_unanswered: Mapped[int] = mapped_column(
        SmallInteger, nullable=False, default=0, server_default="0"
    )
    #: The message written on the page whose delivery began this turn, until
    #: the host reports that same text as its prompt: that report is then
    #: this turn, not a second one, and the column is cleared so a later
    #: prompt with the same text is a turn of its own (migration 0085).
    delivered_message_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey(
            "agent_session_messages.id",
            ondelete="SET NULL",
            name="fk_agent_session_exchanges_delivered_message",
        ),
        nullable=True,
    )
    prompt: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply: Mapped[str | None] = mapped_column(Text, nullable=True)
    reply_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)


class AgentSessionSeen(OrgScopedMixin, Base):
    __tablename__ = "agent_session_seen"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    seen_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)


class SessionAlertLevel(enum.StrEnum):
    """Which waiting sessions are told to their person: every one, only
    those that cannot go on without them, or none."""

    ALL = "all"
    BLOCKED = "blocked"
    NONE = "none"


class SessionAlertPref(Base):
    """A person's choice, per workspace, of which waiting sessions are told
    to them. No row is :attr:`SessionAlertLevel.ALL`."""

    __tablename__ = "session_alert_prefs"
    __table_args__ = (CheckConstraint("level IN ('all', 'blocked', 'none')", name="level"),)

    org_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("organizations.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    updated_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=text("now()")
    )


class AgentSessionMute(OrgScopedMixin, Base):
    """A person silenced one session: nothing about it is told to them until
    they lift it or the session closes."""

    __tablename__ = "agent_session_mutes"

    session_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_sessions.id", ondelete="CASCADE"),
        primary_key=True,
    )
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), primary_key=True
    )
    muted_at: Mapped[dt.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
