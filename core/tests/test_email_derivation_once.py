"""An email becomes at most one note and at most one task (task 638b8b73).

``email_to_note`` and ``email_to_task`` used to create a fresh note (task)
on every call and then overwrite the message's back-link with it: a second
click, a retried request or an agent repeating a tool call left an orphan
behind and repointed the email at the newest copy. Two concurrent calls
did not duplicate, but the loser failed with a version conflict instead of
being answered.

The identity of what an email became is the message's own back-link
column, and the database holds it two ways: the call locks the message row
before reading the link, so a concurrent caller waits and is answered with
the winner's id, and a trigger (migration 0116) refuses any UPDATE that
moves a link from one target to another, whatever path writes it.

The same shape, found by the inventory, in ``promote_note_to_task``: its
refusal of a second promotion read ``promoted_at`` without a lock, so two
concurrent promotions each made a task. The note is now locked, and a
partial unique index holds one ``promoted_from`` link per note.

Observed on 8d8d3452, before the correction (services reverted, trigger
and index absent: 8 of the 14 email tests and both promotion tests
failed): the sequential tests returned a second id
(``assert second == first``); in the concurrent ones the second caller
raised ``ConflictError`` ("Stale version write"); the trashed-target tests
made a new note (task) instead of refusing; the trigger test found the
overwrite accepted; the concurrent promotion was not refused and made a
second task; and a second ``promoted_from`` link was accepted. The purge,
other-workspace and failure-then-retry tests passed then too: they guard the
correction against refusing more than it should.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import importlib.util
import uuid
from collections.abc import Awaitable, Callable
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from sqlalchemy import delete, func, select, update
from sqlalchemy.exc import DBAPIError, IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.email_connector import FetchedMessage, OutgoingMessage
from mycelium_core.errors import ConflictError, DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.email import EmailMessage, EmailProvider
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_link import NoteNoteLink, NoteTaskLink
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import TagKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_collaborator import TaskCollaborator
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import email as svc
from mycelium_core.services import note_links, taxonomy
from mycelium_core.services import note_parts as note_parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup

KINDS = ("note", "task")


class FakeConnector:
    def __init__(self, messages: list[FetchedMessage]) -> None:
        self.messages = messages

    async def fetch(self, *, limit: int = 50) -> list[FetchedMessage]:
        return self.messages[:limit]

    async def send(self, message: OutgoingMessage) -> str:  # pragma: no cover - unused
        return "<sent@mycelium>"


def _fetched(subject: str) -> FetchedMessage:
    pid = uuid.uuid4().hex
    return FetchedMessage(
        provider_message_id=pid,
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        thread_id=None,
        message_id=f"<{pid}@example.test>",
        subject=subject,
        body_text=f"body of {subject}",
    )


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        a = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="EM",
        )
    return a.org_id, a.user_id


async def _message(org: uuid.UUID, user: uuid.UUID, subject: str) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        acc = await svc.create_account(
            s,
            org_id=org,
            actor_id=user,
            provider=EmailProvider.imap_generic,
            email_address=f"{uuid.uuid4().hex[:8]}@example.test",
            secret="pw",
            imap_host="imap.example.test",
            smtp_host="smtp.example.test",
        )
        await svc.sync_account(
            s,
            org_id=org,
            actor_id=user,
            account_id=acc.id,
            connector=FakeConnector([_fetched(subject)]),
        )
        return (
            await s.execute(select(EmailMessage.id).where(EmailMessage.subject == subject))
        ).scalar_one()


def _derive(kind: str) -> Callable[..., Awaitable[uuid.UUID]]:
    return svc.email_to_note if kind == "note" else svc.email_to_task


async def _call(kind: str, org: uuid.UUID, user: uuid.UUID, mid: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return await _derive(kind)(s, org_id=org, actor_id=user, message_id=mid)


async def _link(org: uuid.UUID, user: uuid.UUID, mid: uuid.UUID, kind: str) -> uuid.UUID | None:
    col = EmailMessage.linked_note_id if kind == "note" else EmailMessage.linked_task_id
    async with tenant_session(str(org), str(user)) as s:
        return (await s.execute(select(col).where(EmailMessage.id == mid))).scalar_one()


async def _count(org: uuid.UUID, user: uuid.UUID, kind: str, title: str) -> int:
    model = Note if kind == "note" else Task
    async with tenant_session(str(org), str(user)) as s:
        return int(
            (
                await s.execute(select(func.count()).select_from(model).where(model.title == title))
            ).scalar_one()
        )


def _subject() -> str:
    return f"Contract {uuid.uuid4().hex[:8]}"


@pytest.mark.parametrize("kind", KINDS)
async def test_a_repeated_call_answers_with_the_first_target(kind: str) -> None:
    org, user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)

    first = await _call(kind, org, user, mid)
    second = await _call(kind, org, user, mid)

    assert second == first
    assert await _link(org, user, mid, kind) == first
    assert await _count(org, user, kind, subject) == 1


@pytest.mark.parametrize("kind", KINDS)
async def test_a_concurrent_call_waits_and_is_answered_with_the_winner(kind: str) -> None:
    org, user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)

    async with tenant_session(str(org), str(user)) as s:
        winner = await _derive(kind)(s, org_id=org, actor_id=user, message_id=mid)
        # The second caller starts while the first transaction is still
        # open: it has to wait for it, not race it.
        loser = asyncio.create_task(_call(kind, org, user, mid))
        await asyncio.sleep(0.5)
        assert not loser.done(), "the second call did not wait for the first"
    assert await loser == winner
    assert await _link(org, user, mid, kind) == winner
    assert await _count(org, user, kind, subject) == 1


@pytest.mark.parametrize("kind", KINDS)
async def test_a_failure_after_the_call_leaves_nothing_and_the_retry_creates_one(
    kind: str,
) -> None:
    org, user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)

    class _Boom(Exception):
        pass

    with pytest.raises(_Boom):
        async with tenant_session(str(org), str(user)) as s:
            await _derive(kind)(s, org_id=org, actor_id=user, message_id=mid)
            raise _Boom

    assert await _link(org, user, mid, kind) is None
    assert await _count(org, user, kind, subject) == 0
    created = await _call(kind, org, user, mid)
    assert await _link(org, user, mid, kind) == created
    assert await _count(org, user, kind, subject) == 1


@pytest.mark.parametrize("kind", KINDS)
async def test_a_trashed_target_is_refused_and_a_restored_one_answered(kind: str) -> None:
    org, user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)
    first = await _call(kind, org, user, mid)

    async with tenant_session(str(org), str(user)) as s:
        if kind == "note":
            v = (await s.execute(select(Note.version).where(Note.id == first))).scalar_one()
            await notes_svc.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=first, expected_version=int(v)
            )
        else:
            v = (await s.execute(select(Task.version).where(Task.id == first))).scalar_one()
            await tasks_svc.soft_delete_task(
                s, org_id=org, actor_id=user, task_id=first, expected_version=int(v)
            )

    with pytest.raises(ConflictError) as exc:
        await _call(kind, org, user, mid)
    expected = (
        MessageCode.EMAIL_NOTE_IN_TRASH if kind == "note" else MessageCode.EMAIL_TASK_IN_TRASH
    )
    assert exc.value.code == expected
    assert await _count(org, user, kind, subject) == 1

    async with tenant_session(str(org), str(user)) as s:
        if kind == "note":
            v = (await s.execute(select(Note.version).where(Note.id == first))).scalar_one()
            await notes_svc.restore_note(
                s, org_id=org, actor_id=user, note_id=first, expected_version=int(v)
            )
        else:
            v = (await s.execute(select(Task.version).where(Task.id == first))).scalar_one()
            await tasks_svc.restore_task(
                s, org_id=org, actor_id=user, task_id=first, expected_version=int(v)
            )
    assert await _call(kind, org, user, mid) == first


@pytest.mark.parametrize("kind", KINDS)
async def test_a_purged_target_frees_the_email_for_a_new_one(kind: str) -> None:
    org, user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)
    first = await _call(kind, org, user, mid)

    # The bin's purge is a hard DELETE; the back-link's ON DELETE SET NULL
    # is what tells a later call that nothing is left to answer with.
    async with tenant_session(str(org), str(user)) as s:
        model = Note if kind == "note" else Task
        gone = await s.execute(delete(model).where(model.id == first))
        assert gone.rowcount == 1
    assert await _link(org, user, mid, kind) is None

    again = await _call(kind, org, user, mid)
    assert again != first
    assert await _link(org, user, mid, kind) == again


@pytest.mark.parametrize("kind", KINDS)
async def test_another_workspace_neither_sees_the_email_nor_its_target(kind: str) -> None:
    org, user = await _workspace()
    other_org, other_user = await _workspace()
    subject = _subject()
    mid = await _message(org, user, subject)
    first = await _call(kind, org, user, mid)

    with pytest.raises(NotFoundError):
        await _call(kind, other_org, other_user, mid)
    assert await _count(other_org, other_user, kind, subject) == 0
    assert await _link(org, user, mid, kind) == first


@pytest.mark.parametrize("kind", KINDS)
async def test_the_database_refuses_to_move_a_link_to_another_target(kind: str) -> None:
    """The trigger, reached without the service: a path written later that
    skips the lock still cannot repoint the email. Clearing a link (the
    purge's SET NULL) and setting one on a free email stay allowed."""
    org, user = await _workspace()
    mid = await _message(org, user, _subject())
    first = await _call(kind, org, user, mid)
    other = await _call(kind, org, user, await _message(org, user, _subject()))
    col = "linked_note_id" if kind == "note" else "linked_task_id"

    with pytest.raises(DBAPIError, match="email_messages"):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(update(EmailMessage).where(EmailMessage.id == mid).values({col: other}))
    assert await _link(org, user, mid, kind) == first

    async with tenant_session(str(org), str(user)) as s:
        await s.execute(update(EmailMessage).where(EmailMessage.id == mid).values({col: None}))
        await s.execute(update(EmailMessage).where(EmailMessage.id == mid).values({col: first}))
        # Writing the same value is not a move.
        await s.execute(
            update(EmailMessage)
            .where(EmailMessage.id == mid)
            .values({col: getattr(EmailMessage, col)})
        )
    assert await _link(org, user, mid, kind) == first


async def _tags_of(org: uuid.UUID, user: uuid.UUID, kind: str, target: uuid.UUID) -> set[uuid.UUID]:
    q = (
        select(NoteTag.tag_id).where(NoteTag.note_id == target)
        if kind == "note"
        else select(TaskTag.tag_id).where(TaskTag.task_id == target)
    )
    async with tenant_session(str(org), str(user)) as s:
        return set((await s.execute(q)).scalars())


@pytest.mark.parametrize("kind", KINDS)
async def test_a_repeat_applies_its_tags_and_refuses_to_move_the_target(kind: str) -> None:
    """A repeat used to answer with the first target and drop what it asked
    for. Its free-form tags (and a task's assignees) are now applied to that
    target, idempotently; a project the target does not carry is refused
    with the target's id instead of moving it, and moves nothing."""
    org, user = await _workspace()
    mid = await _message(org, user, _subject())
    first = await _call(kind, org, user, mid)
    async with tenant_session(str(org), str(user)) as s:
        late = (
            await taxonomy.create_tag(
                s,
                org_id=org,
                actor_id=user,
                kind=TagKind.generic,
                name=f"late {uuid.uuid4().hex[:6]}",
            )
        ).id
        elsewhere = (
            await taxonomy.create_project(
                s, org_id=org, actor_id=user, name=f"Elsewhere {uuid.uuid4().hex[:6]}"
            )
        ).id
    before = await _tags_of(org, user, kind, first)

    extra: dict[str, object] = {} if kind == "note" else {"assignee_ids": [user]}
    for _ in range(2):  # the second pass is a retry: same answer, nothing more
        async with tenant_session(str(org), str(user)) as s:
            again = await _derive(kind)(
                s, org_id=org, actor_id=user, message_id=mid, tag_ids=[late], **extra
            )
        assert again == first
        assert await _tags_of(org, user, kind, first) == before | {late}
    if kind == "task":
        async with tenant_session(str(org), str(user)) as s:
            people = (
                (
                    await s.execute(
                        select(TaskCollaborator.user_id).where(TaskCollaborator.task_id == first)
                    )
                )
                .scalars()
                .all()
            )
        assert list(people) == [user]

    code = MessageCode.EMAIL_NOTE_EXISTS if kind == "note" else MessageCode.EMAIL_TASK_EXISTS
    with pytest.raises(ConflictError) as refused:
        async with tenant_session(str(org), str(user)) as s:
            await _derive(kind)(s, org_id=org, actor_id=user, message_id=mid, tag_ids=[elsewhere])
    assert refused.value.code is code
    assert refused.value.params[f"{kind}_id"] == str(first)
    assert refused.value.params["tag_ids"] == [str(elsewhere)]
    assert await _tags_of(org, user, kind, first) == before | {late}


async def test_the_database_moves_a_note_link_only_to_what_supersedes_a_trashed_note() -> None:
    """The one move the trigger admits is the merge's: from a note in the
    trash to the note that supersedes it. Either half alone is refused, so
    a ``supersedes`` link written by hand onto a live note, or a trashed
    note nobody superseded, cannot carry the email elsewhere."""
    org, user = await _workspace()
    mid = await _message(org, user, _subject())
    first = await _call("note", org, user, mid)
    other = await _call("note", org, user, await _message(org, user, _subject()))
    third = await _call("note", org, user, await _message(org, user, _subject()))

    async def _move() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                update(EmailMessage).where(EmailMessage.id == mid).values(linked_note_id=other)
            )

    async with tenant_session(str(org), str(user)) as s:
        s.add(
            NoteNoteLink(org_id=org, parent_note_id=other, child_note_id=first, kind="supersedes")
        )
    with pytest.raises(DBAPIError, match="email_messages"):
        await _move()
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(delete(NoteNoteLink).where(NoteNoteLink.child_note_id == first))
        await s.execute(update(Note).where(Note.id == first).values(deleted_at=func.now()))
        # A link of another kind between the same two notes is not a merge,
        # and neither is a third note superseding the trashed one.
        s.add(
            NoteNoteLink(org_id=org, parent_note_id=other, child_note_id=first, kind="contradicts")
        )
        s.add(
            NoteNoteLink(org_id=org, parent_note_id=third, child_note_id=first, kind="supersedes")
        )
    with pytest.raises(DBAPIError, match="email_messages"):
        await _move()
    assert await _link(org, user, mid, "note") == first

    async with tenant_session(str(org), str(user)) as s:
        s.add(
            NoteNoteLink(org_id=org, parent_note_id=other, child_note_id=first, kind="supersedes")
        )
    await _move()
    assert await _link(org, user, mid, "note") == other


