"""A model that reads and writes in one request records what it read, and the
erasure follows the record (docs/adr/0106, ``note_derivation.ReadSet``).

The verifier's tests (``test_verify_ef7d062d_r2_attacks.py``) cover the four
writers as they were found: an agent run over a linked note, a Telegram reply
from ``get_note``, a note the assistant copied in the same turn, a draft over
an erased message's thread. These cover what the read set reaches besides:
a draft grounded in a note by the retrieval of its context, a later turn
written from an earlier reply, a note the assistant rewrote from another, an
erasure that commits while the model is reading (for every tool that
writes), a message listed again under another provider id after its
tombstone, and the tasks and task comments the assistant writes: created,
rewritten (also when a person edited the task since), only reprioritised,
read again by a later turn, and copied on by the workspace (a recurring
task's next occurrence, a reminder, a webhook delivery, a coordination
offer, claim, decline or handoff and the handoff's message).

The cases before the tasks were seen failing against the services of
c5392b4d (the read set and the UIDVALIDITY dedupe taken out, the schema of
this revision kept): the marker was still in
``email_responder_jobs.draft_reply``, ``telegram_conversations`` and
``telegram_assistant_jobs``, ``note_part`` and ``entity_revision``, or
``email_messages``. The task cases were seen failing with each record, hold
and deletion they rely on taken out one at a time: the marker was still in
``tasks``, ``comments``, ``entity_revision``, ``activity_log``,
``memory_blobs``, ``notifications``, ``task_handoffs`` or
``webhook_deliveries``, a turn wrote past an erasure, or the erasure missed
a note or a task.
"""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import delete, func, select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _source_and_target,
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_attacks import _Mailbox  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _FakeTg,
    _found,
)

from mycelium_core.ai_providers import LLMResult, set_llm_override
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.email_connector import FetchedMessage
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.email import EmailMessage, EmailProvider, EmailResponderJob
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.note import Note
from mycelium_core.models.notification import Notification, NotificationChannelKind
from mycelium_core.models.task import Task
from mycelium_core.models.task_handoff import TaskHandoff
from mycelium_core.models.telegram import TelegramAssistantJob, TelegramConversation
from mycelium_core.models.webhook import WebhookDelivery
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import coordination as coord
from mycelium_core.services import dependencies as deps_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import email_responder, note_erasure
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notifications as notifications_svc
from mycelium_core.services import recurrence as recurrence_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import webhooks as webhooks_svc
from mycelium_core.services import workflow as wf_svc
from mycelium_core.services.auth import signup
from mycelium_core.telegram_client import set_telegram_api_override


def _message(thread: str | None, body: str, *, provider_id: str, header: str) -> FetchedMessage:
    return FetchedMessage(
        provider_message_id=provider_id,
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        thread_id=thread,
        message_id=header,
        subject="Contract",
        body_text=body,
    )


async def _account(s: object, org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    acc = await email_svc.create_account(
        s,  # type: ignore[arg-type]
        org_id=org,
        actor_id=user,
        provider=EmailProvider.imap_generic,
        email_address="me@example.test",
        secret="pw",
        imap_host="imap.example.test",
        smtp_host="smtp.example.test",
    )
    return acc.id


async def test_a_draft_grounded_in_a_note_by_retrieval_goes_with_the_note(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The draft's prompt carries the text of the memory blobs retrieved for
    context (``email_responder.generate_draft``). A blob written from a note
    enters with what it was written from, so the draft records the note and
    goes when the note is erased, though no message of its thread was."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"Background: Paolo's diagnosis {m}",
            operation_id=f"ctx:{uuid.uuid4().hex}",
            namespace="email",
            sources=[("note", str(note.id))],
            channel_key="email",
        )
        acc = await _account(s, org, user)
        incoming = _message(
            None, "any news?", provider_id=f"p-{uuid.uuid4().hex}", header="<a@example.test>"
        )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([incoming])
        )
        await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=acc)
        job = (await s.execute(select(EmailResponderJob))).scalar_one()
        await email_responder.claim_pending(s, limit=10)
        status = await email_responder.draft_job(
            s,
            org_id=org,
            actor_id=user,
            job_id=job.id,
            provider=_EchoLLM(lambda ms: f"About it: {_found(ms, m)}"),  # type: ignore[arg-type]
        )
        assert status == "drafted"
        assert m in (job.draft_reply or ""), "the retrieval did not reach the note"
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert res.email_draft_ids == (job.id,)
    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        kept = (
            await s.execute(select(EmailResponderJob).where(EmailResponderJob.id == job.id))
        ).scalar_one()
        # A tombstone: the message it answered is not drafted again.
        assert (kept.status, kept.draft_reply) == ("erased", None)
        await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=acc)
        jobs = (await s.execute(select(func.count()).select_from(EmailResponderJob))).scalar_one()
        assert jobs == 1


