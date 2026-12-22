"""What the assistant and the email responder wrote stays while it is valid,
and goes once deleted, after at most 90 days, or with the account
(docs/adr/0106, Limits).

Valid: a Telegram reply in a chat still bound to its user, the turns of
such a chat, a draft pending, drafted or sent. Deleted: a draft the person
rejected, a reply or a conversation whose chat binding was removed or moved
to another chat. The worker that purges terminal webhook deliveries
(``mycelium_worker.webhooks``) purges these too. A workspace deleted takes
its replies, its drafts and the turns naming its replies; a user deleted
takes everything of theirs, the conversation of their chat included.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from sqlalchemy import select, text
from test_note_erasure_derivatives import _org, owner  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.email import EmailMessage, EmailProvider, EmailResponderJob
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.telegram import TelegramAssistantJob
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import auth, retention, telegram_link
from mycelium_core.services import email as email_svc
from mycelium_core.services import memberships as memberships_svc

_ = owner  # fixture

_OLD = dt.timedelta(days=91)
_YOUNG = dt.timedelta(days=89)


@pytest.fixture
def db(owner: sa.Engine) -> Iterator[sa.Engine]:
    yield owner


def _chat() -> int:
    return uuid.uuid4().int & 0x7FFFFFFFFFFF


def _link(db: sa.Engine, user: uuid.UUID, chat: int) -> None:
    """A chat bound to the user, as ``consume_telegram_link_code`` binds it."""
    with db.begin() as c:
        c.execute(
            text(
                "INSERT INTO telegram_links (user_id, chat_id) VALUES (:u, :c)"
                " ON CONFLICT (user_id) DO UPDATE SET chat_id = EXCLUDED.chat_id"
            ),
            {"u": user, "c": chat},
        )


async def _reply(org: uuid.UUID, user: uuid.UUID, chat: int, words: str) -> uuid.UUID:
    """A Telegram assistant job answered, with its turns stored."""
    update_id = uuid.uuid4().int & 0x7FFFFFFF
    async with tenant_session(str(org), str(user)) as s:
        await assistant_svc.enqueue_turn(
            s, org_id=org, user_id=user, chat_id=chat, update_id=update_id, text=f"ask {words}"
        )
        job = (
            await s.execute(
                select(TelegramAssistantJob).where(TelegramAssistantJob.update_id == update_id)
            )
        ).scalar_one()
        job.status = "done"
        job.reply_text = f"reply {words}"
        await assistant_svc._append_turns(  # pyright: ignore[reportPrivateUsage]
            s,
            chat_id=chat,
            user_id=user,
            job_id=job.id,
            new=[("user", f"ask {words}"), ("assistant", words)],
        )
        return job.id


async def _draft(
    org: uuid.UUID, user: uuid.UUID, status: str, words: str, *, on_demand: bool = True
) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        acc = await email_svc.create_account(
            s,
            org_id=org,
            actor_id=user,
            provider=EmailProvider.imap_generic,
            email_address=f"{uuid.uuid4().hex[:8]}@example.test",
            secret="pw",
            imap_host="imap.example.test",
            smtp_host="smtp.example.test",
        )
        msg = EmailMessage(
            org_id=org,
            account_id=acc.id,
            provider_message_id=uuid.uuid4().hex,
            from_addr="a@example.test",
            to_addrs="me@example.test",
            received_at=dt.datetime.now(tz=dt.UTC),
        )
        s.add(msg)
        await s.flush()
        # Queued the way the product queues it: asked for by the user, or by
        # the mailbox's sync running as the user.
        if on_demand:
            await email_svc.enqueue_draft(s, org_id=org, actor_id=user, message_id=msg.id)
        else:
            await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=acc.id)
        job = (
            await s.execute(select(EmailResponderJob).where(EmailResponderJob.message_id == msg.id))
        ).scalar_one()
        job.status = status
        job.draft_reply = f"draft {words}"
        job.finished_at = dt.datetime.now(tz=dt.UTC)
        await s.flush()
        return job.id


def _age(db: sa.Engine, table: str, row: uuid.UUID, column: str, by: dt.timedelta) -> None:
    with db.begin() as c:
        c.execute(
            # Names are the test's own constants; the values are parameters.
            # Shifted back from what is stored: a NULL stays NULL, so a
            # moment the code never recorded is not made up by the test.
            text(f"UPDATE {table} SET {column} = {column} - :by WHERE id = :id"),  # noqa: S608
            {"by": by, "id": row},
        )


def _age_conversation(db: sa.Engine, chat: int, by: dt.timedelta) -> None:
    with db.begin() as c:
        c.execute(
            text(
                "UPDATE telegram_conversations SET unbound_at = unbound_at - :by WHERE chat_id = :c"
            ),
            {"by": by, "c": chat},
        )


def _found(db: sa.Engine, words: str) -> list[str]:
    hits: list[str] = []
    with db.connect() as c:
        for table, column in (
            ("telegram_assistant_jobs", "reply_text"),
            ("telegram_assistant_jobs", "prompt_text"),
            ("telegram_conversations", "turns"),
            ("email_responder_jobs", "draft_reply"),
        ):
            if c.execute(
                text(f"SELECT 1 FROM {table} WHERE CAST({column} AS text) LIKE :w"),  # noqa: S608
                {"w": f"%{words}%"},
            ).first():
                hits.append(f"{table}.{column}")
    return hits


async def _purge(org: uuid.UUID, user: uuid.UUID) -> None:
    async with tenant_session(str(org), str(user), actor_kind="system") as s:
        await retention.purge_deleted_assistant_outputs(s, org_id=org)


async def _unlink(org: uuid.UUID, user: uuid.UUID) -> None:
    """The person unlinks their chat: an act reserved to a person."""
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        assert await telegram_link.unlink(s, user_id=user)


# --- valid content is never purged ------------------------------------------


@pytest.mark.parametrize("status", ["pending", "drafted", "sent"])
async def test_a_valid_draft_older_than_90_days_is_kept(db: sa.Engine, status: str) -> None:
    org, user = await _org()
    w = uuid.uuid4().hex
    job = await _draft(org, user, status, w)
    _age(db, "email_responder_jobs", job, "finished_at", _OLD)
    _age(db, "email_responder_jobs", job, "updated_at", _OLD)
    await _purge(org, user)
    assert _found(db, w) == ["email_responder_jobs.draft_reply"]


async def test_a_reply_in_a_bound_chat_older_than_90_days_is_kept(db: sa.Engine) -> None:
    org, user = await _org()
    chat = _chat()
    _link(db, user, chat)
    w = uuid.uuid4().hex
    job = await _reply(org, user, chat, w)
    _age(db, "telegram_assistant_jobs", job, "created_at", _OLD)
    _age(db, "telegram_assistant_jobs", job, "updated_at", _OLD)
    await _purge(org, user)
    assert _found(db, w) == [
        "telegram_assistant_jobs.reply_text",
        "telegram_assistant_jobs.prompt_text",
        "telegram_conversations.turns",
    ]


# --- deleted content goes after 90 days, and not before ---------------------


async def test_a_rejected_draft_loses_its_text_after_90_days(db: sa.Engine) -> None:
    """The row stays, as for an erased draft: without it the next sync would
    draft the message again."""
    org, user = await _org()
    old, young = uuid.uuid4().hex, uuid.uuid4().hex
    old_job = await _draft(org, user, "rejected", old)
    await _draft(org, user, "rejected", young)
    _age(db, "email_responder_jobs", old_job, "finished_at", _OLD)
    _age(db, "email_responder_jobs", old_job, "updated_at", _OLD)
    await _purge(org, user)
    assert _found(db, old) == []
    assert _found(db, young) == ["email_responder_jobs.draft_reply"]
    with db.connect() as c:
        assert (
            c.execute(
                text("SELECT status FROM email_responder_jobs WHERE id = :i"), {"i": old_job}
            ).scalar_one()
            == "rejected"
        )


async def test_an_unlinked_chat_goes_90_days_after_the_unlink(db: sa.Engine) -> None:
    """Unlinking the chat deletes the binding; the replies of that chat and
    its conversation are kept 90 days from the unlink, then go."""
    org, user = await _org()
    chat = _chat()
    _link(db, user, chat)
    w = uuid.uuid4().hex
    job = await _reply(org, user, chat, w)
    await _unlink(org, user)
    await _purge(org, user)
    assert len(_found(db, w)) == 3, "purged before 90 days"
    _age(db, "telegram_assistant_jobs", job, "unbound_at", _YOUNG)
    _age_conversation(db, chat, _YOUNG)
    await _purge(org, user)
    assert len(_found(db, w)) == 3, "purged before 90 days"
    _age(db, "telegram_assistant_jobs", job, "unbound_at", _OLD - _YOUNG)
    _age_conversation(db, chat, _OLD - _YOUNG)
    await _purge(org, user)
    assert _found(db, w) == []


async def test_a_chat_moved_to_another_chat_leaves_the_old_one_deleted(db: sa.Engine) -> None:
    """Binding the user to another chat deletes the old binding: the old
    chat's replies are deleted content; the new chat's are valid."""
    org, user = await _org()
    first, second = _chat(), _chat()
    _link(db, user, first)
    w1 = uuid.uuid4().hex
    job = await _reply(org, user, first, w1)
    _link(db, user, second)
    w2 = uuid.uuid4().hex
    await _reply(org, user, second, w2)
    _age(db, "telegram_assistant_jobs", job, "unbound_at", _OLD)
    _age_conversation(db, first, _OLD)
    await _purge(org, user)
    assert _found(db, w1) == []
    assert len(_found(db, w2)) == 3


async def test_relinking_the_same_chat_makes_it_valid_again(db: sa.Engine) -> None:
    org, user = await _org()
    chat = _chat()
    _link(db, user, chat)
    w = uuid.uuid4().hex
    await _reply(org, user, chat, w)
    await _unlink(org, user)
    _link(db, user, chat)
    with db.begin() as c:
        c.execute(
            text(
                "UPDATE telegram_assistant_jobs SET created_at = created_at - :by,"
                " unbound_at = unbound_at - :by WHERE chat_id = :c"
            ),
            {"by": _OLD, "c": chat},
        )
    await _purge(org, user)
    assert len(_found(db, w)) == 3


# --- account deletion -------------------------------------------------------


async def test_a_deleted_workspace_leaves_none_of_its_replies_drafts_or_turns(
    db: sa.Engine,
) -> None:
    """A workspace deleted (``delete_org_for_user``) takes its replies, its
    drafts, and the turns of the user's chat that name its replies; the
    user's other workspace keeps its own."""
    home, user = await _org()
    async with tenant_session(str(home), str(user)) as s:
        doomed = await auth.create_org_for_user(s, user_id=user, name="Doomed")
    chat = _chat()
    _link(db, user, chat)
    w, kept = uuid.uuid4().hex, uuid.uuid4().hex
    await _reply(doomed, user, chat, w)
    await _draft(doomed, user, "drafted", w)
    await _reply(home, user, chat, kept)
    assert len(_found(db, w)) == 4
    async with tenant_session(str(home), str(user)) as s:
        await auth.delete_org_for_user(s, user_id=user, org_id=doomed)
    assert _found(db, w) == []
    assert len(_found(db, kept)) == 3


