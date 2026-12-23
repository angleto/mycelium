"""Independent verification of task ef7d062d as brought onto 2.6 at e712dd8a
(docs/adr/0106): places 2.6 has grown that hold a copy of the text of an
erased note, or of a task written from it, and that the erasure misses.

Each test plants a marker, checks it was written where it says, erases the
note as the person and scans every text-like column of every table.
"""

from __future__ import annotations

import json
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_escalation import asking  # type: ignore[import-not-found]
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_note_erasure_read_set import _found, _scripted, _turn  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
)
from test_verification_record import _org as _verification_org
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _dispatched_llm_task,
    _EchoLLM,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import tenant_session
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.models.task import Task
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import (
    contracts,
    escalations,
    note_derivation,
    note_erasure,
    task_leases,
)
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc


def _handoff(words: str) -> dict:  # type: ignore[type-arg]
    return {
        "done": [{"what": words}],
        "remaining": "",
        "decided": "",
        "doubts": "",
        "outside": [],
    }


async def _task_from(org: uuid.UUID, user: uuid.UUID, m: str, tail: str = "") -> tuple:  # type: ignore[type-arg]
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"Paolo's diagnosis {m}")
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(note.id)}),
            lambda ms: (
                "create_task",
                {"title": f"Call about {m}", "description": f"{tail}{_found(ms, m)}"},
            ),
        ),
    )
    async with tenant_session(str(org), str(user)) as s:
        task_id = (await s.execute(select(Task.id).where(Task.org_id == org))).scalar_one()
    return note.id, task_id


async def test_the_contract_frozen_from_a_model_written_task_goes_with_its_text(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The assistant writes a task from the note; somebody takes the task,
    and the take writes the contract of a prose task: the description, twice
    (``task_contract_revisions.assertions`` and ``.description_snapshot``)."""
    org, user = await _org()
    m = _marker()
    note_id, task_id = await _task_from(org, user, m)
    async with _person(org, user) as s:
        await task_leases.acquire(s, org_id=org, actor_id=user, task_id=task_id)
    assert "task_contract_revisions.description_snapshot" in _where(owner, m)
    async with _person(org, user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    assert res.task_ids == (task_id,)
    async with _person(org, user) as s:
        row = await contracts.in_force(s, task_id=task_id)
        assert row is None or m not in f"{row.description_snapshot}{row.assertions}"
    assert _where(owner, m) == []


async def test_the_reference_quotes_of_a_tombstoned_task_go(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A task the assistant wrote cites a note: ``body_reference`` keeps the
    words around the citation, projected from the task's description."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        other = await _note(s, org, user, "stays", "nothing here")
    note_id, _ = await _task_from(org, user, m, tail=f"see @note:{str(other.id)[:8]} and ")
    assert any(w.startswith("body_reference.") for w in _where(owner, m)), _where(owner, m)
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    assert _where(owner, m) == []


async def test_a_handoff_the_assistant_wrote_from_a_note_goes_with_it(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """``write_task_handoff`` (2.6, task 0955b07b) writes the model's words
    into the task's work note in the request that read the source."""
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
            lambda ms: (
                "write_task_handoff",
                {"id": str(task.id), "handoff": _handoff(f"told: {_found(ms, m)}")},
            ),
        ),
    )
    with owner.connect() as c:
        n = c.execute(
            sa.text("SELECT count(*) FROM note_part WHERE note_id <> :n AND body LIKE :m"),
            {"n": note.id, "m": f"%{m}%"},
        ).scalar_one()
    assert n == 1, "the handoff was not written: the test proves nothing"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert _where(owner, m) == []


async def test_a_handoff_an_agent_run_wrote_from_a_linked_note_goes_with_it(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The agent run's ``write_handoff``: the same writer, the other loop."""
    org, user = await _org()
    m = _marker()
    calls = {"n": 0}

    def answer(msgs):  # type: ignore[no-untyped-def]
        calls["n"] += 1
        if calls["n"] == 1:
            return json.dumps({"tool": "write_handoff", "args": _handoff(_found(msgs, m))})
        return json.dumps({"tool": "finish", "args": {"output": "done"}})

    async with tenant_session(str(org), str(user)) as s:
        task_id = await _dispatched_llm_task(s, org, user)
        # The older linked note is the work note the handoff goes to.
        await nt.create_note_for_task(
            s, org_id=org, actor_id=user, task_id=task_id, title="work", text="started"
        )
    async with tenant_session(str(org), str(user)) as s:
        linked = await nt.create_note_for_task(
            s, org_id=org, actor_id=user, task_id=task_id, title="visit", text=f"diagnosis {m}"
        )
        set_llm_override(lambda: _EchoLLM(answer))
        try:
            await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
        finally:
            set_llm_override(None)
    with owner.connect() as c:
        held = (
            c.execute(
                sa.text("SELECT note_id = :n FROM note_part WHERE body LIKE :m"),
                {"n": linked.id, "m": f"%{m}%"},
            )
            .scalars()
            .all()
        )
    assert sorted(held) == [False, True], "the handoff was not written: the test proves nothing"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=linked.id)
    assert _where(owner, m) == []


async def test_a_note_written_from_a_comment_found_by_search_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A task hit of the search may show a comment (docs/adr/0120). A comment
    the assistant wrote from the note enters a later turn that way; the note
    that turn writes was written from it."""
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
            lambda ms: ("add_task_comment", {"id": str(task.id), "body": f"clinic said {m}"}),
        ),
    )
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("search", {"q": f"clinic said {m}", "kinds": ["task"]}),
            lambda ms: (
                "create_note",
                {"title": "copy", "text": f"copied {_found(ms, 'clinic said')}"},
            ),
        ),
    )
    with owner.connect() as c:
        n = c.execute(
            sa.text("SELECT count(*) FROM note_part WHERE body LIKE 'copied%' AND body LIKE :m"),
            {"m": f"%{m}%"},
        ).scalar_one()
    assert n == 1, "the search did not show the comment: the test proves nothing"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note.id)
    assert _where(owner, m) == []


@pytest.mark.parametrize("waiting", [False, True], ids=["held", "waiting"])
async def test_the_erasure_passes_the_guards_of_a_held_or_waiting_task(waiting: bool) -> None:
    """2.6 refuses writes on a task another session holds and on one that
    waits for a person (migrations 0093, 0095, 0098). The person's erasure
    must still empty a task, and delete a comment, a model wrote."""
    o = await _verification_org()
    task_id = await o.task()
    worker = await o.worker("author")
    async with _person(o.org, o.user) as s:
        note = await _note(s, o.org, o.user, "visit", "diagnosis")
        comment = await tasks_svc.add_comment(
            s, org_id=o.org, actor_id=o.user, task_id=task_id, body="diagnosis"
        )
        reads = note_derivation.ReadSet()
        await reads.read_note(s, note.id)
        await note_derivation.record_reads(s, org_id=o.org, reads=reads, task_id=task_id)
        await note_derivation.record_reads(s, org_id=o.org, reads=reads, comment_id=comment.id)
    await o.move(PERSON, task_id, "working")
    await o.take(task_id, worker)
    if waiting:
        async with o.session(AGENT) as s:
            await escalations.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task_id,
                reason=EscalationReason.scope,
                request=asking("drop it?"),
                worker_id=worker,
            )
    async with _person(o.org, o.user) as s:
        res = await note_erasure.gdpr_erase_note(s, org_id=o.org, actor_id=o.user, note_id=note.id)
    assert (res.task_ids, res.comment_ids) == ((task_id,), (comment.id,))
