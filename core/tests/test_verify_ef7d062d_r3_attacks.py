"""Independent verification of task ef7d062d at f2f4dcb5 (docs/adr/0106):
writers that run while the erasure does.

Each test plants a marker, erases the note as the person and scans every
text-like column of every table."""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence

import sqlalchemy as sa
from sqlalchemy import select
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
from test_note_erasure_read_set import _turn  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _found,
    _handoff,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import (
    note_erasure,
    note_parts,
)
from mycelium_core.services import tasks as tasks_svc


async def _erase(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> note_erasure.NoteErasure:
    async with _person(org, user) as s:
        return await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)


async def _merge(org: uuid.UUID, user: uuid.UUID, source: uuid.UUID, target: uuid.UUID) -> None:
    async with _person(org, user) as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=source, target_note_id=target
        )


async def _parts_with(org: uuid.UUID, user: uuid.UUID, words: str) -> list[NotePart]:
    async with tenant_session(str(org), str(user)) as s:
        return list(
            (await s.execute(select(NotePart).where(NotePart.body.contains(words)))).scalars()
        )


async def test_an_edit_that_waits_on_the_erasure_brings_nothing_back(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """A merge of the source that starts while the erasure is open."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "source", f"diagnosis {m}")
        host = await _note(s, org, user, "host", "own words")
        src_id, host_id = src.id, host.id
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
        running = asyncio.create_task(_merge(org, user, src_id, host_id))
        await asyncio.sleep(1)
    await asyncio.gather(running, return_exceptions=True)
    assert _where(owner, m) == []


async def test_a_handoff_written_after_the_erasure_is_refused(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The erasure commits between the turn's read and its handoff. Taking
    ``reads.hold`` out of ``write_task_handoff`` made this fail and nothing
    else in the erasure's tests."""
    org, user, src, m = await _source()
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        task_id = task.id
    calls = {"n": 0}

    class _Model(_EchoLLM):
        async def complete(self, **kw: object) -> object:  # type: ignore[override]
            calls["n"] += 1
            if calls["n"] == 2:
                await _erase(org, user, src)
            return await super().complete(**kw)  # type: ignore[arg-type]

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        if calls["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(src)}})
        if calls["n"] == 2:
            args = {"id": str(task_id), "handoff": _handoff(f"told {_found(msgs, m)}")}
            return json.dumps({"tool": "write_task_handoff", "args": args})
        return json.dumps({"tool": "finish", "args": {"output": "done"}})

    await _turn(org, user, _Model(answer))
    assert calls["n"] >= 2
    assert _where(owner, m) == []
