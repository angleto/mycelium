"""What the rule of the erasure of a note keeps, and still went at 07a6a81a.

Observed failing on 07a6a81a, all of them.
"""

from __future__ import annotations

import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _marker,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    owner,  # noqa: F401  (fixture)
)
from test_note_erasure_rule import (  # type: ignore[import-not-found]
    _distillation,
    _erase,
    _other,
    _source,
)
from test_verify_gdpr_minimal_attacks import _exists  # type: ignore[import-not-found]

from mycelium_core.db import tenant_session
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_links, note_parts, trash
from mycelium_core.services import notes as nt


async def test_a_distillation_of_another_note_a_person_linked_stays(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The distilled note was deleted for good, and its record with it. The
    person then links the distillation under another note of theirs: the link
    is all there is, and no record says it was written from that note."""
    ids, m = await _org(), _marker()
    distilled, mine = await _source(ids, m), await _other(ids, "mine")
    _, note_id = await _distillation(ids, distilled, m)
    async with _person(*ids) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=distilled)
        await nt.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=distilled, expected_version=note.version
        )
    async with _person(*ids) as s:
        await trash.empty_trash(s, org_id=ids[0], actor_id=ids[1])
    async with _person(*ids) as s:
        await note_links.link_notes(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            parent_note_id=mine,
            child_note_id=note_id,
            kind="hypha_of",
        )
    await _erase(ids, mine)
    assert await _exists(ids, note_id)


@pytest.mark.parametrize("through_the_bin", [False, True], ids=["at once", "through the bin"])
async def test_a_distillation_whose_part_was_deleted_for_good_stays(
    owner: sa.Engine,  # noqa: F811
    through_the_bin: bool,
) -> None:
    """The part is in neither table: only the log says it was there."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        part = await note_parts.create_part(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, body="my own part"
        )
        if through_the_bin:
            await note_parts.trash_part(s, org_id=ids[0], actor_id=ids[1], part_id=part.id)
        await note_parts.delete_part(s, org_id=ids[0], actor_id=ids[1], part_id=part.id)
    await _erase(ids, src)
    assert await _exists(ids, note_id)


async def test_a_memory_a_person_wrote_and_a_model_repeated_stays(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The person's memory cites nothing. An agent writes the same words citing
    the note: the write merges into the person's memory, which is still theirs."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)

    async def write(s: object, model: str | None, sources: list[tuple[str, str]]) -> uuid.UUID:
        out = await memory_svc.write_memory(
            s,  # type: ignore[arg-type]
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            text_body="the office closes at five",
            operation_id=uuid.uuid4().hex,
            sources=sources,
            origin_model_id=model,
            dedupe=True,
        )
        return out.blob.id

    async with _person(*ids) as s:
        mine = await write(s, None, [])
    async with tenant_session(
        str(ids[0]), str(ids[1]), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        assert await write(s, "test-model", [("note", str(src))]) == mine
    await _erase(ids, src)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        left = await s.execute(select(MemoryBlob.text).where(MemoryBlob.id == mine))
        assert left.scalar_one_or_none() == "the office closes at five"


async def test_a_distillation_a_person_protected_stays(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """Protecting a note is saying that it is to be kept."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
        await nt.protect_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=note_id,
            expected_version=note.version,
            protected=True,
        )
    await _erase(ids, src)
    assert await _exists(ids, note_id)