async def test_a_deleted_user_leaves_nothing_of_theirs(db: sa.Engine) -> None:
    """No service deletes a user; the database does, by cascade from
    ``users``. Their replies, drafts and their chat's conversation go."""
    home, user = await _org()
    chat = _chat()
    _link(db, user, chat)
    w = uuid.uuid4().hex
    await _reply(home, user, chat, w)
    await _draft(home, user, "drafted", w)
    assert len(_found(db, w)) == 4
    with db.begin() as c:
        c.execute(text("DELETE FROM users WHERE id = :u"), {"u": user})
    assert _found(db, w) == []
    with db.connect() as c:
        assert (
            c.execute(
                text("SELECT 1 FROM telegram_conversations WHERE chat_id = :c"), {"c": chat}
            ).first()
            is None
        )


# --- a membership that ends -------------------------------------------------


async def _joined(
    org: uuid.UUID, owner_id: uuid.UUID, member: uuid.UUID, role: Role = Role.member
) -> None:
    async with tenant_session(str(org), str(owner_id)) as s:
        s.add(Membership(org_id=org, user_id=member, role=role))
        await s.flush()


async def _member_with_outputs(
    db: sa.Engine,
) -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, uuid.UUID, str, str, list[tuple[str, uuid.UUID]]]:
    """A workspace, a member of it who also has a workspace of their own, and
    in each a reply (with its turns) and a draft of the member's: the
    marker ``w`` in the shared workspace, ``h`` in the member's own."""
    org, owner_id = await _org()
    home, member = await _org()
    await _joined(org, owner_id, member)
    chat = _chat()
    _link(db, member, chat)
    w, h = uuid.uuid4().hex, uuid.uuid4().hex
    jobs = [
        ("telegram_assistant_jobs", await _reply(org, member, chat, w)),
        ("email_responder_jobs", await _draft(org, member, "drafted", w)),
    ]
    await _reply(home, member, chat, h)
    await _draft(home, member, "drafted", h)
    assert len(_found(db, w)) == 4 and len(_found(db, h)) == 4
    return org, owner_id, home, member, w, h, jobs


