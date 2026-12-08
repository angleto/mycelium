"""A model that reads and writes in one request records what it read, and the
erasure follows the record (docs/adr/0106, ``note_derivation.ReadSet``).

The verifier's tests (``test_verify_ef7d062d_r2_attacks.py``) cover the four
writers as they were found: an agent run over a linked note, a Telegram reply
from ``get_note``, a note the assistant copied in the same turn, a draft over
an erased message's thread. These cover what the read set reaches besides:
a draft grounded in a note by the retrieval of its context, a later turn
written from an earlier reply, a note the assistant rewrote from another, an
erasure that commits while the model is reading, and a message listed again
under another provider id after its tombstone.

Each was seen failing against the services of c5392b4d (the read set and the
UIDVALIDITY dedupe taken out, the schema of this revision kept): the marker
was still in ``email_responder_jobs.draft_reply``, ``telegram_conversations``
and ``telegram_assistant_jobs``, ``note_part`` and ``entity_revision``, or
``email_messages``.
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
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.email_connector import FetchedMessage
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.email import EmailMessage, EmailProvider, EmailResponderJob
from mycelium_core.models.note import Note
from mycelium_core.models.telegram import TelegramAssistantJob, TelegramConversation
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import email_responder, note_erasure
from mycelium_core.services import memory as memory_svc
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
        self, org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, erase: uuid.UUID, marker: str
    ) -> None:
        self._org, self._user, self._m = org, user, marker
        self._read, self._erase = read, erase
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
            text = json.dumps(
                {"tool": "create_note", "args": {"title": "x", "text": _found(messages, self._m)}}
            )
        else:
            text = json.dumps({"tool": "finish", "args": {"output": "saved"}})
        return LLMResult(text=text, tokens_in=1, tokens_out=1, model_id=self.model_id)


@pytest.mark.parametrize("through_a_host", [False, True], ids=["source", "host"])
async def test_an_erasure_while_the_model_reads_leaves_nothing_written(
    owner: sa.Engine,  # noqa: F811
    through_a_host: bool,
) -> None:
    """The erasure commits between the read and the write; the write holds
    what the turn read and finds the note gone, or, through a host that
    lost the merged parts it read, its text changed: the turn writes
    nothing. The erasure did not wait for the model: it ran inside its call.
    The host case is the hold's: the note survives, so no foreign key fails
    the write (seen passing with ``reads.hold`` taken out of ``create_note``
    for the source, failing for the host)."""
    org, user, src, target, m = await _source_and_target(through_a_host)
    reply = await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="save a recap",
        turn_key=uuid.uuid4().hex,
        provider=_ErasingLLM(org, user, target, src, m),  # type: ignore[arg-type]
    )
    assert reply == render(MessageCode.TELEGRAM_ASSISTANT_ERROR)
    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        titles = (await s.execute(select(Note.title).where(Note.org_id == org))).scalars().all()
        assert "x" not in titles
