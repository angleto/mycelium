"""Independent verification, second round, of task ef7d062d (docs/adr/0106)
on c5392b4d: generators that write text read from a note and that the
erasure does not reach.

ADR-0106 "Limits" declares out of scope text a model read in ONE request and
wrote in a LATER one. Each test here is a model that reads a note and writes
from it in the SAME request (an agent run, a Telegram assistant turn, an
email draft), written before the erasure, with no race involved: after the
erasure the erased words are still in the database. None of these writers
records a derivation or holds its sources, and the ADR does not name them.
"""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Sequence
from decimal import Decimal

import sqlalchemy as sa
from sqlalchemy import delete, select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_attacks import _Mailbox  # type: ignore[import-not-found]
from tests_helpers import seed_ai_assistant_identity

from mycelium_core.ai_providers import LLMResult, set_llm_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.email_connector import FetchedMessage
from mycelium_core.models.agent_run import AgentRunStatus
from mycelium_core.models.email import EmailProvider, EmailResponderJob
from mycelium_core.models.executor import Executor, ExecutorKind
from mycelium_core.models.schedule import Schedule
from mycelium_core.models.telegram import TelegramAssistantJob, TelegramConversation
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import email_responder, note_erasure
from mycelium_core.services import executors as exec_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import scheduler as sch
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.telegram_client import (
    TelegramSendResult,
    TelegramSetWebhookResult,
    set_telegram_api_override,
)

_AS_OF = dt.datetime(2026, 1, 12, 8, 0, tzinfo=dt.UTC)


class _EchoLLM:
    """A model that repeats what it was given: the most faithful summary
    there is. Each call answers with ``answer(messages)``."""

    model_id = "echo-llm"

    def __init__(self, answer: object) -> None:
        self._answer = answer

    async def complete(
        self, *, system: str | None, messages: Sequence[tuple[str, str]]
    ) -> LLMResult:
        text = self._answer(messages)  # type: ignore[operator]
        return LLMResult(text=text, tokens_in=1, tokens_out=1, model_id=self.model_id)


def _found(messages: Sequence[tuple[str, str]], marker: str) -> str:
    joined = "\n".join(t for _, t in messages)
    hit = re.search(rf"[^\n]*{marker}[^\n]*", joined)
    return hit.group(0) if hit else "nothing found"


# --- an agent run over a task's linked note -----------------------------------


