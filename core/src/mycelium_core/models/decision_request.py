"""A question to a person, answered once (migration 0097, task 564847f4,
docs/adr/0122).

Every thing a person decides is one of these rows: a question an agent asks
in a session, the question an escalation puts to the task's owner, and an
act an agent proposes for the person to run. It holds what the person needs
to decide (context, question, options each with its consequence, the
recommended option and why) and the digest of that text as shown, so an
answer names the text it answers. The database admits one answer, given by
the person the request asks, in a session that is a person's; what that
does not cover is written in migration 0097.
"""

from __future__ import annotations

import datetime as dt
import enum
import uuid
from typing import Any

from sqlalchemy import Boolean, DateTime, ForeignKey, String, Text
from sqlalchemy import text as sql_text
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import Base, OrgScopedMixin, UUIDPKMixin


class DecisionSubject(enum.StrEnum):
    """What the request is about. ``escalation``: a task waiting for its
    owner (docs/adr/0104). ``session``: a question an agent asks from its
    session. ``act``: an act reserved to a person, proposed by an agent
    (docs/adr/0066)."""

    escalation = "escalation"
    session = "session"
    act = "act"


class DecisionState(enum.StrEnum):
    open = "open"
    answered = "answered"
    withdrawn = "withdrawn"


class OptionKind(enum.StrEnum):
    """``answer``: recorded, and carried on by the agents. ``act``: an
    operation reserved to a person that the server runs, as the person's,
    when the person picks it."""

    answer = "answer"
    act = "act"


class AnsweredVia(enum.StrEnum):
    """How the person answered: one of the options, words of their own
    (where the request admits them), or a move of the task into a state
    that closes the work, which answers every question open on it."""

    option = "option"
    other = "other"
    move = "move"


class AnswerChannel(enum.StrEnum):
    """The kind of credential the answer came with. Only a person's own
    session for now; the model-free Telegram callback adds its own (task
    fd36c6d5)."""

    person_session = "person_session"


class DecisionRequest(UUIDPKMixin, OrgScopedMixin, Base):
    __tablename__ = "decision_requests"

    #: Who decides.
    person_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("users.id", ondelete="CASCADE"), nullable=False
    )
    subject: Mapped[str] = mapped_column(String(16), nullable=False)
    escalation_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("task_escalations.id", ondelete="CASCADE"), nullable=True
    )
    session_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("agent_sessions.id", ondelete="CASCADE"), nullable=True
    )
    context: Mapped[str] = mapped_column(Text, nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    #: Each ``{key, kind, label, consequence}``; an act adds ``operation``,
    #: ``params``, ``params_digest``, ``editable`` and ``targets``.
    options: Mapped[list[dict[str, Any]]] = mapped_column(JSONB, nullable=False)
    recommended_key: Mapped[str] = mapped_column(String(16), nullable=False)
    #: Why the recommended option.
    recommendation: Mapped[str] = mapped_column(Text, nullable=False)
    admits_other: Mapped[bool] = mapped_column(Boolean, nullable=False)
    #: sha256 of the text as shown (``decision_requests.digest_of``).
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    answer_key: Mapped[str | None] = mapped_column(String(16), nullable=True)
    answer_text: Mapped[str | None] = mapped_column(Text, nullable=True)
    #: The arguments the person gave an act's editable fields.
    answer_params: Mapped[dict[str, Any] | None] = mapped_column(JSONB, nullable=True)
    answered_via: Mapped[str | None] = mapped_column(String(16), nullable=True)
    channel: Mapped[str | None] = mapped_column(String(32), nullable=True)
    answered_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    answered_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: What the act answered, when the answer ran one.
    result: Mapped[Any] = mapped_column(JSONB, nullable=True)
    withdrawn_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Who asked, stamped by the database from the inserting session.
    created_by_kind: Mapped[str] = mapped_column(String(32), nullable=False)
    created_by_subject: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), nullable=True
    )
    created_by_identity_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True), ForeignKey("identities.id", ondelete="SET NULL"), nullable=True
    )
    #: The working session that asked, stamped by the database from
    #: ``app.current_worker`` (migration 0110): what tells apart two sessions
    #: sharing one agent token. None for a request no worker wrote.
    worker_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("agent_workers.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[dt.datetime] = mapped_column(
        DateTime(timezone=True), nullable=False, server_default=sql_text("now()")
    )
    revised_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    #: Set by the database for a request about an act; none for a question.
    expires_at: Mapped[dt.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
