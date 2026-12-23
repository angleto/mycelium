"""A handoff a model wrote from a note goes with the note, and the work note
that holds it stays (docs/adr/0106, point 10); and the answer kept for a call
that carried a key is forgotten when it names something erased.

The two writers themselves (the assistant's turn, the agent's run) are
measured in ``test_verify_ef7d062d_port_attacks``.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import NotFoundError
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import (
    handoff_form,
    idempotency,
    note_derivation,
    note_erasure,
    note_parts,
    work_handoff,
)
from mycelium_core.services import tasks as tasks_svc


def _said(words: str) -> handoff_form.HandoffIn:
    return handoff_form.from_model(
        {"done": [{"what": words}], "remaining": "", "decided": "", "doubts": "", "outside": []}
    )


@pytest.mark.parametrize("binned", [False, True], ids=["live", "in the part bin"])
async def test_only_the_handoff_written_from_the_note_goes(
    owner: sa.Engine,  # noqa: F811
    binned: bool,
) -> None:
    """The record is on the part: the handoff beside it in the same work note
    stays, and a handoff in the part bin goes too, by the id it kept."""
    org, user = await _org()
    m, kept = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", f"diagnosis {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        other = await work_handoff.write(
            s, org_id=org, actor_id=user, task_id=task.id, handoff=_said(f"other {kept}")
        )
        reads = note_derivation.ReadSet()
        await reads.read_note(s, note.id)
        await reads.hold(s)
        ours = await work_handoff.write(
            s, org_id=org, actor_id=user, task_id=task.id, handoff=_said(f"told {m}")
        )
        await note_derivation.record_reads(s, org_id=org, reads=reads, part_id=ours.part_id)
        work_note, ids = ours.note_id, (note.id, other.part_id, ours.part_id)
    if binned:
        async with _person(org, user) as s:
            await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=ids[2])
        assert "note_part_trash.body" in _where(owner, m)
    async with _person(org, user) as s:
        done = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=ids[0])
    assert done.note_ids == (ids[0],)
    assert _where(owner, m) == []
    async with tenant_session(str(org), str(user)) as s:
        left = (
            await s.execute(select(NotePart.id, NotePart.body).where(NotePart.note_id == work_note))
        ).all()
    assert any(p == ids[1] and kept in body for p, body in left)
    assert ids[2] not in {p for p, _ in left}


@pytest.mark.parametrize("shown", ["whole", "short"])
async def test_a_kept_answer_naming_what_went_is_forgotten_and_its_key_stays_spent(
    shown: str,
) -> None:
    """The MCP surface shows some ids by their first eight digits."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "visit", "diagnosis")
        kept = str(note.id) if shown == "whole" else str(note.id)[:8]
        claims = {}
        for key, named in (("ours", kept), ("other", str(uuid.uuid4()))):
            got = await idempotency.claim(
                s,
                org_id=org,
                actor_id=user,
                endpoint="POST /notes",
                idempotency_key=key,
                request_hash=idempotency.request_digest({"k": key}),
            )
            await idempotency.store(
                s, row_id=got.row_id, snapshot={"id": named, "title": "diagnosis"}
            )
            claims[key] = got.row_id
        note_id = note.id

    async def again(key: str) -> idempotency.Claim:
        async with tenant_session(str(org), str(user)) as s:
            return await idempotency.claim(
                s,
                org_id=org,
                actor_id=user,
                endpoint="POST /notes",
                idempotency_key=key,
                request_hash=idempotency.request_digest({"k": key}),
            )

    assert (await again("ours")).replay is not None
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)
    with pytest.raises(NotFoundError) as refused:
        await again("ours")
    assert refused.value.code == "idempotency.answer_erased"
    other_answer = (await again("other")).replay
    assert other_answer is not None and other_answer["title"] == "diagnosis"
    async with tenant_session(str(org), str(user)) as s:
        row = await s.get(ApiIdempotency, claims["ours"])
        assert row is not None and row.request_hash == b""