def _migration() -> ModuleType:
    versions = Path(__file__).resolve().parents[1] / "migrations" / "versions"
    path = next(versions.glob("*_one_derivation_per_source.py"))
    spec = importlib.util.spec_from_file_location("one_derivation", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


async def _bare_note(s: AsyncSession, org: uuid.UUID, user: uuid.UUID, text: str) -> uuid.UUID:
    note = await notes_svc.create_note(
        s, org_id=org, actor_id=user, kind=NoteKind.text, title=text, text=text
    )
    return note.id


async def test_the_migration_follows_the_merges_made_before_it() -> None:
    """Observed failing on 2026-12-21, when the revision moved no link: an
    email merged before it kept answering "in the trash" with an empty note."""
    follow = _migration().FOLLOW_MERGES
    org, user = await _workspace()
    twice, split, kept, own = [await _message(org, user, _subject()) for _ in range(4)]
    source = {m: await _call("note", org, user, m) for m in (twice, split, kept, own)}
    async with tenant_session(str(org), str(user)) as s:
        first, last, wrong, right, other = [
            await _bare_note(s, org, user, f"n{i}") for i in range(5)
        ]
        for a, b in (
            (source[twice], first),
            (first, last),
            (source[split], right),
            (source[own], other),
        ):
            await note_parts_svc.merge_notes(
                s, org_id=org, actor_id=user, source_note_id=a, target_note_id=b
            )
        # The race: a second target superseded the source, later, with no text.
        s.add(
            NoteNoteLink(
                org_id=org, parent_note_id=wrong, child_note_id=source[split], kind="supersedes"
            )
        )
        # A superseded note in the trash that still holds its text is not a merge.
        s.add(
            NoteNoteLink(
                org_id=org, parent_note_id=wrong, child_note_id=source[kept], kind="supersedes"
            )
        )
        await notes_svc.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=source[kept], expected_version=1
        )
    disable, enable = (
        f"ALTER TABLE email_messages {w} TRIGGER USER" for w in ("DISABLE", "ENABLE")
    )
    back = "UPDATE email_messages SET linked_note_id = :n WHERE id = :m"
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            # As a merge before the revision left them: on the emptied source.
            conn.execute(sa.text(disable))
            for m in (twice, split):
                conn.execute(sa.text(back), {"n": source[m], "m": m})
            conn.execute(sa.text(follow))
            conn.execute(sa.text(follow))  # the second finds nothing to do
            conn.execute(sa.text(enable))
    finally:
        engine.dispose()
    got = {m: await _link(org, user, m, "note") for m in (twice, split, kept, own)}
    assert got == {twice: last, split: right, kept: source[kept], own: other}


