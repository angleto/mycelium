"""Memory channels are not entity tags, and the agent lane recalls free memories only.

Observed failing on 2.6 at 13a8f045 (task eb9bec38):
- ``test_assigning_memory_channel_to_note_or_task_is_refused`` failed with
  ``DID NOT RAISE DomainError``: ``tag_assignment._FREEFORM_KINDS`` admitted
  ``TagKind.memory_channel``, so attaching ``agent`` to a note or task
  succeeded and the indexer copied the channel tag onto the entity's index
  blobs.
- ``test_agent_lane_and_whoami_recall_only_free_memories_never_index_blobs``
  failed with ``AssertionError: assert 'note' not in {'agent', 'note', 'task'}``:
  ``whoami`` and ``memory.retrieve_with_meta(..., channel_key="agent")`` did not
  filter by ``memory.is_free_memory()``, so note and task index blobs carrying
  the ``agent`` channel tag crowded out real agent memories.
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
from sqlalchemy.exc import IntegrityError

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.comment_index_pointer import CommentIndexPointer
from mycelium_core.models.memory_blob import MemoryBlobTag, Reach
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.services import (
    annotations as ann_svc,
)
from mycelium_core.services import (
    comment_search,
    note_search,
    tag_assignment,
    task_search,
    taxonomy,
)
from mycelium_core.services import (
    memory as memory_svc,
)
from mycelium_core.services import (
    notes as notes_svc,
)
from mycelium_core.services import (
    tasks as tasks_svc,
)
from mycelium_core.services.auth import signup
from mycelium_mcp.server import _PRINCIPAL, add_note_tag, add_task_tag, whoami

_ROOT = Path(__file__).resolve().parents[2]


def _migration_0102() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0102_*.py"))
    spec = importlib.util.spec_from_file_location("m0102", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="CHAN",
        )
    return r.org_id, r.user_id


async def _channel_id(org: uuid.UUID, user: uuid.UUID, key: str) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        await taxonomy.ensure_default_memory_channels(s, org_id=org)
        return (
            await s.execute(
                select(Tag.id).where(
                    Tag.kind == TagKind.memory_channel,
                    Tag.system_key == key,
                )
            )
        ).scalar_one()


async def test_assigning_memory_channel_to_note_or_task_is_refused() -> None:
    """Every note/task tagging door refuses a ``memory_channel`` tag with its
    own closed error code (``MessageCode.CHANNEL_NOT_ENTITY_TAG``)."""
    org, user = await _org()
    agent_chan = await _channel_id(org, user, memory_svc.AGENT_CHANNEL_KEY)

    async with tenant_session(str(org), str(user)) as s:
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="n"
        )
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t")
        note_id = note.id
        task_id = task.id

        with pytest.raises(DomainError) as exc_note_attach:
            await notes_svc.attach_tag(
                s, org_id=org, actor_id=user, note_id=note_id, tag_id=agent_chan
            )
        assert exc_note_attach.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_note_detach:
            await notes_svc.detach_tag(
                s, org_id=org, actor_id=user, note_id=note_id, tag_id=agent_chan
            )
        assert exc_note_detach.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_task_attach:
            await tasks_svc.attach_tag(
                s, org_id=org, actor_id=user, task_id=task_id, tag_id=agent_chan
            )
        assert exc_task_attach.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_task_detach:
            await tasks_svc.detach_tag(
                s, org_id=org, actor_id=user, task_id=task_id, tag_id=agent_chan
            )
        assert exc_task_detach.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_task_create:
            await tasks_svc.create_task(
                s,
                org_id=org,
                actor_id=user,
                title="t2",
                tag_ids=[agent_chan],
            )
        assert exc_task_create.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_resolve:
            await tag_assignment.resolve_structural(
                s,
                org_id=org,
                actor_id=user,
                entity="note",
                requested=[agent_chan],
            )
        assert exc_resolve.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

    # MCP surface returns the same closed DomainError code on both doors.
    reset = _PRINCIPAL.set((user, org, None))
    try:
        with pytest.raises(DomainError) as exc_mcp_note:
            await add_note_tag("", "", str(note_id), str(agent_chan))
        assert exc_mcp_note.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG

        with pytest.raises(DomainError) as exc_mcp_task:
            await add_task_tag("", "", str(task_id), str(agent_chan))
        assert exc_mcp_task.value.code is MessageCode.CHANNEL_NOT_ENTITY_TAG
    finally:
        _PRINCIPAL.reset(reset)


async def test_db_triggers_reject_memory_channel_on_note_tags_and_task_tags() -> None:
    """Even a direct INSERT bypassing ``tag_assignment`` is refused at the
    database level by migration 0102's triggers."""
    org, user = await _org()
    agent_chan = await _channel_id(org, user, memory_svc.AGENT_CHANNEL_KEY)

    async with tenant_session(str(org), str(user)) as s:
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="n-db"
        )
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t-db")

        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(NoteTag(org_id=org, note_id=note.id, tag_id=agent_chan))
                await s.flush()

        with pytest.raises(IntegrityError):
            async with s.begin_nested():
                s.add(TaskTag(org_id=org, task_id=task.id, tag_id=agent_chan))
                await s.flush()