async def _remove(org: uuid.UUID, owner_id: uuid.UUID, member: uuid.UUID) -> None:
    async with tenant_session(str(org), str(owner_id)) as s:
        await memberships_svc.remove_member(s, org_id=org, actor_id=owner_id, target_user_id=member)


def _age_jobs(db: sa.Engine, member: uuid.UUID, by: dt.timedelta) -> None:
    """Every job of the member, in every workspace, as if the time passed:
    a job the trigger marked where it should not is purged too."""
    with db.begin() as c:
        for table in ("telegram_assistant_jobs", "email_responder_jobs"):
            c.execute(
                text(
                    f"UPDATE {table} SET membership_ended_at = membership_ended_at - :by"  # noqa: S608
                    " WHERE user_id = :u"
                ),
                {"by": by, "u": member},
            )


async def test_a_removed_members_replies_and_drafts_go_90_days_after_the_removal(
    db: sa.Engine,
) -> None:
    """A member removed from a workspace: their replies (with their turns)
    and their drafts there are deleted content, kept 90 days from the
    removal, then purged. What they wrote in their own workspace stays."""
    org, owner_id, home, member, w, h, _jobs = await _member_with_outputs(db)
    await _remove(org, owner_id, member)
    await _purge(org, owner_id)
    assert len(_found(db, w)) == 4, "purged before 90 days"
    _age_jobs(db, member, _YOUNG)
    await _purge(org, owner_id)
    assert len(_found(db, w)) == 4, "purged before 90 days"
    _age_jobs(db, member, _OLD - _YOUNG)
    await _purge(org, owner_id)
    await _purge(home, member)
    assert _found(db, w) == []
    assert len(_found(db, h)) == 4, "the member's own workspace was touched"


