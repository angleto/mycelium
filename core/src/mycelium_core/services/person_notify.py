"""Telling a person that something waits for them (task 1aa26d26).

One place sends every message of this family: a confirmation proposed over
MCP, an escalation opened on a task, a session that waits for its person, a
decision at risk or overdue. Each goes to every channel that reaches the
person in the workspace (docs/adr/0082: only destinations they proved), at
most ``NOTIFY_PER_HOUR`` of one kind per person and channel in any hour, and
once per ``dedupe_key`` and channel however often the caller asks. The cap
and the dedupe were written for confirmations first
(``decision_requests.propose_act``); every kind now shares them rather than copying
them.

The message is text the person reads in a notification, built here in their
language (``users.language``, en or it) from the message catalogue.
"""

from __future__ import annotations

import uuid

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.i18n import DEFAULT_LOCALE

#: At most this many messages of one kind reach one person on one channel in
#: any hour. The ten-a-minute flood it guards against is an agent proposing
#: or escalating in a loop; a person with real decisions waiting has far
#: fewer than ten an hour.
NOTIFY_PER_HOUR = 10


def task_url(task_id: uuid.UUID, org_id: uuid.UUID) -> str:
    """The task's page, in its workspace."""
    base = get_settings().frontend_base_url.rstrip("/")
    return f"{base}/tasks/{task_id}?workspace={org_id}"


def sessions_url(org_id: uuid.UUID, session_id: uuid.UUID | None = None) -> str:
    """The sessions page, in the workspace; with ``session_id``, opened on
    that session's row, which the page selects and marks seen."""
    base = get_settings().frontend_base_url.rstrip("/")
    url = f"{base}/sessions?workspace={org_id}"
    return url if session_id is None else f"{url}&session={session_id}"


async def language_of(session: AsyncSession, user_id: uuid.UUID) -> str:
    """The language the person reads Mycelium in, ``en`` when unset."""
    from mycelium_core.models.user import User

    lang = (
        await session.execute(select(User.language).where(User.id == user_id))
    ).scalar_one_or_none()
    return lang or DEFAULT_LOCALE


async def tell(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    person_id: uuid.UUID,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str,
    task_id: uuid.UUID | None = None,
    capped_within: str | None = None,
) -> int:
    """Queue ``title`` and ``body`` for ``person_id`` on each channel that
    reaches them; return how many channels were queued now.

    ``task_id`` links the message to a task, so the dispatcher drops it if
    the task is closed, archived or deleted before it is sent: a decision
    nobody needs any more is not announced.

    ``capped_within`` counts against the cap only the messages of the kind
    whose ``dedupe_key`` starts with it: for a kind where the loop to stop is
    on one subject, and many subjects may each have one thing to say."""
    from mycelium_core.models.notification import Notification, NotificationChannelKind
    from mycelium_core.services import notifications as notify_svc

    async def _enqueue(channel: NotificationChannelKind, key: str) -> None:
        await notify_svc.enqueue(
            session,
            org_id=org_id,
            actor_id=person_id,
            user_id=person_id,
            channel=channel,
            kind=kind,
            title=title,
            body=body,
            dedupe_key=key,
            task_id=task_id,
        )

    scope = capped_within or ""
    channels = await notify_svc.reachable_channels(session, org_id=org_id, user_id=person_id)
    queued = 0
    # One order for every caller, so two that lock the same channels never
    # wait on each other crosswise.
    for channel in sorted(channels, key=lambda c: c.value):
        key = f"{dedupe_key}:{channel.value}"
        # Count and send under one lock per (workspace, person, channel,
        # kind), held to the end of the transaction that writes the
        # notification: without it, callers running together each counted
        # the committed rows only, and 20 proposals at once sent 16 emails
        # against a cap of 10. The next caller waits for this one to commit
        # and counts its row.
        await session.execute(
            text("SELECT pg_advisory_xact_lock(hashtextextended(:k, 0))"),
            {"k": f"person_notify:{org_id}:{person_id}:{channel.value}:{kind}:{scope}"},
        )
        already = (
            await session.execute(
                select(Notification.id).where(
                    Notification.org_id == org_id, Notification.dedupe_key == key
                )
            )
        ).first()
        if already is not None:
            # Asked again for a message already queued: enqueue returns the
            # row, and revives it if a send failed, without counting it
            # against the cap a second time.
            await _enqueue(channel, key)
            continue
        since = (await session.execute(text("SELECT now() - interval '1 hour'"))).scalar_one()
        sent = (
            await session.execute(
                select(func.count())
                .select_from(Notification)
                .where(
                    Notification.org_id == org_id,
                    Notification.user_id == person_id,
                    Notification.kind == kind,
                    Notification.channel == channel,
                    Notification.created_at >= since,
                    *(
                        [Notification.dedupe_key.startswith(capped_within, autoescape=True)]
                        if capped_within
                        else []
                    ),
                )
            )
        ).scalar_one()
        if sent >= NOTIFY_PER_HOUR:
            continue
        await _enqueue(channel, key)
        queued += 1
    return queued