async def test_a_message_listed_again_under_another_provider_id_stays_erased(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The tombstone empties the Message-ID header; an IMAP mailbox whose
    UIDVALIDITY was reset lists the same message under a new provider id.
    The tombstone keeps the header's SHA-256, and the sync stores nothing."""
    org, user = await _org()
    m = _marker()
    header = f"<{uuid.uuid4().hex}@example.test>"
    async with tenant_session(str(org), str(user)) as s:
        acc = await _account(s, org, user)
        first = _message(None, f"Paolo's health data {m}", provider_id="1:7", header=header)
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([first])
        )
        (msg,) = await email_svc.list_messages(s, org_id=org)
        note_id = await email_svc.email_to_note(s, org_id=org, actor_id=user, message_id=msg.id)
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    async with tenant_session(str(org), str(user)) as s:
        again = _message(None, f"Paolo's health data {m}", provider_id="2:7", header=f" {header}")
        res = await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([again])
        )
        rows = (await s.execute(select(func.count()).select_from(EmailMessage))).scalar_one()
    assert (res.created, rows) == (0, 1)
    assert _where(owner, m) == []


def _tg_job(s: object, org: uuid.UUID, user: uuid.UUID, chat_id: int, text: str) -> object:
    return assistant_svc.enqueue_turn(
        s,  # type: ignore[arg-type]
        org_id=org,
        user_id=user,
        chat_id=chat_id,
        update_id=uuid.uuid4().int & 0x7FFFFFFF,
        text=text,
    )


async def test_a_later_turn_written_from_an_earlier_reply_goes_too(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The second turn of a conversation reads the first turn's reply as
    context: it is written from what that reply was written from. The
    erasure of the note the first turn read removes both exchanges, and a
    third turn in the same chat no longer sees them."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    chat_id = uuid.uuid4().int & 0x7FFFFFFF
    async with admin_session() as s:
        await s.execute(delete(TelegramAssistantJob))
        await s.execute(delete(TelegramConversation))
        await _tg_job(s, org, user, chat_id, "what did the doctor say?")
    calls = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(note.id)}})
        return json.dumps({"tool": "finish", "args": {"output": f"again: {_found(msgs, m)}"}})

    fake = _FakeTg()
    set_llm_override(lambda: _EchoLLM(answer))
    set_telegram_api_override(lambda: fake)
    try:
        assert await assistant_svc.process_pending_jobs(limit=10) == 1
        async with admin_session() as s:
            await _tg_job(s, org, user, chat_id, "repeat it")
        assert await assistant_svc.process_pending_jobs(limit=10) == 1
        assert sum(m in t for _, t in fake.sent) == 2
        async with _person(org, user) as s:
            res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
        assert len(res.assistant_reply_ids) == 2
        assert _where(owner, m) == []
        async with admin_session() as s:
            await _tg_job(s, org, user, chat_id, "and now?")
        seen: list[str] = []

        def last(msgs: Sequence[tuple[str, str]]) -> str:
            seen.extend(t for _, t in msgs)
            return json.dumps({"tool": "finish", "args": {"output": "nothing"}})

        set_llm_override(lambda: _EchoLLM(last))
        assert await assistant_svc.process_pending_jobs(limit=10) == 1
    finally:
        set_llm_override(None)
        set_telegram_api_override(None)
    assert seen == ["and now?"]


