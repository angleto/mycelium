"""The migration that records where a text came from rebuilds the lineage of
what was merged and distilled before it (docs/adr/0106).

The state before the migration is built with the services of today and then
stripped to what the older code left: ``merged_from_note_id``, which names the
last merge, the ``hypha_of`` links and the revisions. The statements of the
migration run on it in one transaction, which is rolled back.
"""

from __future__ import annotations

import importlib.util
import uuid
from pathlib import Path
from types import ModuleType

import sqlalchemy as sa
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _merge,
    _parts_with,
)

from mycelium_core.db import tenant_session
from mycelium_core.services import note_parts


def _migration() -> ModuleType:
    versions = Path(__file__).resolve().parents[2] / "core" / "migrations" / "versions"
    path = next(versions.glob("*_note_derivation.py"))
    spec = importlib.util.spec_from_file_location("note_derivation_migration", path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _edit(org: uuid.UUID, user: uuid.UUID, words: str) -> uuid.UUID:
    """An edit of a part, which photographs the note that holds it."""
    part = (await _parts_with(org, user, words))[0]
    async with _person(org, user) as s:
        await note_parts.update_part(
            s, org_id=org, actor_id=user, part_id=part.id,
            expected_version=part.version, body=f"{words}, edited",
        )  # fmt: skip
    return part.id


async def test_the_backfill_follows_a_text_to_its_origin(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m, own = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        middle = (await _note(s, org, user, "middle", f"middle {own}")).id
        last = (await _note(s, org, user, "last", "last words")).id
    twice = await _edit(org, user, f"diagnosis {m}")
    once = (await _parts_with(org, user, own))[0].id
    await _merge(org, user, src, middle)
    await _merge(org, user, middle, last)
    async with tenant_session(str(org), str(user)) as s:
        atom = await _approved_distillation(s, org, user, last, "distilled")
        again = await _approved_distillation(s, org, user, atom, "distilled again")
    # One of the merged parts waits in the bin.
    async with _person(org, user) as s:
        await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=once)

    migration = _migration()
    with owner.connect() as conn:
        for table in ("generation_source", "note_derivation"):
            conn.execute(sa.text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org})  # noqa: S608 (two literals)
        # The migration creates it after its own inserts.
        conn.execute(
            sa.text(
                "ALTER TABLE generation_source DISABLE TRIGGER trg_generation_source_same_workspace"
            )
        )
        for statement in (
            migration._BACKFILL_LINKS,
            migration._BACKFILL_REVISIONS,
            *migration._BACKFILL_LINEAGE,
        ):
            conn.exec_driver_sql(statement)
        parts = {
            (r[0], r[1])
            for r in conn.execute(
                sa.text(
                    "SELECT moved_part_id, source_note_id FROM generation_source "
                    "WHERE org_id = :o AND moved_part_id IS NOT NULL"
                ),
                {"o": org},
            )
        }
        hosts = {
            (r[0], r[1])
            for r in conn.execute(
                sa.text(
                    "SELECT host_note_id, source_note_id FROM generation_source "
                    "WHERE org_id = :o AND host_note_id IS NOT NULL"
                ),
                {"o": org},
            )
        }
        notes = {
            (r[0], r[1])
            for r in conn.execute(
                sa.text(
                    "SELECT derived_note_id, source_note_id FROM note_derivation WHERE org_id = :o"
                ),
                {"o": org},
            )
        }
        conn.rollback()
    assert parts == {(twice, src), (twice, middle), (once, middle)}
    # Each note that received the text, from every note it had been in
    # before: not the source from the middle note, which never gave it any.
    assert hosts == {(middle, src), (last, src), (last, middle)}
    # The binned part is in no text a model could read.
    assert notes == {
        (atom, last), (atom, middle), (atom, src),
        (again, atom), (again, last), (again, middle), (again, src),
    }  # fmt: skip
