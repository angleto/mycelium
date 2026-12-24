"""A model that reads and writes in one request records what it read
(``note_derivation.ReadSet``, docs/adr/0106).

An erasure that commits while the model is reading, for every tool that
writes: the write is refused. A task the assistant only reprioritised records
nothing. And a message listed again under another provider id after its
tombstone, which stays erased. What the erasure then does with each kind of
output is in ``test_note_erasure_rule``, which uses the helpers here."""

from __future__ import annotations

import datetime as dt
import json
import uuid
from collections.abc import Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import func, select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _source,
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_attacks import _Mailbox  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _found,
)

from mycelium_core.ai_providers import LLMResult
from mycelium_core.db import tenant_session
from mycelium_core.email_connector import FetchedMessage
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.email import EmailMessage, EmailProvider
from mycelium_core.models.note import Note
from mycelium_core.models.task import Task
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import note_erasure
from mycelium_core.services import tasks as tasks_svc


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


class _ErasingLLM:
    """Reads ``read``, then, while "thinking" about the write, has the person
    erase it from another session, then asks to write from what it read."""

    model_id = "erasing-llm"

    def __init__(
        self,
        org: uuid.UUID,
        user: uuid.UUID,
        read: uuid.UUID,
        marker: str,
        write: tuple[str, dict[str, str]] = ("create_note", {"title": "x", "text": ""}),
    ) -> None:
        self._org, self._user, self._m = org, user, marker
        self._read = read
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
                    s, org_id=self._org, actor_id=self._user, note_id=self._read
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
async def test_an_erasure_while_the_model_reads_leaves_nothing_written(
    owner: sa.Engine,  # noqa: F811
    tool: str,
) -> None:
    """The erasure commits between the read and the write; the write holds
    what the turn read and finds the note gone: the turn writes nothing. The
    erasure did not wait for the model: it ran inside its call. Every tool
    that writes."""
    org, user, src, m = await _source()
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
        provider=_ErasingLLM(org, user, src, m, write),  # type: ignore[arg-type]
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
    assert res.kept == ()
    assert (await _task(org, user, task.id)).title == "call the clinic"
