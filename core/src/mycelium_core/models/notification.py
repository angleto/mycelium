"""Notifications, per-user channel prefs, task recurrence (FR-12).

Recurrence instances are independent task rows (no shared state); in
v1 recurrence and dependencies are mutually exclusive (enforced in the
service). Notifications are idempotent per (org, dedupe_key)."""

from __future__ import annotations

import datetime
import enum
import uuid

from sqlalchemy import (
    Boolean,
    DateTime,
    ForeignKey,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    UniqueConstraint,
)
from sqlalchemy import Enum as SAEnum
from sqlalchemy.dialects.postgresql import JSONB
from sqlalchemy.dialects.postgresql import UUID as PG_UUID
from sqlalchemy.orm import Mapped, mapped_column

from mycelium_core.models.base import (
    Base,
    OrgScopedMixin,
    TimestampMixin,
    UUIDPKMixin,
    VersionMixin,
)


class NotificationChannelKind(enum.StrEnum):
    telegram = "telegram"
    email = "email"
    # Browser Web Push (RFC 8030/8291). Unlike email/telegram the per-user
    # NotificationPref carries no single ``target``: a user has many device
    # subscriptions (``push_subscriptions``), so the pref is just the on/off
    # switch and dispatch fans out to every subscription.
    webpush = "webpush"


class NotificationStatus(enum.StrEnum):
    pending = "pending"
    sent = "sent"
    failed = "failed"


class RecurrenceFreq(enum.StrEnum):
    daily = "daily"
    weekly = "weekly"
    monthly = "monthly"
    yearly = "yearly"


#: The column's length; ``notifications.enqueue`` cuts a longer title to it.
TITLE_MAX_CHARS = 300


