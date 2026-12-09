"""Migration 0081 realigns what the sync functions realign, the same way.

The migration freezes as SQL the statements the sync functions issue at run
time (``note_search.rescope_note_blobs``, ``task_search.sync_task_blob_tags``),
so the two can drift. Here the same stale state is built in two workspaces:
one is brought back by the sync functions, the other by the migration's
``realign``, and the two must end where the rule says, identically.

The stale states are the ones the code before the correction of task
ba568e20 left behind, built by moving a junction row without the sync:

- a task moved from P to Q: its index blob kept P;
- a blob derived from that task (``sources=[task]``) kept P;
- a blob derived from a task in P and from one in Q (a source of a blob
  written before ``write_blob`` refused that): its sources name two
  projects, so it names none;
- a note moved from P to Q: its blob kept scalar P and tag P.
"""

from __future__ import annotations

import importlib.util
import uuid
from collections.abc import Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from sqlalchemy import select

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_search, task_search, taxonomy
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tk
from mycelium_core.services.auth import signup

_ROOT = Path(__file__).resolve().parents[2]


def _migration() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0081_*.py"))
    spec = importlib.util.spec_from_file_location("m0081", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _move_task_junction(
    org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID, old: uuid.UUID, new: uuid.UUID
) -> None:
    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(
                select(TaskTag).where(TaskTag.task_id == task_id, TaskTag.tag_id == old)
            )
        ).scalar_one()
        row.tag_id = new


async def _stale(org: uuid.UUID, user: uuid.UUID) -> dict[str, object]:
    """The stale shapes, and the ids needed to sync them."""
    async with tenant_session(str(org), str(user)) as s:
        p = (await taxonomy.create_project(s, org_id=org, actor_id=user, name="P")).id
        q = (await taxonomy.create_project(s, org_id=org, actor_id=user, name="Q")).id
    async with tenant_session(str(org), str(user)) as s:
        moved = await tk.create_task(s, org_id=org, actor_id=user, title="moved", tag_ids=[p])
        stays = await tk.create_task(s, org_id=org, actor_id=user, title="stays", tag_ids=[p])
        later = await tk.create_task(s, org_id=org, actor_id=user, title="later", tag_ids=[q])
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=p, text="a note in P"
        )
    async with tenant_session(str(org), str(user)) as s:
        derived = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body="derived from the moved task",
            operation_id=f"m81-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            sources=[("task", str(moved.id))],
        )
        two = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body="derived from a task in P, and later from one in Q",
            operation_id=f"m81-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            sources=[("task", str(stays.id))],
        )
        # write_blob refuses sources in two projects; a source of a blob
        # written before that refusal, or one whose task moved, looks so.
        s.add(BlobSource(blob_id=two.id, org_id=org, source_kind="task", source_id=str(later.id)))
    await _move_task_junction(org, user, moved.id, p, q)
    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(select(NoteTag).where(NoteTag.note_id == note.id, NoteTag.tag_id == p))
        ).scalar_one()
        row.tag_id = q
    async with tenant_session(str(org), str(user)) as s:
        index_blob = (
            await s.execute(
                select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == moved.id)
            )
        ).scalar_one()
        note_blob = (
            await s.execute(
                select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.note_id == note.id)
            )
        ).scalar_one()
    return {
        "blobs": {
            "task index": index_blob,
            "derived": derived.id,
            "derived from two": two.id,
            "note": note_blob,
        },
        "tasks": [moved.id, later.id],
        "note": note.id,
    }


async def _shape(
    org: uuid.UUID, user: uuid.UUID, blobs: dict[str, uuid.UUID]
) -> dict[str, tuple[str | None, frozenset[str]]]:
    """Per blob: the scalar's project name and the project tags' names."""
    out: dict[str, tuple[str | None, frozenset[str]]] = {}
    async with tenant_session(str(org), str(user)) as s:
        names = dict(
            (await s.execute(select(Tag.id, Tag.name).where(Tag.kind == TagKind.project))).all()
        )
        for label, blob in blobs.items():
            scalar = (
                await s.execute(select(MemoryBlob.project_id).where(MemoryBlob.id == blob))
            ).scalar_one()
            tags = (
                (
                    await s.execute(
                        select(MemoryBlobTag.tag_id).where(
                            MemoryBlobTag.blob_id == blob,
                            MemoryBlobTag.tag_kind == TagKind.project,
                        )
                    )
                )
                .scalars()
                .all()
            )
            out[label] = (
                names[scalar] if scalar is not None else None,
                frozenset(names[t] for t in tags),
            )
    return out


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="M81",
        )
    return r.org_id, r.user_id


async def test_the_migration_realigns_as_the_sync_functions_do(_embedder: None) -> None:
    by_sync_org, by_sync_user = await _org()
    by_migration_org, by_migration_user = await _org()
    by_sync = await _stale(by_sync_org, by_sync_user)
    by_migration = await _stale(by_migration_org, by_migration_user)

    stale = await _shape(by_migration_org, by_migration_user, by_migration["blobs"])  # type: ignore[arg-type]
    assert stale == {
        "task index": (None, frozenset({"P"})),
        "derived": (None, frozenset({"P"})),
        "derived from two": (None, frozenset({"P"})),
        "note": ("P", frozenset({"P"})),
    }

    async with tenant_session(str(by_sync_org), str(by_sync_user)) as s:
        await task_search.sync_task_blob_tags(s, task_ids=by_sync["tasks"])  # type: ignore[arg-type]
        await note_search.rescope_note_blobs(s, org_id=by_sync_org, note_id=by_sync["note"])  # type: ignore[arg-type]

    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            changed = _migration().realign(conn)
    finally:
        engine.dispose()
    assert changed["contradicting after"] == 0

    expected = {
        "task index": (None, frozenset({"Q"})),
        "derived": (None, frozenset({"Q"})),
        "derived from two": (None, frozenset()),
        "note": ("Q", frozenset({"Q"})),
    }
    assert await _shape(by_sync_org, by_sync_user, by_sync["blobs"]) == expected  # type: ignore[arg-type]
    assert (
        await _shape(by_migration_org, by_migration_user, by_migration["blobs"])  # type: ignore[arg-type]
        == expected
    )