async def test_agent_lane_and_whoami_recall_only_free_memories_never_index_blobs() -> None:
    """Even if an index blob (note part, task, or comment) carries the ``agent``
    channel tag in ``memory_blob_tags``, ``whoami`` and every agent-lane search
    (by ``channel_key``, ``channel_tag_id``, or ``tag_ids``) recall only free
    memories and zero index blobs."""
    org, user = await _org()
    agent_chan = await _channel_id(org, user, memory_svc.AGENT_CHANNEL_KEY)
    marker = f"chanbound{uuid.uuid4().hex[:8]}"

    async with tenant_session(str(org), str(user)) as s:
        proj = await taxonomy.create_project(s, org_id=org, actor_id=user, name="P1")
        note = await notes_svc.create_note(
            s,
            org_id=org,
            actor_id=user,
            kind=NoteKind.text,
            title=f"Reporting {marker}",
            text=f"{marker} agent memory index protocol operational state",
            project_id=proj.id,
        )
        await note_search.flush_note_search_dirty(s)
        note_blob_ids = list(
            (
                await s.execute(
                    select(NotePartIndexPointer.blob_id).where(
                        NotePartIndexPointer.note_id == note.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert note_blob_ids

        task = await tasks_svc.create_task(
            s,
            org_id=org,
            actor_id=user,
            title=f"{marker} agent memory index protocol operational state",
            tag_ids=[proj.id],
        )
        await task_search.flush_task_search_dirty(s)
        task_blob_ids = list(
            (
                await s.execute(
                    select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == task.id)
                )
            )
            .scalars()
            .all()
        )
        assert task_blob_ids

        comment = await ann_svc.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=task.id,
            body=f"{marker} agent memory index protocol operational state comment",
        )
        await comment_search.flush_comment_search_dirty(s)
        comment_blob_ids = list(
            (
                await s.execute(
                    select(CommentIndexPointer.blob_id).where(
                        CommentIndexPointer.comment_id == comment.id
                    )
                )
            )
            .scalars()
            .all()
        )
        assert comment_blob_ids

        # Simulate pre-fix pollution: all three index blob types carry the agent channel tag.
        polluted_ids = (*note_blob_ids, *task_blob_ids, *comment_blob_ids)
        for bid in polluted_ids:
            s.add(MemoryBlobTag(blob_id=bid, org_id=org, tag_id=agent_chan))
        await s.flush()

        # One legitimate free memory in the agent lane.
        outcome = await memory_svc.write_memory(
            s,
            org_id=org,
            actor_id=user,
            project_id=proj.id,
            text_body=f"{marker} agent memory index protocol operational state real lesson",
            operation_id=f"free-{marker}",
            namespace="agent",
            channel_key="agent",
            reach=Reach.project,
            dedupe=False,
        )
        free_blob_id = outcome.blob.id

    # 1. whoami recall must return the free memory and ZERO note/task/comment index blobs.
    reset = _PRINCIPAL.set((user, org, None))
    try:
        me = await whoami("", "")
    finally:
        _PRINCIPAL.reset(reset)

    recalled = me["memory_lane"]["recall"]
    recalled_ids = {entry["blob"]["id"] for entry in recalled}
    recalled_ns = {entry["blob"]["namespace"] for entry in recalled}
    assert str(free_blob_id) in recalled_ids
    assert "note" not in recalled_ns
    assert "task" not in recalled_ns
    for bid in polluted_ids:
        assert str(bid) not in recalled_ids

    # 2. Direct agent-lane retrieval by channel_key, channel_tag_id, or tag_ids.
    async with tenant_session(str(org), str(user)) as s:
        for kwargs in (
            {"channel_key": "agent"},
            {"channel_tag_id": agent_chan},
            {"tag_ids": [agent_chan]},
        ):
            hits, _meta = await memory_svc.retrieve_with_meta(
                s,
                org_id=org,
                actor_id=user,
                project_id=memory_svc.ANY_PROJECT,
                query=f"{marker} agent memory index protocol operational state",
                operation_id=f"q-{uuid.uuid4().hex[:8]}",
                limit=20,
                **kwargs,
            )
            hit_ids = {h.blob.id for h in hits}
            hit_ns = {h.blob.namespace for h in hits}
            assert free_blob_id in hit_ids, kwargs
            assert "note" not in hit_ns, kwargs
            assert "task" not in hit_ns, kwargs
            for bid in polluted_ids:
                assert bid not in hit_ids, kwargs


async def test_migration_0102_cleanup_strips_entity_and_index_channel_tags() -> None:
    """Migration 0102's ``cleanup`` removes ``memory_channel`` tags from
    ``note_tags``, ``task_tags``, and index blobs while preserving each index's
    own system channel (``note`` / ``task``) and leaving free memories intact.
    """
    org, user = await _org()
    agent_chan = await _channel_id(org, user, memory_svc.AGENT_CHANNEL_KEY)
    note_chan = await _channel_id(org, user, "note")
    task_chan = await _channel_id(org, user, "task")
    manual_chan = await _channel_id(org, user, "manual")

    async with tenant_session(str(org), str(user)) as s:
        proj = await taxonomy.create_project(s, org_id=org, actor_id=user, name="MigP")
        note = await notes_svc.create_note(
            s,
            org_id=org,
            actor_id=user,
            kind=NoteKind.text,
            title="Legacy polluted note",
            text="Legacy note content for migration cleanup test",
            project_id=proj.id,
        )
        await note_search.flush_note_search_dirty(s)
        note_blob_id = (
            await s.execute(
                select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.note_id == note.id)
            )
        ).scalar_one()

        task = await tasks_svc.create_task(
            s, org_id=org, actor_id=user, title="Legacy polluted task", tag_ids=[proj.id]
        )
        await task_search.flush_task_search_dirty(s)
        task_blob_id = (
            await s.execute(
                select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == task.id)
            )
        ).scalar_one()

        free = await memory_svc.write_memory(
            s,
            org_id=org,
            actor_id=user,
            project_id=proj.id,
            text_body="Free memory that must keep its agent channel tag",
            operation_id=f"mig-free-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            channel_key="agent",
            reach=Reach.project,
            dedupe=False,
        )
        free_blob_id = free.blob.id
        note_id, task_id = note.id, task.id

    # Seed legacy polluted rows via owner connection with triggers disabled
    # inside a single transaction, run cleanup, and re-enable triggers.
    m0102 = _migration_0102()
    sync_engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with sync_engine.begin() as conn:
            conn.execute(
                sa.text("ALTER TABLE note_tags DISABLE TRIGGER trg_note_tags_no_memory_channel")
            )
            conn.execute(
                sa.text("ALTER TABLE task_tags DISABLE TRIGGER trg_task_tags_no_memory_channel")
            )
            try:
                conn.execute(
                    sa.text("INSERT INTO note_tags (org_id, note_id, tag_id) VALUES (:o, :n, :t)"),
                    {"o": org, "n": note_id, "t": agent_chan},
                )
                conn.execute(
                    sa.text("INSERT INTO task_tags (org_id, task_id, tag_id) VALUES (:o, :k, :t)"),
                    {"o": org, "k": task_id, "t": manual_chan},
                )
                conn.execute(
                    sa.text(
                        "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) "
                        "VALUES (:b, :o, :t) ON CONFLICT DO NOTHING"
                    ),
                    [
                        {"b": note_blob_id, "o": org, "t": agent_chan},
                        {"b": note_blob_id, "o": org, "t": manual_chan},
                        {"b": task_blob_id, "o": org, "t": agent_chan},
                    ],
                )
                counts = m0102.cleanup(conn)
                # Flush deferred structural-tag trigger events before ALTER TABLE.
                conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
            finally:
                conn.execute(
                    sa.text("ALTER TABLE note_tags ENABLE TRIGGER trg_note_tags_no_memory_channel")
                )
                conn.execute(
                    sa.text("ALTER TABLE task_tags ENABLE TRIGGER trg_task_tags_no_memory_channel")
                )
    finally:
        sync_engine.dispose()

    assert counts["note_tags"] >= 1
    assert counts["task_tags"] >= 1
    assert counts["note_index_blob_tags"] >= 2
    assert counts["task_index_blob_tags"] >= 1

    async with tenant_session(str(org), str(user)) as s:
        note_tags = set(
            (await s.execute(select(NoteTag.tag_id).where(NoteTag.note_id == note_id)))
            .scalars()
            .all()
        )
        task_tags = set(
            (await s.execute(select(TaskTag.tag_id).where(TaskTag.task_id == task_id)))
            .scalars()
            .all()
        )
        note_blob_tags = set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == note_blob_id)
                )
            )
            .scalars()
            .all()
        )
        task_blob_tags = set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == task_blob_id)
                )
            )
            .scalars()
            .all()
        )
        free_blob_tags = set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == free_blob_id)
                )
            )
            .scalars()
            .all()
        )

    assert agent_chan not in note_tags
    assert manual_chan not in task_tags
    assert note_chan in note_blob_tags
    assert agent_chan not in note_blob_tags
    assert manual_chan not in note_blob_tags
    assert task_chan in task_blob_tags
    assert agent_chan not in task_blob_tags
    assert agent_chan in free_blob_tags