async def test_two_concurrent_promotions_of_a_note_make_one_task() -> None:
    """The same defect found by the inventory, in ``promote_note_to_task``:
    a repeated promotion was refused only once the first had committed, so
    two concurrent ones each made a task and a ``promoted_from`` link. The
    second now waits for the first and gets the refusal a later call gets."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="seed", text="grow me"
        )
        nid = note.id

    async def _promote() -> uuid.UUID:
        async with tenant_session(str(org), str(user)) as s:
            task, _ = await note_links.promote_note_to_task(
                s, org_id=org, actor_id=user, note_id=nid
            )
            return task.id

    async with tenant_session(str(org), str(user)) as s:
        await note_links.promote_note_to_task(s, org_id=org, actor_id=user, note_id=nid)
        loser = asyncio.create_task(_promote())
        await asyncio.sleep(0.5)
    with pytest.raises(DomainError) as exc:
        await loser
    assert exc.value.code == MessageCode.NOTE_PROMOTED_READONLY
    async with tenant_session(str(org), str(user)) as s:
        links = (
            await s.execute(
                select(func.count())
                .select_from(NoteTaskLink)
                .where(NoteTaskLink.note_id == nid, NoteTaskLink.kind == "promoted_from")
            )
        ).scalar_one()
    assert links == 1


async def test_the_database_holds_one_promotion_per_note() -> None:
    """The partial unique index (migration 0116), reached without the
    service: a second ``promoted_from`` link of one note is refused."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="seed", text="grow me"
        )
        nid = note.id
        await note_links.promote_note_to_task(s, org_id=org, actor_id=user, note_id=nid)
    with pytest.raises(IntegrityError, match="uq_note_task_link_one_promotion"):
        async with tenant_session(str(org), str(user)) as s:
            other = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="second")
            s.add(NoteTaskLink(org_id=org, note_id=nid, task_id=other.id, kind="promoted_from"))
            await s.flush()


