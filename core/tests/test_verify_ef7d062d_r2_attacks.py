"""Independent verification, second round, of task ef7d062d (docs/adr/0106)
on c5392b4d: a model that reads a note and writes another from it in the same
request. The helpers (a scripted model, a dispatched agent run, a Telegram
client) are shared with the other tests of the erasure."""

from __future__ import annotations

import datetime as dt
import json
import re
import uuid
from collections.abc import Sequence
from decimal import Decimal

from sqlalchemy import select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    owner,  # noqa: F401  (fixture)
)
from tests_helpers import seed_ai_assistant_identity

from mycelium_core.ai_providers import LLMResult
from mycelium_core.db import tenant_session
from mycelium_core.models.executor import Executor, ExecutorKind
from mycelium_core.models.note import Note
from mycelium_core.models.schedule import Schedule
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import executors as exec_svc
from mycelium_core.services import note_erasure
from mycelium_core.services import scheduler as sch
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.telegram_client import (
    TelegramSendResult,
    TelegramSetWebhookResult,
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


def _handoff(words: str) -> dict[str, object]:
    return {
        "done": [{"what": words}],
        "remaining": "",
        "decided": "",
        "doubts": "",
        "outside": [],
    }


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


async def test_r3_a_note_the_assistant_copied_in_the_same_turn_is_named() -> None:
    """In one turn the assistant reads a note (``get_note``) and writes a new
    one from it (``create_note``). The erasure of the source names the copy,
    which stays: a turn also reads what no record holds (docs/adr/0106)."""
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
        done = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
        copy = (await s.execute(select(Note.id).where(Note.title == "recap"))).scalar_one()
    assert done.kept == ((note_erasure.KeptKind.note, copy),)


# --- an email draft over a thread ---------------------------------------------
