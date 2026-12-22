"""Notifications, per-user channel prefs, recurring tasks, reminders
(FR-12).

Notifications are idempotent per (org, dedupe_key); dispatch is
fault-isolated (one failure never aborts the batch). Recurring task
instances are independent task rows (no shared state); recurrence and
dependencies are mutually exclusive in v1. Reminder scans are
idempotent via a stable dedupe key.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import json
import logging
import uuid
from collections.abc import Sequence
from dataclasses import dataclass, field

from sqlalchemy import delete, func, or_, select, text
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import tenant_checkpoint
from mycelium_core.errors import DomainError, QuotaExceededError, UnprocessableError
from mycelium_core.i18n import DEFAULT_LOCALE, MessageCode, render
from mycelium_core.models.dependency import TaskDependency
from mycelium_core.models.identity import Identity, IdentityKind
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.notification import (
    TITLE_MAX_CHARS,
    Notification,
    NotificationChannelKind,
    NotificationPref,
    NotificationStatus,
    RecurrenceFreq,
    TaskRecurrence,
    TaskReminder,
)
from mycelium_core.models.push_subscription import PushSubscription
from mycelium_core.models.task import Task
from mycelium_core.models.task_collaborator import TaskCollaborator
from mycelium_core.models.user import User
from mycelium_core.models.workflow import WorkflowState
from mycelium_core.notification_channel import ChannelUnavailable, NotificationSender, get_sender
from mycelium_core.push_endpoints import endpoint_refusal
from mycelium_core.services import audit, economics
from mycelium_core.services import recurrence as recurrence_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.notifications_webpush import WebPushGone, WebPushRefused
from mycelium_core.services.rbac import require_role
from mycelium_core.timewindow import DEFAULT_DAY_START_MINUTE, day_start_anchor, resolve_tz

logger = logging.getLogger(__name__)


@dataclass(frozen=True)
class DispatchResult:
    sent: int
    failed: int
    # Pending notifications dropped at send time because their task is no
    # longer eligible (terminal / archived / soft-deleted). Neither sent
    # nor failed: the row is deleted rather than fired late.
    suppressed: int = 0


async def proved_destination(
    session: AsyncSession, *, user_id: uuid.UUID, channel: NotificationChannelKind
) -> str | None:
    """Where ``channel`` reaches ``user_id`` NOW, read from an identity that
    person proved, or ``None`` when the channel has no such identity.

    The destination is never taken from a request, and never from a copy: it
    is read here at the moment of sending, so it is whatever the person has
    proved at that moment. It used to be taken from the request, and then a
    member could point a colleague's reminders at their own address (found
    2026-11-27, pinned in api/tests/test_notification_pref_ownership.py). It
    then became a copy stored on the preference at the time it was written,
    and the copy outlived the link it was taken from: after an unlink, or a
    relink to another chat, or the chat moving to another person, the
    notifications kept going to the old chat in every workspace whose
    preference nobody rewrote (task fcdd05c4). Each channel has exactly one
    source:

    - email: the account address, proved at signup and never changed by any
      route;
    - telegram: the chat bound by the link flow, which proves control of the
      chat by redeeming a one-time code from inside it. Read through
      ``telegram_chat_of_member`` (migration 0115), which answers only for a
      member of the session's workspace: the link is the person's and its
      row is visible only to its person, while the sender is the worker;
    - webpush: ``""``, the targets are the person's device subscriptions,
      which only the person registers (``services.push_subscriptions``).

    What this does not cover: an account whose mailbox is compromised, and a
    linked chat later handed to someone else. Both are the identity provider's
    failure, not one this layer can see."""
    if channel is NotificationChannelKind.email:
        email = (
            await session.execute(select(User.email).where(User.id == user_id))
        ).scalar_one_or_none()
        return email or None
    if channel is NotificationChannelKind.telegram:
        chat_id = (
            await session.execute(text("SELECT telegram_chat_of_member(:u)"), {"u": user_id})
        ).scalar_one_or_none()
        return None if chat_id is None else str(chat_id)
    return ""


async def set_pref(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    channel: NotificationChannelKind,
    enabled: bool,
) -> NotificationPref:
    """Turn one of the ACTOR's own channels on or off in this workspace.

    There is no way to name another person: a preference decides whether that
    person is reached, so it is theirs to set and nobody else's, whatever their
    role. There is no destination either, see ``proved_destination``. Enabling
    a channel that has no proved destination is refused rather than stored
    enabled, which dispatch would then fail on every send."""
    await require_role(session, org_id, actor_id, Role.member)
    if enabled and await proved_destination(session, user_id=actor_id, channel=channel) is None:
        raise UnprocessableError(MessageCode.NOTIFICATION_CHANNEL_NOT_LINKED, channel=channel.value)
    pref = (
        await session.execute(
            select(NotificationPref).where(
                NotificationPref.org_id == org_id,
                NotificationPref.user_id == actor_id,
                NotificationPref.channel == channel,
            )
        )
    ).scalar_one_or_none()
    if pref is None:
        pref = NotificationPref(
            org_id=org_id,
            user_id=actor_id,
            channel=channel,
            enabled=enabled,
        )
        session.add(pref)
    else:
        pref.enabled = enabled
        pref.version += 1
    await session.flush()
    return pref


async def list_prefs(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> list[NotificationPref]:
    return list(
        (
            await session.execute(
                select(NotificationPref).where(
                    NotificationPref.org_id == org_id,
                    NotificationPref.user_id == user_id,
                )
            )
        )
        .scalars()
        .all()
    )


async def reachable_channels(
    session: AsyncSession, *, org_id: uuid.UUID, user_id: uuid.UUID
) -> list[NotificationChannelKind]:
    """The channels on which a notification to ``user_id`` in this workspace
    would arrive now: enabled, and with a destination the person has proved
    (for web push, at least one device of theirs subscribed here)."""
    out: list[NotificationChannelKind] = []
    for p in await list_prefs(session, org_id=org_id, user_id=user_id):
        if not p.enabled:
            continue
        if p.channel is NotificationChannelKind.webpush:
            has_push = (
                await session.execute(
                    select(PushSubscription.id)
                    .where(
                        PushSubscription.org_id == org_id,
                        PushSubscription.user_id == user_id,
                    )
                    .limit(1)
                )
            ).first() is not None
            if has_push:
                out.append(p.channel)
        elif await proved_destination(session, user_id=user_id, channel=p.channel):
            out.append(p.channel)
    return out


#: A person's own notifications (``notify_self``) per channel per rolling
#: hour. The resource protected is the person's attention and the provider's
#: per-chat rate, and every message costs the same there, so a count is the
#: honest unit. 30 is far above the use it exists for (a laptop reporting
#: its charger, an agent saying it is blocked) and far below what makes a
#: phone unusable; a script stuck in a loop is refused after it.
SELF_NOTIFY_PER_HOUR = 30
SELF_NOTIFY_KIND = "self"


@dataclass(frozen=True, slots=True)
class SelfNotifyResult:
    queued: list[NotificationChannelKind]
    already_queued: list[NotificationChannelKind]


async def notify_self(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    title: str,
    body: str,
    key: str | None = None,
) -> SelfNotifyResult:
    """Queue a message to the CALLER, on every channel of theirs that can be
    reached in this workspace. The worker sends it with the next dispatch.

    There is no recipient and no destination to pass: both are the caller's,
    and a channel's destination is one they proved (ADR-0082). That is what
    makes this safe to offer an agent token: whatever it writes, it can only
    reach the person it acts for.

    ``key`` makes a repeat a no-op on each channel the message is already
    queued or sent on: a charger that flaps, or a retried script, sends once
    per key. Without it every call is a new message.

    Refused when no channel can reach the caller (so the caller learns
    nothing would arrive) and past ``SELF_NOTIFY_PER_HOUR`` on any channel."""
    await require_role(session, org_id, actor_id, Role.member)
    channels = await reachable_channels(session, org_id=org_id, user_id=actor_id)
    if not channels:
        raise UnprocessableError(MessageCode.NOTIFICATION_NO_REACHABLE_CHANNEL)
    since = dt.datetime.now(tz=dt.UTC) - dt.timedelta(hours=1)
    busiest = (
        await session.execute(
            select(func.count())
            .select_from(Notification)
            .where(
                Notification.org_id == org_id,
                Notification.user_id == actor_id,
                Notification.kind == SELF_NOTIFY_KIND,
                Notification.created_at >= since,
            )
            .group_by(Notification.channel)
            .order_by(func.count().desc())
            .limit(1)
        )
    ).scalar_one_or_none() or 0
    queued: list[NotificationChannelKind] = []
    already: list[NotificationChannelKind] = []
    for channel in channels:
        dedupe = None if key is None else f"self:{actor_id}:{channel.value}:{key}"
        if dedupe is not None:
            exists = (
                await session.execute(
                    select(Notification.id).where(
                        Notification.org_id == org_id, Notification.dedupe_key == dedupe
                    )
                )
            ).first()
            if exists is not None:
                already.append(channel)
                continue
        if busiest >= SELF_NOTIFY_PER_HOUR:
            raise QuotaExceededError(
                MessageCode.NOTIFICATION_SELF_QUOTA, limit=SELF_NOTIFY_PER_HOUR
            )
        await enqueue(
            session,
            org_id=org_id,
            actor_id=actor_id,
            user_id=actor_id,
            channel=channel,
            kind=SELF_NOTIFY_KIND,
            title=title,
            body=body,
            dedupe_key=dedupe,
        )
        queued.append(channel)
    return SelfNotifyResult(queued=queued, already_queued=already)


# Max dispatch attempts before a ``failed`` notification stops being
# revived for retry by a later scan. Bounds the retry of a permanently
# broken target (a bad telegram chat_id, a bouncing address) so it is
# not re-attempted on every tick forever.
MAX_NOTIFICATION_ATTEMPTS = 5


async def enqueue(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    user_id: uuid.UUID,
    channel: NotificationChannelKind,
    kind: str,
    title: str,
    body: str,
    dedupe_key: str | None = None,
    fire_at: dt.datetime | None = None,
    task_id: uuid.UUID | None = None,
    subject_task_id: uuid.UUID | None = None,
) -> Notification:
    """Idempotent by (org, dedupe_key).

    ``subject_task_id`` names the task the text quotes, for the erasure
    (docs/adr/0106); unlike ``task_id`` it does not gate dispatch.

    ``fire_at`` is the moment the notification becomes eligible to send
    (``None`` = immediately, for non-reminder notifications). It is
    persisted so ``dispatch_pending`` can HOLD the row until then instead
    of sending it the instant it is enqueued.

    A title longer than the column is cut here, for every caller. A title
    puts names and other titles together, each within its own bound, so no
    caller can promise the sum: a signed report whose names were as long as
    the wire admits was answered 500 at every retry (task 856a8766).

    Dedupe is status-aware: a repeated enqueue with the same key returns
    the existing row, EXCEPT that a ``failed`` row still under the attempt
    cap is revived to ``pending`` so a transient send failure is retried
    on the next dispatch. A ``sent`` row is terminal and never re-sent.
    The lookup is org-scoped to match the ``(org_id, dedupe_key)`` unique
    constraint (defence-in-depth on top of RLS)."""
    if len(title) > TITLE_MAX_CHARS:
        title = title[: TITLE_MAX_CHARS - 1] + "…"
    if dedupe_key is not None:
        existing = (
            await session.execute(
                select(Notification).where(
                    Notification.org_id == org_id,
                    Notification.dedupe_key == dedupe_key,
                )
            )
        ).scalar_one_or_none()
        if existing is not None:
            # Keep the firing moment current (also backfills NULL on rows
            # enqueued before migration 0018 added the column).
            existing.fire_at = fire_at
            # Keep the task linkage current too (backfills NULL on rows
            # enqueued before migration 0048 added the column) so the
            # dispatch-time eligibility gate sees it.
            existing.task_id = task_id
            existing.subject_task_id = subject_task_id
            # Refresh the content of a not-yet-sent row so a re-scan picks up
            # an improved title/body (e.g. the added task deep-link, dropped
            # redundant text) in place, instead of leaving a stale message
            # queued. A ``sent`` row is terminal and never rewritten.
            if existing.status is not NotificationStatus.sent:
                existing.title = title
                existing.body = body
            if (
                existing.status is NotificationStatus.failed
                and existing.attempts < MAX_NOTIFICATION_ATTEMPTS
            ):
                existing.status = NotificationStatus.pending
                existing.last_error = None
                existing.version += 1
            # Flush so the revived ``pending`` status is visible to a
            # dispatch query later in the same unit of work (the session
            # does not autoflush before reads).
            await session.flush()
            return existing
    n = Notification(
        org_id=org_id,
        user_id=user_id,
        channel=channel,
        kind=kind,
        title=title,
        body=body,
        dedupe_key=dedupe_key,
        fire_at=fire_at,
        task_id=task_id,
        subject_task_id=subject_task_id,
        status=NotificationStatus.pending,
    )
    try:
        async with session.begin_nested():
            session.add(n)
            await session.flush()
    except IntegrityError:
        return (
            await session.execute(
                select(Notification).where(
                    Notification.org_id == org_id,
                    Notification.dedupe_key == dedupe_key,
                )
            )
        ).scalar_one()
    return n


async def live_members(session: AsyncSession, *, org_id: uuid.UUID) -> set[uuid.UUID]:
    """The members of the workspace who can still act on what they are told:
    an active account with a membership here. A deactivated user cannot log
    in, and an ex-member has no access to the workspace a notification is
    about. Scoped through ``memberships`` and not through a bare
    ``users.is_active`` scan on purpose: ``users`` carries no RLS policy, so
    the unscoped form is a platform-wide read."""
    return set(
        (
            await session.execute(
                select(Membership.user_id)
                .join(User, User.id == Membership.user_id)
                .where(Membership.org_id == org_id, User.is_active.is_(True))
            )
        )
        .scalars()
        .all()
    )


#: The longest one send may take before the dispatcher records it failed. A
#: send waits on another process (an SMTP relay, the Bot API, a push
#: service). Measured on 15 December 2026 from the production worker: a TCP
#: connect to a reachable relay took under 0.1 s, and one to a relay whose
#: port is dropped on egress took 136 s, the kernel's SYN timeout. 30 s
#: leaves a slow live relay room and caps a dead one. A send that runs in a
#: thread outlives the cancellation of its awaiter, so the transports carry
#: socket timeouts of their own (``SmtpMailer``, ``WebPushNotificationSender``,
#: the Telegram client); this deadline bounds what the dispatcher waits.
SEND_DEADLINE = dt.timedelta(seconds=30)

#: How long one dispatch pass may spend sending. Stated in time because the
#: cost of a row is not uniform: email and Telegram are one send, Web Push is
#: one per device. Each send gets the smaller of ``SEND_DEADLINE`` and what
#: is left of the budget; a claimed row the budget did not reach is released
#: unsent and goes to the next pass.
DISPATCH_BUDGET = dt.timedelta(minutes=5)

#: How long a claim reserves a row. Longer than a whole pass, budget plus
#: the transaction that records it, so a live dispatcher never loses a row it
#: is sending. A claim older than this belongs to a dispatcher that died
#: between the claim and the record, and the row is due again.
CLAIM_LEASE = DISPATCH_BUDGET + dt.timedelta(minutes=1)

#: Rows one pass claims. The budget, not this, bounds the time; this bounds
#: the rows held claimed, and what a pass does not reach it releases.
CLAIM_LIMIT = 100


@dataclass(frozen=True, slots=True)
class _Target:
    value: str
    # The device a Web Push target belongs to, pruned when the push service
    # reports it gone. None on every other channel.
    subscription_id: uuid.UUID | None = None


@dataclass(frozen=True, slots=True)
class _Claimed:
    id: uuid.UUID
    user_id: uuid.UUID
    channel: NotificationChannelKind
    title: str
    body: str
    targets: tuple[_Target, ...]


@dataclass(slots=True)
class _Outcome:
    delivered: int = 0
    error: str = ""
    gone: list[uuid.UUID] = field(default_factory=list)
    # The budget ran out before this row's first send: nothing was tried.
    released: bool = False
    # Why the channel as a whole could not carry it (``ChannelUnavailable``);
    # empty when the failure, if any, was this row's own.
    unavailable: str = ""


def _fail(n: Notification, error: str) -> None:
    n.status = NotificationStatus.failed
    n.last_error = error
    n.attempts += 1
    n.claimed_at = None


async def _targets(
    session: AsyncSession, n: Notification, *, org_id: uuid.UUID
) -> tuple[_Target, ...] | str:
    """Where ``n`` goes, or why it goes nowhere. Web Push fans out to every
    device of the person (its pref is only the switch), and a device whose
    endpoint names no push service is pruned here, before any sender sees it:
    a row written before registration checked it, or by a host since removed
    from the list. The other channels go to what the person has proved now,
    never to a copy taken when the pref was written
    (:func:`proved_destination`)."""
    pref = (
        await session.execute(
            select(NotificationPref).where(
                NotificationPref.org_id == org_id,
                NotificationPref.user_id == n.user_id,
                NotificationPref.channel == n.channel,
            )
        )
    ).scalar_one_or_none()
    if pref is None or not pref.enabled:
        return "no enabled channel pref"
    if n.channel is not NotificationChannelKind.webpush:
        proved = await proved_destination(session, user_id=n.user_id, channel=n.channel)
        return (_Target(proved),) if proved else "channel not linked"
    subs = (
        (
            await session.execute(
                select(PushSubscription).where(
                    PushSubscription.org_id == org_id,
                    PushSubscription.user_id == n.user_id,
                )
            )
        )
        .scalars()
        .all()
    )
    if not subs:
        return "no webpush subscriptions"
    hosts = get_settings().webpush_push_service_hosts
    targets: list[_Target] = []
    for sub in subs:
        refusal = endpoint_refusal(sub.endpoint, hosts)
        if refusal is not None:
            logger.warning("web push subscription %s pruned: %s", sub.id, refusal)
            await session.delete(sub)
            continue
        targets.append(
            _Target(
                json.dumps(
                    {"endpoint": sub.endpoint, "keys": {"p256dh": sub.p256dh, "auth": sub.auth}}
                ),
                subscription_id=sub.id,
            )
        )
    await session.flush()
    return tuple(targets) or "no live webpush subscriptions"


async def _claim(
    session: AsyncSession, *, org_id: uuid.UUID, now: dt.datetime
) -> tuple[list[_Claimed], int, int]:
    """Claim the due rows no live dispatcher holds; return them with where
    each goes, and how many were refused (no destination, recorded failed
    here) and suppressed (task no longer eligible, or recipient no longer a
    member, deleted here)."""
    rows = list(
        (
            await session.execute(
                select(Notification)
                .where(
                    Notification.org_id == org_id,
                    Notification.status == NotificationStatus.pending,
                    or_(Notification.fire_at.is_(None), Notification.fire_at <= now),
                    or_(
                        Notification.claimed_at.is_(None),
                        Notification.claimed_at < now - CLAIM_LEASE,
                    ),
                )
                .order_by(Notification.created_at, Notification.id)
                .limit(CLAIM_LIMIT)
                .with_for_update(skip_locked=True)
            )
        )
        .scalars()
        .all()
    )
    # Re-validate task eligibility at SEND time. ``scan_reminders`` excludes
    # terminal / archived / soft-deleted tasks only at ENQUEUE time; a
    # reminder enqueued earlier and HELD until its ``fire_at`` would
    # otherwise fire even though its task has since closed. This is the
    # single chokepoint that also catches paths a per-transition hook would
    # miss: archiving, soft-deleting, or retroactively flipping a state's
    # ``is_terminal`` flag (which never calls ``set_state``). Notifications
    # with no ``task_id`` (coordination offers/handoffs) are never gated.
    gated_task_ids = {n.task_id for n in rows if n.task_id is not None}
    ineligible_task_ids: set[uuid.UUID] = set()
    if gated_task_ids:
        ineligible_task_ids = set(
            (
                await session.execute(
                    select(Task.id)
                    .join(WorkflowState, WorkflowState.id == Task.state_id)
                    .where(
                        Task.id.in_(gated_task_ids),
                        or_(
                            Task.deleted_at.is_not(None),
                            Task.is_archived.is_(True),
                            WorkflowState.is_terminal.is_(True),
                        ),
                    )
                )
            )
            .scalars()
            .all()
        )
    # Re-validate the RECIPIENT at send time too. A notification is queued
    # for a member, and may wait (a reminder until its ``fire_at``, a failed
    # send until its retry); a person removed from the workspace or
    # deactivated meanwhile is no longer someone the workspace tells
    # anything, whatever path queued it.
    members = await live_members(session, org_id=org_id)
    claimed: list[_Claimed] = []
    refused = suppressed = 0
    for n in rows:
        if (n.task_id is not None and n.task_id in ineligible_task_ids) or (
            n.user_id not in members
        ):
            # Task no longer eligible, or recipient no longer a member: drop
            # the queued notification instead of firing it late. Deleting
            # (vs. holding) is safe because a later scan re-creates the
            # reminder only if the task returns to an active state, for a
            # member, and the moment is still in window.
            await session.delete(n)
            suppressed += 1
            continue
        targets = await _targets(session, n, org_id=org_id)
        if isinstance(targets, str):
            _fail(n, targets)
            refused += 1
            continue
        n.claimed_at = now
        claimed.append(_Claimed(n.id, n.user_id, n.channel, n.title, n.body, targets))
    await session.flush()
    return claimed, refused, suppressed


async def _send(
    sender: NotificationSender, claimed: Sequence[_Claimed], *, budget: dt.timedelta
) -> dict[uuid.UUID, _Outcome]:
    """Send every claimed row with no transaction holding a lock, each send
    under its deadline and the pass under ``budget``. Never raises: a failed
    send is an outcome."""
    loop = asyncio.get_running_loop()
    ends = loop.time() + budget.total_seconds()
    outcomes: dict[uuid.UUID, _Outcome] = {}
    for c in claimed:
        out = outcomes[c.id] = _Outcome()
        for i, target in enumerate(c.targets):
            left = ends - loop.time()
            if left <= 0:
                out.released = i == 0
                out.error = out.error or "dispatch budget spent"
                break
            timeout = min(SEND_DEADLINE.total_seconds(), left)
            try:
                await asyncio.wait_for(
                    sender.send(channel=c.channel, target=target.value, title=c.title, body=c.body),
                    timeout=timeout,
                )
                out.delivered += 1
            except (WebPushGone, WebPushRefused):  # gone, or not a push service
                if target.subscription_id is not None:
                    out.gone.append(target.subscription_id)
            except TimeoutError:
                out.error = f"send timed out after {timeout:.0f} s"
            except ChannelUnavailable as exc:
                out.error = out.unavailable = exc.reason
            except Exception as exc:  # channel boundary: isolate per item
                out.error = str(exc)
    return outcomes


async def _record(
    session: AsyncSession,
    claimed: Sequence[_Claimed],
    outcomes: dict[uuid.UUID, _Outcome],
    *,
    org_id: uuid.UUID,
    claimed_at: dt.datetime,
) -> tuple[int, int]:
    """Write each outcome on the row this pass still holds, prune the
    devices the push service reported gone; return ``(sent, failed)``. A
    row whose claim is no longer this pass's (its lease ran out and another
    dispatcher took it) is left to that dispatcher."""
    gone = [sid for o in outcomes.values() for sid in o.gone]
    if gone:
        await session.execute(
            delete(PushSubscription).where(
                PushSubscription.org_id == org_id, PushSubscription.id.in_(gone)
            )
        )
    rows = (
        (
            await session.execute(
                select(Notification)
                .where(
                    Notification.id.in_([c.id for c in claimed]),
                    Notification.claimed_at == claimed_at,
                )
                .with_for_update()
            )
        )
        .scalars()
        .all()
    )
    sent = failed = 0
    now = dt.datetime.now(tz=dt.UTC)
    for n in rows:
        out = outcomes[n.id]
        if out.released:
            n.claimed_at = None
        elif out.delivered > 0:
            n.status = NotificationStatus.sent
            n.sent_at = now
            n.claimed_at = None
            sent += 1
        else:
            _fail(n, out.error or "no live webpush subscriptions")
            failed += 1
    await session.flush()
    return sent, failed


#: The kind of the notification that tells a person one of their channels is
#: not reaching them.
CHANNEL_UNAVAILABLE_KIND = "channel_unavailable"


async def _warn_unavailable(
    session: AsyncSession,
    claimed: Sequence[_Claimed],
    outcomes: dict[uuid.UUID, _Outcome],
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
) -> None:
    """Tell each person whose notification a channel could not carry, on
    their OTHER reachable channels, and log the channel for whoever runs the
    deploy.

    The report never goes through the channel it reports on: on 15 December
    2026 production email had been failing for at least 14 days while every
    Telegram copy arrived, and the only record was ``failed`` on each email
    row (task ee2e7db3). One warning per (person, broken channel, channel it
    goes to, UTC day): a person is told again each day the channel stays
    down, not on every pass. The log line is per pass.

    Not covered: a person whose only channel is the broken one (the log line
    and the row's ``last_error`` in the web list are all that is left), and
    failures a sender does not classify as ``ChannelUnavailable`` (today only
    email does). A failure here is logged and never undoes the outcomes the
    pass recorded."""
    down: dict[tuple[uuid.UUID, NotificationChannelKind], str] = {}
    for c in claimed:
        out = outcomes[c.id]
        if out.unavailable and out.delivered == 0 and not out.released:
            down[(c.user_id, c.channel)] = out.unavailable
    if not down:
        return
    for channel, reason in {ch: r for (_, ch), r in down.items()}.items():
        logger.warning(
            "notification channel %s unavailable (org=%s): %s", channel.value, org_id, reason
        )
    day = dt.datetime.now(tz=dt.UTC).date().isoformat()
    try:
        async with session.begin_nested():
            for (user_id, channel), reason in down.items():
                language = (
                    await session.execute(select(User.language).where(User.id == user_id))
                ).scalar_one_or_none() or DEFAULT_LOCALE
                for other in await reachable_channels(session, org_id=org_id, user_id=user_id):
                    if other is channel:
                        continue
                    await enqueue(
                        session,
                        org_id=org_id,
                        actor_id=actor_id,
                        user_id=user_id,
                        channel=other,
                        kind=CHANNEL_UNAVAILABLE_KIND,
                        title=render(
                            MessageCode.NOTIFICATION_CHANNEL_UNAVAILABLE_TITLE,
                            language,
                            channel=channel.value,
                        ),
                        body=render(
                            MessageCode.NOTIFICATION_CHANNEL_UNAVAILABLE_BODY,
                            language,
                            channel=channel.value,
                            error=reason,
                        ),
                        dedupe_key=(
                            f"{CHANNEL_UNAVAILABLE_KIND}:{user_id}:{channel.value}:"
                            f"{other.value}:{day}"
                        ),
                    )
    except Exception:  # an observer of the pass must not undo the pass
        logger.exception("could not queue the channel-unavailable warning (org=%s)", org_id)


async def dispatch_pending(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    sender: NotificationSender | None = None,
) -> DispatchResult:
    """Send DUE pending notifications honouring per-user channel prefs;
    one failure never aborts the rest (per-item fault isolation).

    The dispatch gate is ``fire_at IS NULL OR fire_at <= now``: a reminder
    enqueued ahead of time stays pending until its firing moment arrives
    (``fire_at``), and notifications with no firing moment (``NULL``) send
    immediately. A transient send failure bumps ``attempts`` and marks the
    row ``failed``; a later scan revives it for retry under the cap.

    No send runs inside a transaction that holds a lock (task ed06b8ef,
    migration 0096). The pass claims the due rows, then commits with
    :func:`tenant_checkpoint`: the claims become visible to every other
    dispatcher, and the caller's transaction ends with them, so whatever
    the caller did before this call is committed here. The sends run in
    the fresh transaction the checkpoint opens, which has only set the
    tenant settings and holds no lock on any table; the outcomes are
    written in it, and the caller commits them. A dispatcher that dies
    mid-pass leaves its rows claimed until :data:`CLAIM_LEASE` runs out;
    they are sent again then, so a notification is sent at least once and
    may be sent twice, never lost."""
    snd = sender or get_sender()
    claimed_at = dt.datetime.now(tz=dt.UTC)
    claimed, refused, suppressed = await _claim(session, org_id=org_id, now=claimed_at)
    await tenant_checkpoint(session)
    outcomes = await _send(snd, claimed, budget=DISPATCH_BUDGET)
    sent, failed = await _record(session, claimed, outcomes, org_id=org_id, claimed_at=claimed_at)
    failed += refused
    await _warn_unavailable(session, claimed, outcomes, org_id=org_id, actor_id=actor_id)
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="notification",
        entity_id=None,
        action="dispatch",
        diff={"sent": str(sent), "failed": str(failed), "suppressed": str(suppressed)},
    )
    return DispatchResult(sent=sent, failed=failed, suppressed=suppressed)


# --- recurring tasks ---


def _advance(when: dt.datetime, freq: RecurrenceFreq, interval: int) -> dt.datetime:
    if freq is RecurrenceFreq.daily:
        return when + dt.timedelta(days=interval)
    if freq is RecurrenceFreq.weekly:
        return when + dt.timedelta(weeks=interval)
    # monthly / yearly: add N calendar months (yearly = interval*12),
    # clamp the day to the target month length.
    months = interval * 12 if freq is RecurrenceFreq.yearly else interval
    month0 = when.month - 1 + months
    year = when.year + month0 // 12
    month = month0 % 12 + 1
    day = min(
        when.day,
        [
            31,
            29 if year % 4 == 0 and (year % 100 != 0 or year % 400 == 0) else 28,
            31,
            30,
            31,
            30,
            31,
            31,
            30,
            31,
            30,
            31,
        ][month - 1],
    )
    return when.replace(year=year, month=month, day=day)


async def create_recurrence(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    freq: RecurrenceFreq,
    next_run: dt.datetime,
    interval: int = 1,
    until: dt.datetime | None = None,
) -> TaskRecurrence:
    await require_role(session, org_id, actor_id, Role.member)
    await tasks_svc.get_task(session, org_id=org_id, task_id=task_id)
    has_dep = (
        await session.execute(
            select(TaskDependency.id)
            .where(
                (TaskDependency.predecessor_id == task_id)
                | (TaskDependency.successor_id == task_id)
            )
            .limit(1)
        )
    ).scalar_one_or_none()
    if has_dep is not None:
        raise DomainError(MessageCode.RECURRENCE_WITH_DEPS)
    rec = (
        await session.execute(select(TaskRecurrence).where(TaskRecurrence.task_id == task_id))
    ).scalar_one_or_none()
    if rec is None:
        rec = TaskRecurrence(
            task_id=task_id,
            org_id=org_id,
            freq=freq,
            interval=interval,
            next_run=next_run,
            until=until,
            active=True,
        )
        session.add(rec)
    else:
        rec.freq = freq
        rec.interval = interval
        rec.next_run = next_run
        rec.until = until
        rec.active = True
        rec.version += 1
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task_recurrence",
        entity_id=task_id,
        action="create",
    )
    return rec


async def spawn_due(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    now: dt.datetime | None = None,
) -> int:
    """Deterministically materialize due recurrences as new independent
    task rows, advance next_run.

    The occurrence copies the template's tags, assignees AND reminder
    offsets, and is anchored on the recurrence's scheduled moment
    (``rec.next_run``): an appointment template (``start_at`` set) spawns
    an appointment at ``next_run`` carrying the template's duration; a
    deadline template (``due_date`` set) spawns a task due at
    ``next_run``. Without this the spawned instance had no firing
    reference and no reminder rows, so a recurring task never fired any
    reminder.

    Each occurrence is materialised inside its own SAVEPOINT, so one
    template that cannot spawn never rolls back the rest of the sweep;
    its schedule is advanced anyway, otherwise the drain would retry
    the same failing spawn forever."""
    ref = now or dt.datetime.now(tz=dt.UTC)
    recs = list(
        (
            await session.execute(
                select(TaskRecurrence).where(
                    TaskRecurrence.active.is_(True),
                    TaskRecurrence.next_run <= ref,
                )
            )
        )
        .scalars()
        .all()
    )
    recs.sort(key=lambda r: (r.next_run, str(r.task_id)))
    spawned = 0
    for rec in recs:
        # Flush the schedule bookkeeping of the previous iterations
        # BEFORE this one opens its SAVEPOINT: rolling a SAVEPOINT back
        # expires every state still dirty in the session, so an
        # un-flushed ``next_run`` advance would be silently reverted and
        # its occurrence spawned twice on the next sweep.
        await session.flush()
        if rec.until is not None and rec.next_run > rec.until:
            rec.active = False
            continue
        tmpl = await tasks_svc.get_task(session, org_id=org_id, task_id=rec.task_id)
        assignee_ids = (
            (
                await session.execute(
                    select(TaskCollaborator.user_id).where(TaskCollaborator.task_id == rec.task_id)
                )
            )
            .scalars()
            .all()
        )
        # Anchor the occurrence on its scheduled moment so reminders have
        # a firing reference: appointment template -> appointment at
        # next_run (+ duration); deadline template -> due at next_run; a
        # template with neither stays untimed (unchanged behaviour).
        is_appointment = tmpl.start_at is not None
        # The tags the template carries are NOT copied verbatim: the
        # occurrence's client/project pair is resolved by the
        # choke-point inside ``create_task`` (docs/adr/0003), and
        # ``spawn_tag_ids`` hands it an already-normalised bag so a
        # template that drifted before the invariant landed does not
        # reject every occurrence, once per sweep, forever.
        tag_ids = await recurrence_svc.spawn_tag_ids(session, template_task_id=rec.task_id)
        try:
            # Per-occurrence SAVEPOINT, the same fault isolation the
            # garden classification drain uses: a template that cannot
            # be materialised (an appointment that would overlap, a
            # broken taxonomy) must not roll back the occurrences this
            # sweep already spawned.
            async with session.begin_nested():
                new_task = await tasks_svc.create_task(
                    session,
                    org_id=org_id,
                    actor_id=actor_id,
                    title=tmpl.title,
                    description=tmpl.description,
                    # ``priority`` is derived from importance x urgency by the
                    # service; copy the axes (mandatory since 0102) instead.
                    importance=tmpl.importance,
                    urgency=tmpl.urgency,
                    estimate_effort_h=tmpl.estimate_effort_h,
                    executor_kind=tmpl.executor_kind,
                    necessity=tmpl.necessity,
                    location=tmpl.location,
                    monetary_cost=tmpl.monetary_cost,
                    budget_id=tmpl.budget_id,
                    start_at=rec.next_run if is_appointment else None,
                    duration_minutes=tmpl.duration_minutes if is_appointment else None,
                    due_date=(
                        rec.next_run if (not is_appointment and tmpl.due_date is not None) else None
                    ),
                    tag_ids=tag_ids,
                    assignee_ids=list(assignee_ids),
                    # The occurrence copies the template's cost and budget: the
                    # server's copy, not the sweep actor's write (docs/adr/0109).
                    economic_grant=economics.system_grant(
                        org_id, purpose="a recurring task copies its template"
                    ),
                )
                # Copy the template's reminder offsets onto the occurrence so it
                # fires the same reminders relative to its anchor.
                src_reminders = (
                    (
                        await session.execute(
                            select(TaskReminder).where(TaskReminder.task_id == rec.task_id)
                        )
                    )
                    .scalars()
                    .all()
                )
                for sr in src_reminders:
                    session.add(
                        TaskReminder(
                            org_id=org_id,
                            task_id=new_task.id,
                            offset_minutes=sr.offset_minutes,
                            channels=sr.channels,
                        )
                    )
        except Exception:
            # Poison template: this occurrence is lost, but the schedule
            # still advances below so the drain makes progress instead
            # of re-attempting the same failing spawn every sweep.
            logger.exception("recurrence spawn failed (task_id=%s)", rec.task_id)
        else:
            rec.last_spawned_at = ref
            spawned += 1
        rec.next_run = _advance(rec.next_run, rec.freq, rec.interval)
        if rec.until is not None and rec.next_run > rec.until:
            rec.active = False
    await session.flush()
    return spawned


async def _user_reminder_ctx(
    session: AsyncSession,
    *,
    user_id: uuid.UUID,
    cache: dict[uuid.UUID, tuple[dt.tzinfo, int, str]],
) -> tuple[dt.tzinfo, int, str]:
    """The recipient's ``(timezone, day_start_minute, language)``, memoised
    per sweep. The timezone renders labels in local time and detects the
    date-only sentinel; ``day_start_minute`` anchors a date-only task's
    reminders to the morning (``timewindow.day_start_anchor``); ``language``
    (en / it, default ``en``) localises the reminder title and body."""
    cached = cache.get(user_id)
    if cached is not None:
        return cached
    row = (
        await session.execute(
            select(User.timezone, User.day_start_minute, User.language).where(User.id == user_id)
        )
    ).one_or_none()
    ctx: tuple[dt.tzinfo, int, str]
    if row is None:
        ctx = (dt.UTC, DEFAULT_DAY_START_MINUTE, DEFAULT_LOCALE)
    else:
        ctx = (
            resolve_tz(row.timezone),
            row.day_start_minute or DEFAULT_DAY_START_MINUTE,
            row.language or DEFAULT_LOCALE,
        )
    cache[user_id] = ctx
    return ctx


def _humanize_offset(minutes: int, locale: str) -> str:
    """A reminder offset in minutes as a human string in ``locale`` (en /
    it): exact day / hour multiples read as "1 day" / "3 hours" ("1
    giorno" / "3 ore"); a mixed sub-day value as "2 hours 10 min"; a
    sub-hour value as "30 min". So the reminder body shows "(2 days
    before)" / "(2 giorni prima)" instead of "(2880 min before)"."""
    if minutes % 1440 == 0:
        d = minutes // 1440
        return render(
            MessageCode.DURATION_DAY if d == 1 else MessageCode.DURATION_DAYS, locale, n=d
        )
    if minutes < 60:
        return render(MessageCode.DURATION_MIN, locale, n=minutes)
    h, m = divmod(minutes, 60)
    hours = render(MessageCode.DURATION_HOUR if h == 1 else MessageCode.DURATION_HOURS, locale, n=h)
    if m == 0:
        return hours
    return f"{hours} {render(MessageCode.DURATION_MIN, locale, n=m)}"


# A reminder whose fire moment is more than this in the past is dropped
# rather than dispatched. It still covers a task added a little after its
# fire moment, but not a long-overdue task, nor a fire_at that re-surfaces
# with a fresh dedupe key (a release that changes the date-only anchor
# would otherwise re-send every past reminder at once -- the v2.0.93
# symptom). The task still shows overdue in the UI; this only governs the
# pre-due nudge.
STALE_GRACE = dt.timedelta(days=1)


async def scan_reminders(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    within_days: int = 1,
    now: dt.datetime | None = None,
) -> int:
    """Enqueue (idempotent) reminders for a task's recipients -- its owner,
    its collaborators, and its assignee when that assignee is a human
    identity -- that have an enabled channel. An AI-assistant assignee is
    never notified (it has no inbox; owner and collaborators are always real
    users by FK). Each task fires its configured ``task_reminders`` N
    minutes before a firing reference:

      * appointment tasks (``start_at`` set) fire relative to ``start_at``
        with minute precision;
      * date-only tasks (``due_date`` stored at end-of-day) anchor their
        reminders to the START of the due day -- ``day_start_minute``
        after local midnight in the recipient's timezone (configurable,
        default 0) -- NOT to the 23:59:59 end-of-day expiry sentinel. So
        "due today, no time" fires in the morning instead of at 23:59,
        which the user perceives as a day late. (The expiry/overdue
        boundary is unchanged: it is still end-of-day.)

    A deadline without explicit reminders gets one implicit reminder at
    the anchor. Sub-day offsets (``0 < off < 1440``) only have a defined
    firing minute when the task has a ``start_at``; on date-only tasks
    they are promoted to ``0`` (at the anchor) so they fire at a defined
    moment rather than silently bucketing to one day before the due date
    (the pre-v2.0.27 behaviour).

    The label, the date-only detection and the day-start anchor are all
    computed in the RECIPIENT's timezone (``users.timezone``, UTC when
    unset): a date-only ``due_date`` is end-of-day in the owner's zone,
    which round-trips to 23:59:59 there. The firing moment (``fire_at``)
    is an absolute instant and is timezone-independent."""
    ref = now or dt.datetime.now(tz=dt.UTC)
    # Horizon is "end of the (ref + within_days) calendar day in UTC":
    # since migration 0005 a date-only ``due_date`` lands at 23:59:59
    # UTC, so a simple ``ref + N days`` cutoff would silently exclude
    # tonight's end-of-day deadlines when scan_reminders runs in the
    # early evening. Padding to end-of-day matches the user-facing
    # "within N days" intent ("today + tomorrow, all of them").
    horizon_day = (ref + dt.timedelta(days=within_days)).date()
    horizon = dt.datetime.combine(horizon_day, dt.time(23, 59, 59), tzinfo=dt.UTC)
    candidates = list(
        (
            await session.execute(
                select(Task)
                .join(WorkflowState, WorkflowState.id == Task.state_id)
                .where(
                    Task.deleted_at.is_(None),
                    Task.is_archived.is_(False),
                    WorkflowState.is_terminal.is_(False),
                    or_(
                        Task.start_at.is_not(None),
                        Task.due_date.is_not(None),
                    ),
                )
            )
        )
        .scalars()
        .unique()
        .all()
    )
    ctx_cache: dict[uuid.UUID, tuple[dt.tzinfo, int, str]] = {}
    # The channels each recipient can be reached on, resolved once per
    # recipient: several tasks share their people.
    reachable_by_user: dict[uuid.UUID, list[NotificationChannelKind]] = {}
    # Members who can still act on what they are reminded about, computed
    # ONCE here rather than per recipient (``live_members``).
    members = await live_members(session, org_id=org_id)
    # Deep-link base for the task reference appended to every reminder body
    # (telegram/email render it clickable; the service worker opens it on a
    # webpush notification click). The SPA routes a single task at /tasks/<id>.
    base_url = get_settings().frontend_base_url.rstrip("/")
    enqueued = 0
    for t in candidates:
        if t.start_at is not None:
            reference: dt.datetime = t.start_at
            is_due_date = False
        elif t.due_date is not None:
            reference = t.due_date
            is_due_date = True
        else:
            continue
        if reference.tzinfo is None:
            reference = reference.replace(tzinfo=dt.UTC)
        # Cap how far ahead we look (a 1-week reminder on a task due
        # in 4 months is still in-window once it gets close enough).
        if reference > horizon + dt.timedelta(days=120):
            continue
        reminder_rows = list(
            (await session.execute(select(TaskReminder).where(TaskReminder.task_id == t.id)))
            .scalars()
            .all()
        )
        # (offset_minutes, channels) per reminder; no explicit reminders ->
        # one implicit "at due" reminder on the recipient's default channels.
        reminder_specs: list[tuple[int, list[str] | None]] = [
            (r.offset_minutes, r.channels) for r in reminder_rows
        ] or [(0, None)]
        recipients = set(
            (
                await session.execute(
                    select(TaskCollaborator.user_id).where(TaskCollaborator.task_id == t.id)
                )
            )
            .scalars()
            .all()
        )
        # Recipients = owner + collaborators + the assignee when it is a
        # human. owner_id and collaborator user_ids are always real users
        # (FK to ``users``), so no bot can appear there. The only recipient
        # that can be a bot is the primary ``assignee_id`` (an identity that
        # may be an AI assistant): resolve it and add it only when its kind
        # is ``user`` -- an assistant assignee is never notified (no inbox).
        recipients.add(t.owner_id)
        if t.assignee_id is not None:
            ident = (
                await session.execute(
                    select(Identity.kind, Identity.user_id).where(Identity.id == t.assignee_id)
                )
            ).one_or_none()
            if ident is not None and ident.kind == IdentityKind.user and ident.user_id is not None:
                recipients.add(ident.user_id)
        # ``recipients & members``: the owner, the collaborators and a
        # human assignee are all users, and any of the three can have been
        # deactivated or removed since the task was written. Whoever is left
        # gets the reminder; when nobody is, the task's deadline stops being
        # watched, which is a real gap and the reason the pickers refuse to
        # create this state in the first place.
        for uid in sorted(recipients & members, key=str):
            if uid not in reachable_by_user:
                reachable_by_user[uid] = await reachable_channels(
                    session, org_id=org_id, user_id=uid
                )
            channels = reachable_by_user[uid]
            if not channels:
                continue
            tz, day_start_minute, language = await _user_reminder_ctx(
                session, user_id=uid, cache=ctx_cache
            )
            # Reminder title in the recipient's language (same for every
            # offset on this task); the body adds the due moment + offset.
            rtitle = render(MessageCode.REMINDER_TITLE, language, title=t.title)
            local = reference.astimezone(tz)
            # date-only ("no time set") detection in the RECIPIENT's own
            # timezone: a date-only due is end-of-day in the owner's zone,
            # which round-trips to 23:59:59 there. Appointment tasks always
            # carry a real time.
            date_only = (
                is_due_date and local.hour == 23 and local.minute == 59 and local.second == 59
            )
            when_label = (
                local.date().isoformat() if date_only else local.strftime("%Y-%m-%d %H:%M %Z")
            )
            # Date-only tasks anchor to the START of the due day (day_start
            # after local midnight), NOT the 23:59:59 expiry sentinel, so a
            # "due today" reminder fires in the morning. Timed/appointment
            # tasks fire relative to their real instant.
            anchor = (
                day_start_anchor(local.date(), tz, day_start_minute) if date_only else reference
            )
            for raw_off, rchannels in reminder_specs:
                # Sub-day offsets on a date-only task have no defined
                # firing minute -> fire at the anchor ("at due").
                off = 0 if date_only and 0 < raw_off < 1440 else raw_off
                fire_at = anchor - dt.timedelta(minutes=off)
                if fire_at > horizon:
                    continue
                # Don't re-send a reminder whose moment is long past: an
                # overdue task, or a fire_at re-surfaced under a new dedupe
                # key, must not fire a stale pre-due nudge weeks late.
                if fire_at < ref - STALE_GRACE:
                    continue
                # Body in the recipient's language: the title is already the
                # notification title, so don't repeat it. Show the due moment
                # (date for date-only, date+time for appointments) + the
                # deep-link. Offset 0 omits the lead time; an early reminder
                # states it in human units (h/d), not raw minutes.
                detail = (
                    render(MessageCode.REMINDER_DUE, language, when=when_label)
                    if off == 0
                    else render(
                        MessageCode.REMINDER_DUE_BEFORE,
                        language,
                        when=when_label,
                        offset=_humanize_offset(off, language),
                    )
                )
                reminder_body = f"{detail}\n{base_url}/tasks/{t.id}"
                # Per-reminder channel selection: NULL channels = the
                # recipient's default (all usable prefs); a set list restricts
                # this reminder to those channels (intersected with usable).
                eff_channels = (
                    channels
                    if not rchannels
                    else [c for c in channels if c.value in set(rchannels)]
                )
                for channel in eff_channels:
                    await enqueue(
                        session,
                        org_id=org_id,
                        actor_id=actor_id,
                        user_id=uid,
                        channel=channel,
                        kind="reminder",
                        title=rtitle,
                        body=reminder_body,
                        dedupe_key=(f"reminder:{t.id}:{uid}:{channel.value}:{fire_at.isoformat()}"),
                        fire_at=fire_at,
                        # Gate this reminder on the task's live state at
                        # dispatch: a reminder held until ``fire_at`` must be
                        # dropped if the task reaches a terminal state (or is
                        # archived / deleted) before it fires.
                        task_id=t.id,
                    )
                    enqueued += 1
    return enqueued


async def list_reminders(
    session: AsyncSession, *, org_id: uuid.UUID, task_id: uuid.UUID
) -> list[TaskReminder]:
    return list(
        (
            await session.execute(
                select(TaskReminder)
                .where(TaskReminder.task_id == task_id)
                .order_by(TaskReminder.offset_minutes)
            )
        )
        .scalars()
        .all()
    )


def _normalize_channels(channels: list[str] | None) -> list[str] | None:
    """Keep only valid channel values (dedup, order-preserving). Empty / None
    -> None, meaning "the recipient's default" (all their enabled channels)."""
    if not channels:
        return None
    valid = {c.value for c in NotificationChannelKind}
    out: list[str] = []
    for c in channels:
        if c in valid and c not in out:
            out.append(c)
    return out or None


async def add_reminder(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    offset_minutes: int,
    channels: list[str] | None = None,
) -> TaskReminder:
    await require_role(session, org_id, actor_id, Role.member)
    await tasks_svc.get_task(session, org_id=org_id, task_id=task_id)
    eff_channels = _normalize_channels(channels)
    existing = (
        await session.execute(
            select(TaskReminder).where(
                TaskReminder.task_id == task_id,
                TaskReminder.offset_minutes == offset_minutes,
            )
        )
    ).scalar_one_or_none()
    if existing is not None:
        # Re-adding the same offset updates its channel selection.
        if existing.channels != eff_channels:
            existing.channels = eff_channels
            await session.flush()
        return existing
    r = TaskReminder(
        org_id=org_id,
        task_id=task_id,
        offset_minutes=max(0, offset_minutes),
        channels=eff_channels,
    )
    session.add(r)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="add_reminder",
    )
    return r