async def test_a_note_the_assistant_rewrote_from_another_goes_with_it(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """``update_note`` writes into a note of the person's what the model read
    in another: the rewritten note is derived from the one it read, and the
    erasure of that one takes it."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        source = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
        target = await _note(s, org, user, "diary", "nothing yet")
    calls = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(source.id)}})
        if calls["n"] == 2:
            return json.dumps(
                {"tool": "update_note", "args": {"id": str(target.id), "text": _found(msgs, m)}}
            )
        return json.dumps({"tool": "finish", "args": {"output": "done"}})

    reply = await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="copy the visit into my diary",
        turn_key=uuid.uuid4().hex,
        provider=_EchoLLM(answer),  # type: ignore[arg-type]
    )
    assert reply == "done"
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=source.id)
    assert target.id in res.note_ids
    assert _where(owner, m) == []


class _ErasingLLM:
    """Reads ``read``, then, while "thinking" about the write, has the person
    erase ``erase`` from another session, then asks to write from what it
    read."""

    model_id = "erasing-llm"

    def __init__(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        read: uuid.UUID,
        erase: uuid.UUID,
        marker: str,
        write: tuple[str, dict[str, str]] = ("create_note", {"title": "x", "text": ""}),
    ) -> None:
        self._org, self._user, self._m = org, user, marker
        self._read, self._erase = read, erase
        self._write = write
        self._n = 0

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        self._n += 1
        if self._n == 1:
            text = json.dumps({"tool": "get_note", "args": {"id": str(self._read)}})
        elif self._n == 2:
            async with _person(self._org, self._user) as s:
                await note_erasure.gdpr_erase_note(
                    s, org_id=self._org, actor_id=self._user, note_id=self._erase
                )
            tool, args = self._write
            # The one empty argument is the text the model writes from the note.
            found = _found(messages, self._m)
            text = json.dumps({"tool": tool, "args": {k: v or found for k, v in args.items()}})
        else:
            text = json.dumps({"tool": "finish", "args": {"output": "saved"}})
        return LLMResult(text=text, tokens_in=1, tokens_out=1, model_id=self.model_id)


_WRITES = ["create_note", "create_task", "update_task", "add_task_comment"]


@pytest.mark.parametrize("tool", _WRITES)
@pytest.mark.parametrize("through_a_host", [False, True], ids=["source", "host"])
async def test_an_erasure_while_the_model_reads_leaves_nothing_written(
    owner: sa.Engine,  # noqa: F811
    through_a_host: bool,
    tool: str,
) -> None:
    """The erasure commits between the read and the write; the write holds
    what the turn read and finds the note gone, or, through a host that
    lost the merged parts it read, its text changed: the turn writes
    nothing. The erasure did not wait for the model: it ran inside its call.
    The host case is the hold's: the note survives, so no foreign key fails
    the write (seen passing with ``reads.hold`` taken out of ``create_note``
    for the source, failing for the host). Every tool that writes."""
    org, user, src, target, m = await _source_and_target(through_a_host)
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call the clinic")
    write = {
        "create_note": ("create_note", {"title": "x", "text": ""}),
        "create_task": ("create_task", {"title": "x", "description": ""}),
        "update_task": ("update_task", {"id": str(task.id), "description": ""}),
        "add_task_comment": ("add_task_comment", {"id": str(task.id), "body": ""}),
    }[tool]
    reply = await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="save a recap",
        turn_key=uuid.uuid4().hex,
        provider=_ErasingLLM(org, user, target, src, m, write),  # type: ignore[arg-type]
    )
    assert reply == render(MessageCode.TELEGRAM_ASSISTANT_ERROR)
    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        titles = (await s.execute(select(Note.title).where(Note.org_id == org))).scalars().all()
        assert "x" not in titles
        assert (await s.execute(select(Task.id).where(Task.title == "x"))).first() is None


# --- tasks and task comments the assistant writes ---------------------------


def _scripted(*steps: object) -> _EchoLLM:
    """A model that takes ``steps`` in order, each a callable of the messages
    so far returning ``(tool, args)``; then finishes."""
    calls = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        calls["n"] += 1
        if calls["n"] <= len(steps):
            tool, args = steps[calls["n"] - 1](msgs)  # type: ignore[operator]
            return json.dumps({"tool": tool, "args": args})
        return json.dumps({"tool": "finish", "args": {"output": "done"}})

    return _EchoLLM(answer)


async def _turn(org: uuid.UUID, user: uuid.UUID, model: _EchoLLM) -> str:
    return await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="do it",
        turn_key=uuid.uuid4().hex,
        provider=model,  # type: ignore[arg-type]
    )


async def _task(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> Task:
    async with tenant_session(str(org), str(user)) as s:
        return await tasks_svc.get_task(s, org_id=org, task_id=task_id)


async def test_a_task_the_assistant_created_from_a_note_becomes_a_tombstone(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """``create_task`` from a note read in the same turn: the task records
    the note. The erasure keeps the task, for what depends on it, with no
    title, no description and no revisions, redacts its log rows, and
    erases a memory written from the task's text."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda ms: ("create_task", {"title": f"Call about {m}", "description": _found(ms, m)}),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        task_id = (
            await s.execute(
                select(Task.id).where(Task.org_id == org, Task.title == f"Call about {m}")
            )
        ).scalar_one()
        # A memory someone wrote from the task, citing it: it goes with it.
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"Next step: Call about {m}",
            operation_id=f"from-task:{uuid.uuid4().hex}",
            sources=[("task", str(task_id))],
        )
    assert _where(owner, m) != [], "the turn wrote nothing from the note"
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert res.task_ids == (task_id,)
    assert _where(owner, m) == []
    task = await _task(org, user, res.task_ids[0])
    assert (task.title, task.description) == ("", None)


