"""Retention of what the assistant and the email responder wrote (docs/adr/0106).

What is valid stays as long as it is valid, with no time limit: a Telegram
reply and the turns of a chat still bound to their user, a draft pending,
drafted or sent. What was deleted keeps its text for at most
``deleted_output_retention_days`` from the deletion, then goes:

- a draft the person rejected (``email.reject_draft``, which stamps
  ``finished_at``) loses its text; the row stays, so the message it answers
  is not drafted again;
- a reply, and a conversation, whose chat binding was removed or moved to
  another chat (``unbound_at``, kept by a trigger on ``telegram_links``) go,
  and a reply that goes takes its turns from the conversation (trigger);
- a reply, and a draft the user asked for on demand, of a user whose
  membership of the workspace ended (``membership_ended_at``, kept by a
  trigger on ``memberships``): the reply goes with its turns, the draft
  loses its text. A membership made again before the purge makes them valid
  again. A draft the sync queued is the mailbox's and is never marked.

A draft of an email message that goes, an email account that goes, a
workspace or a user that goes take their rows at once, by cascade.

Run by the worker's webhook loop, which sweeps every workspace
(``mycelium_worker.webhooks``).
"""

from __future__ import annotations

import datetime as dt
import uuid

from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings


def _cutoff() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC) - dt.timedelta(
        days=get_settings().deleted_output_retention_days
    )


async def purge_deleted_assistant_outputs(session: AsyncSession, *, org_id: uuid.UUID) -> int:
    """Purge what this workspace's assistant and email responder wrote and
    was deleted longer ago than the window; return how many rows changed.
    A conversation belongs to a chat, not to a workspace: those of chats
    unbound longer ago than the window go in every sweep, whichever
    workspace it is run for."""
    cut = _cutoff()
    drafts = await session.execute(
        text(
            "UPDATE email_responder_jobs SET draft_reply = NULL"
            " WHERE org_id = :org AND draft_reply IS NOT NULL AND ("
            "   (status = 'rejected' AND coalesce(finished_at, updated_at) < :cut)"
            "   OR membership_ended_at < :cut)"
        ),
        {"org": str(org_id), "cut": cut},
    )
    replies = await session.execute(
        text(
            "DELETE FROM telegram_assistant_jobs"
            " WHERE org_id = :org AND (unbound_at < :cut OR membership_ended_at < :cut)"
        ),
        {"org": str(org_id), "cut": cut},
    )
    conversations = await session.execute(
        text("DELETE FROM telegram_conversations WHERE unbound_at < :cut"),
        {"cut": cut},
    )
    changed = 0
    for result in (drafts, replies, conversations):
        changed += int(result.rowcount or 0)  # type: ignore[attr-defined]
    return changed


__all__ = ["purge_deleted_assistant_outputs"]