async def remove_reminder(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    task_id: uuid.UUID,
    reminder_id: uuid.UUID,
) -> None:
    await require_role(session, org_id, actor_id, Role.member)
    await session.execute(
        delete(TaskReminder).where(TaskReminder.id == reminder_id, TaskReminder.task_id == task_id)
    )
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="task",
        entity_id=task_id,
        action="remove_reminder",
    )


async def list_notifications(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID | None = None,
    status: NotificationStatus | None = None,
) -> Sequence[Notification]:
    stmt = select(Notification)
    if user_id is not None:
        stmt = stmt.where(Notification.user_id == user_id)
    if status is not None:
        stmt = stmt.where(Notification.status == status)
    stmt = stmt.order_by(Notification.created_at.desc())
    return list((await session.execute(stmt)).scalars().all())


async def delete_notification(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    notification_id: uuid.UUID,
) -> None:
    """Dismiss a notification from the actor's log. Scoped to the actor's
    own rows (a member can only clear notifications addressed to them)."""
    n = (
        await session.execute(
            select(Notification).where(
                Notification.id == notification_id,
                Notification.org_id == org_id,
                Notification.user_id == actor_id,
            )
        )
    ).scalar_one_or_none()
    if n is None:
        raise DomainError(MessageCode.NOTIFICATION_NOT_FOUND)
    await session.delete(n)
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="notification",
        entity_id=notification_id,
        action="delete",
    )