async def test_a_task_the_assistant_rewrote_from_a_note_loses_its_text_even_if_edited_since(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """``update_task`` writes into a person's task what the model read in a
    note, and the person edits the task afterwards. As for a note, nothing
    tells whether that edit removed what the model wrote: the erasure empties
    the task's text whole (docs/adr/0106)."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call the clinic")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda ms: ("update_task", {"id": str(task.id), "description": _found(ms, m)}),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        current = await tasks_svc.get_task(s, org_id=org, task_id=task.id)
        await tasks_svc.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task.id,
            expected_version=current.version,
            values={"title": "call the clinic today"},
        )
    assert _where(owner, m) != [], "the turn wrote nothing from the note"
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert res.task_ids == (task.id,)
    assert _where(owner, m) == []
    after = await _task(org, user, task.id)
    assert (after.title, after.description) == ("", None)


async def test_a_task_the_assistant_only_reprioritised_keeps_its_text(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A priority carries no text of the note: the update records nothing,
    and the erasure leaves the person's task as it was."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call the clinic")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda _: ("update_task", {"id": str(task.id), "priority": 1}),
        ),
    )
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert res.task_ids == ()
    assert (await _task(org, user, task.id)).title == "call the clinic"


async def test_a_comment_the_assistant_wrote_from_a_note_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """``add_task_comment`` from a note read in the same turn: the comment
    goes with the note, and its revisions with it; the task, which the
    model did not write, keeps its text."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call the clinic")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda ms: ("add_task_comment", {"id": str(task.id), "body": _found(ms, m)}),
        ),
    )
    assert _where(owner, m) != [], "the turn wrote nothing from the note"
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert len(res.comment_ids) == 1
    assert res.task_ids == ()
    assert _where(owner, m) == []
    assert (await _task(org, user, task.id)).title == "call the clinic"


async def test_a_note_written_from_a_task_written_from_a_note_goes_too(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A later turn reads, with ``get_task``, a task the assistant wrote from
    a note, and writes a note from it: what the task was written from
    entered that turn too, and the erasure of the first note reaches the
    second."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda ms: ("create_task", {"title": "follow up", "description": _found(ms, m)}),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        task_id = (
            await s.execute(select(Task.id).where(Task.org_id == org, Task.title == "follow up"))
        ).scalar_one()
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_task", {"id": str(task_id)}),
            lambda ms: ("create_note", {"title": "copy", "text": _found(ms, m)}),
        ),
    )
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert len(res.note_ids) == 2
    assert _where(owner, m) == []