@pytest.mark.parametrize("merged_before", [True, False])
async def test_a_source_in_the_trash_is_not_answered_as_merged_elsewhere(
    merged_before: bool,
) -> None:
    """Observed failing on 2026-12-21: a merge of a trashed source into any
    note answered with that note, as if its text were there."""
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        source, first, second = [await _bare_note(s, org, user, f"n{i}") for i in range(3)]
        if merged_before:
            for _ in range(2):  # the repeat into the same target is answered
                got = await note_parts_svc.merge_notes(
                    s, org_id=org, actor_id=user, source_note_id=source, target_note_id=first
                )
                assert got.id == first
        else:
            await notes_svc.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=source, expected_version=1
            )
        with pytest.raises(NotFoundError):
            await note_parts_svc.merge_notes(
                s, org_id=org, actor_id=user, source_note_id=source, target_note_id=second
            )


@pytest.mark.parametrize("repeat", [False, True])
@pytest.mark.parametrize("elsewhere", [False, True])
async def test_an_assignee_who_is_not_a_member_is_refused(repeat: bool, elsewhere: bool) -> None:
    """The first call answered with a database error or, for a member of
    another workspace, assigned them; the repeat dropped both in silence."""
    org, user = await _workspace()
    stranger = (await _workspace())[1] if elsewhere else uuid.uuid4()
    mid = await _message(org, user, _subject())
    if repeat:
        await _call("task", org, user, mid)
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(DomainError) as refused:
            await svc.email_to_task(
                s, org_id=org, actor_id=user, message_id=mid, assignee_ids=[user, stranger]
            )
    assert refused.value.code is MessageCode.TASK_ASSIGNEE_NOT_MEMBER
    assert refused.value.params["user_id"] == str(stranger)


async def test_a_repeat_refuses_a_tag_that_is_not_a_project_as_the_first_call_does() -> None:
    org, user = await _workspace()
    mid = await _message(org, user, _subject())
    async with tenant_session(str(org), str(user)) as s:
        tag = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="g"
        )
        generic = tag.id
    for _ in range(2):
        async with tenant_session(str(org), str(user)) as s:
            with pytest.raises(DomainError) as refused:
                await svc.email_to_task(
                    s, org_id=org, actor_id=user, message_id=mid, project_tag_id=generic
                )
        assert refused.value.code is MessageCode.TAG_KIND_MISMATCH
        await _call("task", org, user, mid)