class Notification(UUIDPKMixin, OrgScopedMixin, TimestampMixin, VersionMixin, Base):
    __tablename__ = "notifications"
    __table_args__ = (UniqueConstraint("org_id", "dedupe_key", name="uq_notifications_org_id"),)

    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    channel: Mapped[NotificationChannelKind] = mapped_column(
        SAEnum(
            NotificationChannelKind,
            name="notification_channel",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
    )
    kind: Mapped[str] = mapped_column(String(40), nullable=False)
    # The task this notification is ABOUT, when it is task-scoped (migration
    # 0048). Lets ``dispatch_pending`` re-validate eligibility at SEND time:
    # a reminder enqueued ahead of time (held by ``fire_at``) must NOT fire
    # once its task has become terminal / archived / soft-deleted -- the
    # ``scan_reminders`` filter only excludes those at ENQUEUE time, leaving
    # an already-queued reminder to fire late. Encoding the id only inside
    # ``dedupe_key`` (a string) was never queryable -- the same anti-pattern
    # migration 0018 fixed for ``fire_at``. NULL = not gated at dispatch
    # (non-reminder notifications: coordination offers/handoffs fire
    # immediately by design and are never suppressed here). ON DELETE
    # CASCADE: a hard-deleted task drops its notifications.
    task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=True,
        index=True,
    )
    # The task the notification's text quotes (a coordination offer, claim,
    # decline or handoff), for the erasure of a note (docs/adr/0106): a task
    # written from an erased note becomes a tombstone, and the notifications
    # quoting it go. Dispatch never reads it; ``task_id`` is what it gates on.
    subject_task_id: Mapped[uuid.UUID | None] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=True,
    )
    title: Mapped[str] = mapped_column(String(TITLE_MAX_CHARS), nullable=False)
    body: Mapped[str] = mapped_column(Text, nullable=False)
    dedupe_key: Mapped[str | None] = mapped_column(String(200), nullable=True)
    status: Mapped[NotificationStatus] = mapped_column(
        SAEnum(
            NotificationStatus,
            name="notification_status",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
        server_default="pending",
    )
    # The moment this notification becomes eligible to send (migration
    # 0018). ``scan_reminders`` enqueues a reminder as soon as its firing
    # moment enters the look-ahead window, but ``dispatch_pending`` must
    # HOLD it until ``fire_at`` actually arrives -- before 0018 the value
    # lived only inside ``dedupe_key`` and was never queryable, so every
    # pending reminder was sent in the next tick (up to ~2 days early).
    # NULL = send immediately (non-reminder notifications, e.g. handoff
    # offers): the dispatch gate is ``fire_at IS NULL OR fire_at <= now``.
    fire_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True, index=True
    )
    # Dispatch attempt count (migration 0018). A transient send failure
    # marks the row ``failed``; a later scan revives it to ``pending`` for
    # retry, but only while ``attempts`` is under the cap, so a
    # permanently-broken target is not retried every tick forever.
    attempts: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    sent_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )
    last_error: Mapped[str | None] = mapped_column(Text, nullable=True)
    # When a dispatcher claimed this pending row to send it outside any
    # transaction (migration 0096). Claimed less than the lease ago: the
    # row is in flight and every other dispatcher skips it. NULL once the
    # outcome is recorded.
    claimed_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class NotificationPref(TimestampMixin, VersionMixin, Base):
    __tablename__ = "notification_prefs"
    __table_args__ = (
        PrimaryKeyConstraint("org_id", "user_id", "channel", name="pk_notification_prefs"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    user_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("users.id", ondelete="CASCADE"),
        nullable=False,
    )
    channel: Mapped[NotificationChannelKind] = mapped_column(
        SAEnum(
            NotificationChannelKind,
            name="notification_channel",
            native_enum=True,
            create_type=False,
        ),
        nullable=False,
    )
    enabled: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    # No destination column: where a channel reaches the person is read at
    # send time from an identity the person proved (the account address, the
    # linked Telegram chat, the person's device subscriptions), see
    # ``services.notifications.proved_destination``. A stored copy went stale
    # on an unlink or a relink and kept sending to a chat that was no longer
    # the person's (migration 0115).


class TaskRecurrence(TimestampMixin, VersionMixin, Base):
    __tablename__ = "task_recurrences"

    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        primary_key=True,
    )
    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False)
    freq: Mapped[RecurrenceFreq] = mapped_column(
        SAEnum(RecurrenceFreq, name="recurrence_freq", native_enum=True, create_type=False),
        nullable=False,
    )
    interval: Mapped[int] = mapped_column(Integer, nullable=False, server_default="1")
    next_run: Mapped[datetime.datetime] = mapped_column(DateTime(timezone=True), nullable=False)
    until: Mapped[datetime.datetime | None] = mapped_column(DateTime(timezone=True), nullable=True)
    active: Mapped[bool] = mapped_column(Boolean, nullable=False, server_default="true")
    last_spawned_at: Mapped[datetime.datetime | None] = mapped_column(
        DateTime(timezone=True), nullable=True
    )


class TaskReminder(UUIDPKMixin, TimestampMixin, Base):
    """A reminder N minutes before a task's due_date (0 = at due).
    Multiple per task (Google-Calendar style). The scanner enqueues
    one notification per reminder to the task's assignees."""

    __tablename__ = "task_reminders"
    __table_args__ = (
        UniqueConstraint("task_id", "offset_minutes", name="uq_task_reminders_task_offset"),
    )

    org_id: Mapped[uuid.UUID] = mapped_column(PG_UUID(as_uuid=True), nullable=False, index=True)
    task_id: Mapped[uuid.UUID] = mapped_column(
        PG_UUID(as_uuid=True),
        ForeignKey("tasks.id", ondelete="CASCADE"),
        nullable=False,
        index=True,
    )
    offset_minutes: Mapped[int] = mapped_column(Integer, nullable=False, server_default="0")
    # Channels this reminder fires on (a subset of NotificationChannelKind
    # values, e.g. ["email", "telegram"]). NULL = use the recipient's default
    # -- every channel they have enabled; a set list restricts THIS reminder
    # to those channels (still intersected with what each recipient has
    # usable). Lets one reminder go to mail+telegram and another to webpush.
    channels: Mapped[list[str] | None] = mapped_column(JSONB, nullable=True)