async def test_what_the_workspace_made_of_such_a_task_goes_with_it(
    owner: sa.Engine,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A task the assistant created from a note is copied on by the
    workspace: the next occurrence of a recurring task copies its text, a
    reminder quotes its title, a workspace webhook delivery carries its
    title (and the note's). The occurrence inherits the record and becomes a
    tombstone too; the reminder and the deliveries go."""
    monkeypatch.setattr(get_settings(), "webhooks_enabled", True)
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        await webhooks_svc.create_endpoint(
            s,
            org_id=org,
            actor_id=user,
            issuer_profile_id=None,
            scope=webhooks_svc.SCOPE_WORKSPACE,
            name="automation",
            url="https://1.1.1.1/hook",
            event_types=None,
            project_tag_ids=None,
        )
        note = await _note(s, org, user, f"visit {m}", f"Paolo's diagnosis {m}")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda _: ("create_task", {"title": f"Call about {m}"}),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        task = (
            await s.execute(select(Task).where(Task.org_id == org, Task.title == f"Call about {m}"))
        ).scalar_one()
        task.recurrence = {"kind": "weekly"}
        task.due_date = dt.datetime(2026, 12, 7, 18, tzinfo=dt.UTC)
        await s.flush()
        spawned = await recurrence_svc.maybe_spawn_next(s, org_id=org, actor_id=user, task=task)
        assert spawned is not None
        spawned_id = spawned.id
        await notifications_svc.enqueue(
            s,
            org_id=org,
            actor_id=user,
            user_id=user,
            channel=NotificationChannelKind.email,
            kind="reminder",
            title=f"Reminder: {task.title}",
            body="due",
            task_id=task.id,
        )
        assert (
            await s.execute(select(func.count()).select_from(WebhookDelivery))
        ).scalar_one() >= 2
    assert _where(owner, m) != []
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert set(res.task_ids) == {task.id, spawned_id}
    assert _where(owner, m) == []


async def _member(org: uuid.UUID, owner_id: uuid.UUID) -> uuid.UUID:
    async with admin_session() as s:
        m = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ERASE-MEMBER",
        )
    async with tenant_session(str(org), str(owner_id)) as s:
        s.add(Membership(org_id=org, user_id=m.user_id, role=Role.member))
        await s.flush()
    return m.user_id


@pytest.mark.parametrize("kind", ["task_offer", "task_claimed", "task_declined", "task_handoff"])
async def test_a_coordination_notification_quoting_such_a_task_goes(
    owner: sa.Engine,  # noqa: F811
    kind: str,
) -> None:
    """The offer, claim, decline and handoff notifications quote the title
    of a task the assistant wrote from a note; a handoff's message quotes
    it too. The erasure makes the task a tombstone and deletes them by the
    task they name in ``subject_task_id``; the handoff stays, with no
    message."""
    org, user = await _org()
    member = await _member(org, user)
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda _: ("create_task", {"title": f"Call about {m}"}),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        task = (
            await s.execute(select(Task).where(Task.org_id == org, Task.title == f"Call about {m}"))
        ).scalar_one()
        task_id = task.id
        if kind == "task_handoff":
            succ = await tasks_svc.create_task(
                s, org_id=org, actor_id=user, title="next", assignee_ids=[member]
            )
            await deps_svc.add_dependency(
                s,
                org_id=org,
                actor_id=user,
                predecessor_id=task_id,
                successor_id=succ.id,
                type=DependencyType.FS,
                reason="the next starts from it",
            )
            states = {
                x.name: x.id
                for x in await wf_svc.get_states(s, (await wf_svc.get_default_workflow(s, org)).id)
            }
            v = await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=task.version,
                state_id=states["in_progress"],
            )
            await tasks_svc.set_state(
                s,
                org_id=org,
                actor_id=user,
                task_id=task_id,
                expected_version=v,
                state_id=states["done"],
            )
        else:
            await coord.offer_task(s, org_id=org, actor_id=user, task_id=task_id)
    if kind in ("task_claimed", "task_declined"):
        async with tenant_session(str(org), str(member)) as s:
            act = coord.claim_task if kind == "task_claimed" else coord.decline_task
            await act(s, org_id=org, actor_id=member, task_id=task_id)
    async with tenant_session(str(org), str(user)) as s:
        quoting = (
            await s.execute(
                select(Notification.subject_task_id).where(
                    Notification.org_id == org, Notification.kind == kind
                )
            )
        ).all()
    assert quoting and all(t == task_id for (t,) in quoting), quoting
    assert _where(owner, m) != []
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert res.task_ids == (task_id,)
    assert _where(owner, m) == []
    if kind == "task_handoff":
        async with tenant_session(str(org), str(user)) as s:
            ho = (
                await s.execute(
                    select(TaskHandoff).where(TaskHandoff.predecessor_task_id == task_id)
                )
            ).scalar_one()
            assert ho.message == ""