async def _dispatched_llm_task(s: object, org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    """An llm task the scheduler assigns to a capable agent (as in
    api/tests/test_agent_runtime_p3.py)."""
    await exec_svc.ensure_default_agent(s, org_id=org)  # type: ignore[arg-type]
    default_agent = (
        await s.execute(select(Executor).where(Executor.kind == ExecutorKind.llm_agent))  # type: ignore[attr-defined]
    ).scalar_one()
    await exec_svc.update_executor(
        s,  # type: ignore[arg-type]
        org_id=org,
        actor_id=user,
        executor_id=default_agent.id,
        expected_version=default_agent.version,
        values={"enabled": False},
    )
    executor = await exec_svc.create_executor(
        s,  # type: ignore[arg-type]
        org_id=org,
        actor_id=user,
        kind=ExecutorKind.llm_agent,
        name="Worker",
        max_parallel=4,
        credit_rate_per_hour=Decimal("0.5"),
        credit_budget=None,
        capability_tags=["x"],
    )
    ai_ident = await seed_ai_assistant_identity(s, org_id=org, user_id=user)  # type: ignore[arg-type]
    task = await tasks_svc.create_task(
        s,  # type: ignore[arg-type]
        org_id=org,
        actor_id=user,
        title="Summarise the linked note",
        estimate_effort_h=Decimal(2),
        assignee_id=ai_ident.id,
        required_capabilities=["x"],
    )
    await sch.recompute(s, org_id=org, actor_id=user, as_of=_AS_OF)  # type: ignore[arg-type]
    row = (
        await s.execute(select(Schedule).where(Schedule.task_id == task.id))  # type: ignore[attr-defined]
    ).scalar_one()
    assert row.assigned_executor_id == executor.id
    return task.id


async def test_r1_an_agent_run_over_a_linked_note_leaves_nothing_after_the_erasure(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """An agent run reads the task's linked notes into its prompt
    (``agent_runtime._build_context``) and writes, in the same run, an
    artifact note linked to the task and a memory blob on the ``agent``
    channel citing the TASK. Neither records the note it read; the erasure
    of that note leaves both."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        task_id = await _dispatched_llm_task(s, org, user)
        linked = await nt.create_note_for_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            title="visit",
            text=f"Paolo's diagnosis {m}",
        )
        set_llm_override(
            lambda: _EchoLLM(
                lambda msgs: json.dumps(
                    {"tool": "finish", "args": {"output": f"Summary: {_found(msgs, m)}"}}
                )
            )
        )
        try:
            run = await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
        finally:
            set_llm_override(None)
        assert run.status is AgentRunStatus.succeeded
    assert _where(owner, m) != [], "the run wrote nothing from the note: the test proves nothing"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=linked.id)
    assert _where(owner, m) == []


# --- a Telegram assistant turn ------------------------------------------------


class _FakeTg:
    def __init__(self) -> None:
        self.sent: list[tuple[int, str]] = []

    async def send_message(self, *, chat_id: int, text: str) -> TelegramSendResult:
        self.sent.append((chat_id, text))
        return TelegramSendResult(message_id=len(self.sent))

    async def set_webhook(self, *, url: str, secret_token: str) -> TelegramSetWebhookResult:
        return TelegramSetWebhookResult(ok=True, description="ok")

    async def get_file_path(self, *, file_id: str) -> str:
        return "x"

    async def download_file(self, *, file_path: str) -> bytes:
        return b""


async def test_r2_a_telegram_assistant_answer_from_a_note_leaves_nothing_after_the_erasure(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The Telegram assistant reads a note with its ``get_note`` tool and
    answers from it; the worker stores the answer in
    ``telegram_conversation.turns`` and ``telegram_assistant_jobs.reply_text``.
    The erasure of the note touches neither."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    async with admin_session() as s:
        await s.execute(delete(TelegramAssistantJob))
        await s.execute(delete(TelegramConversation))
        chat_id = uuid.uuid4().int & 0x7FFFFFFF
        await assistant_svc.enqueue_turn(
            s,
            org_id=org,
            user_id=user,
            chat_id=chat_id,
            update_id=uuid.uuid4().int & 0x7FFFFFFF,
            text="what did the doctor say?",
        )
    calls = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(note.id)}})
        return json.dumps({"tool": "finish", "args": {"output": _found(msgs, m)}})

    fake = _FakeTg()
    set_llm_override(lambda: _EchoLLM(answer))
    set_telegram_api_override(lambda: fake)
    try:
        assert await assistant_svc.process_pending_jobs(limit=10) == 1
    finally:
        set_llm_override(None)
        set_telegram_api_override(None)
    assert any(m in t for _, t in fake.sent)
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert _where(owner, m) == []


async def test_r3_a_note_the_assistant_copied_in_the_same_turn_goes_with_its_source(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """In one turn the assistant reads a note (``get_note``) and writes a new
    one from it (``create_note``): a model writing from a note's text, in the
    request that read it. The new note carries no ``origin_model_id`` and no
    derivation, so the erasure of the source does not reach it."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    calls = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(note.id)}})
        if calls["n"] == 2:
            return json.dumps(
                {"tool": "create_note", "args": {"title": "recap", "text": _found(msgs, m)}}
            )
        return json.dumps({"tool": "finish", "args": {"output": "saved"}})

    reply = await assistant_svc.run_turn(
        org_id=org,
        user_id=user,
        text="save a recap of the visit",
        turn_key=uuid.uuid4().hex,
        provider=_EchoLLM(answer),  # type: ignore[arg-type]
    )
    assert reply == "saved"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert _where(owner, m) == []


# --- an email draft over a thread ---------------------------------------------


async def test_r4_a_reply_drafted_over_the_thread_of_an_erased_message_goes_too(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Point 4 of the delivery deletes the replies drafted FROM the message
    the note was made from. A reply drafted for the next message of the same
    thread is written from the whole thread (``email_responder._build_prompt``
    puts every message's body in the prompt), so it holds the erased
    message's words too; the erasure leaves it."""
    org, user = await _org()
    m = _marker()
    thread = f"t-{uuid.uuid4().hex}"
    first = FetchedMessage(
        provider_message_id=f"p-{uuid.uuid4().hex}",
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
        thread_id=thread,
        message_id=f"<{uuid.uuid4().hex}@example.test>",
        subject="Contract",
        body_text=f"Paolo's health data {m}",
    )
    second = FetchedMessage(
        provider_message_id=f"p-{uuid.uuid4().hex}",
        from_addr="alice@example.test",
        to_addrs=["me@example.test"],
        received_at=dt.datetime(2026, 1, 12, 10, 0, tzinfo=dt.UTC),
        thread_id=thread,
        message_id=f"<{uuid.uuid4().hex}@example.test>",
        subject="Re: Contract",
        body_text="any news?",
    )
    async with tenant_session(str(org), str(user)) as s:
        acc = await email_svc.create_account(
            s,
            org_id=org,
            actor_id=user,
            provider=EmailProvider.imap_generic,
            email_address="me@example.test",
            secret="pw",
            imap_host="imap.example.test",
            smtp_host="smtp.example.test",
        )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc.id, connector=_Mailbox([first, second])
        )
        msgs = {x.provider_message_id: x.id for x in await email_svc.list_messages(s, org_id=org)}
        note_id = await email_svc.email_to_note(
            s, org_id=org, actor_id=user, message_id=msgs[first.provider_message_id]
        )
        await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=acc.id)
        job = (
            await s.execute(
                select(EmailResponderJob).where(
                    EmailResponderJob.message_id == msgs[second.provider_message_id]
                )
            )
        ).scalar_one()
        await email_responder.claim_pending(s, limit=10)
        status = await email_responder.draft_job(
            s,
            org_id=org,
            actor_id=user,
            job_id=job.id,
            provider=_EchoLLM(lambda ms: f"About your data: {_found(ms, m)}"),  # type: ignore[arg-type]
        )
        assert status == "drafted"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    assert _where(owner, m) == []