async def test_a_member_who_joins_again_finds_their_replies_and_drafts_valid(
    db: sa.Engine,
) -> None:
    org, owner_id, _home, member, w, _h, jobs = await _member_with_outputs(db)
    await _remove(org, owner_id, member)
    await _joined(org, owner_id, member)
    _age_jobs(db, member, _OLD)
    for table, job in jobs:
        _age(db, table, job, "created_at", _OLD)
    await _purge(org, owner_id)
    assert len(_found(db, w)) == 4


async def test_the_sync_drafts_stay_with_the_mailbox_when_the_owner_they_name_is_removed(
    db: sa.Engine,
) -> None:
    """The sync queues its drafts as the earliest owner, but they are the
    mailbox's output. Another owner removing that owner leaves them valid
    past 90 days; a draft the removed owner asked for on demand goes."""
    org, first = await _org()
    _home, second = await _org()
    await _joined(org, first, second, Role.owner)
    mailbox, asked = uuid.uuid4().hex, uuid.uuid4().hex
    sync_job = await _draft(org, first, "drafted", mailbox, on_demand=False)
    asked_job = await _draft(org, first, "drafted", asked)
    await _remove(org, second, first)
    _age_jobs(db, first, _OLD)
    for job in (sync_job, asked_job):
        _age(db, "email_responder_jobs", job, "created_at", _OLD)
        _age(db, "email_responder_jobs", job, "finished_at", _OLD)
    await _purge(org, second)
    assert _found(db, mailbox) == ["email_responder_jobs.draft_reply"]
    assert _found(db, asked) == []
