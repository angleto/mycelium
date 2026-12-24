"""A project-filtered memory search returns what belongs to the project.

The defect, measured in production on 2026-12-08 (note 6f8309d1). Asked for
the tasks of the engineering-handbook project, ``memory_search`` filtered on
that project returned five note and agent blobs and NOT the task, even when
the query was the task's exact title; the unfiltered search returned the task
first. Task blobs are written at the NULL perimeter on purpose (ADR-0056) and
carry their project as a tag, while the project filter read only the scalar
``memory_blobs.project_id``. So no single search returned the notes AND the
tasks of a project, and the same held for email blobs and for any
``memory_write`` that named the project as a tag. ADR-0114 makes the project
filter a membership: the scalar names the project, or the scalar is NULL and
the blob carries the project's tag.

DB-driven, same shape as ``test_index_scope``: the task and note indexes
flush at ``tenant_session`` teardown, so each test mutates in one
transaction and asserts in a fresh one. FakeEmbedder keeps it deterministic;
every query is a token no other row contains, so the lexical branch alone
decides membership and ranking is not under test.

Observed failing against 2.6 at 8d8d3452 before the fix: see the commit
that introduced this file for which tests failed and why.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import and_, or_, select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.memory_blob import BlobSource, MemoryBlobTag
from mycelium_core.models.note import NoteKind
from mycelium_core.models.tag import TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_parts as np
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tk
from mycelium_core.services import taxonomy
from mycelium_core.services.auth import signup


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _token() -> str:
    """A word no other row in the database contains."""
    return "zq" + uuid.uuid4().hex[:12]


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="PM")
    return r.org_id, r.user_id


async def _projects(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        a = await taxonomy.create_project(s, org_id=org, actor_id=user, name="Alpha")
        b = await taxonomy.create_project(s, org_id=org, actor_id=user, name="Beta")
        return a.id, b.id


async def _search(
    org: uuid.UUID, user: uuid.UUID, project: uuid.UUID | None, query: str
) -> set[uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        hits = await memory_svc.retrieve(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            query=query,
            operation_id=f"pm-{uuid.uuid4().hex[:8]}",
            limit=50,
        )
        return {h.blob.id for h in hits}


async def _task_blob(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        pointer = (
            await s.execute(select(TaskIndexPointer).where(TaskIndexPointer.task_id == task_id))
        ).scalar_one()
        return pointer.blob_id


async def _note_blobs(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> set[uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        part_ids = [str(p.id) for p in await np.list_parts(s, org_id=org, note_id=note_id)]
        rows = await s.execute(
            select(BlobSource.blob_id).where(
                or_(
                    and_(BlobSource.source_kind == "note_part", BlobSource.source_id.in_(part_ids)),
                    # The title is a source of its own (docs/adr/0133).
                    and_(
                        BlobSource.source_kind == "note_title",
                        BlobSource.source_id == str(note_id),
                    ),
                )
            )
        )
        return set(rows.scalars().all())


async def _write(
    org: uuid.UUID,
    user: uuid.UUID,
    text: str,
    *,
    project: uuid.UUID | None,
    tags: list[uuid.UUID],
    sources: list[tuple[str, str]] | None = None,
) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        blob = await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            text_body=text,
            operation_id=f"pm-w-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            tag_ids=tags,
            sources=sources or (),
        )
        return blob.id


async def test_a_project_search_returns_its_note_task_and_blobs_and_nothing_else(
    _embedder: None,
) -> None:
    """The measurement, as a test. Four shapes belong to project A: a note
    (scalar perimeter), a task (NULL perimeter, project tag), a blob written
    with the project as its perimeter, and a blob written with the project
    only as a tag. Project B holds one of each shape too, under the same
    token, so a filter that matched on the token or on the NULL perimeter
    alone would be caught."""
    org, user = await _org()
    a, b = await _projects(org, user)
    word = _token()
    ids: dict[uuid.UUID, set[uuid.UUID]] = {a: set(), b: set()}
    for project in (a, b):
        async with tenant_session(str(org), str(user)) as s:
            task = await tk.create_task(
                s, org_id=org, actor_id=user, title=f"task {word}", tag_ids=[project]
            )
            note = await nt.create_note(
                s,
                org_id=org,
                actor_id=user,
                kind=NoteKind.text,
                project_id=project,
                text=f"note {word}",
            )
        ids[project].add(await _task_blob(org, user, task.id))
        ids[project] |= await _note_blobs(org, user, note.id)
        ids[project].add(await _write(org, user, f"scalar {word}", project=project, tags=[]))
        ids[project].add(await _write(org, user, f"tagged {word}", project=None, tags=[project]))

    found_a = await _search(org, user, a, word)
    found_b = await _search(org, user, b, word)

    assert found_a == ids[a]
    assert found_b == ids[b]


async def test_write_refuses_a_project_tag_that_contradicts_the_perimeter(
    _embedder: None,
) -> None:
    """A blob whose scalar names one project and whose tag names another has
    no answer to "which project is this": under membership it would be in
    both. Refused, naming both, rather than stored."""
    org, user = await _org()
    a, b = await _projects(org, user)
    with pytest.raises(UnprocessableError) as caught:
        await _write(org, user, "contradiction", project=a, tags=[b])
    assert caught.value.code is MessageCode.MEMORY_PROJECT_TAG_MISMATCH


async def test_write_refuses_two_project_tags(_embedder: None) -> None:
    """Two project tags are two answers to one question, the same refusal
    tasks and notes give (docs/adr/0003)."""
    org, user = await _org()
    a, b = await _projects(org, user)
    with pytest.raises(UnprocessableError) as caught:
        await _write(org, user, "two projects", project=None, tags=[a, b])
    assert caught.value.code is MessageCode.MEMORY_PROJECT_TAG_MISMATCH


async def test_write_accepts_the_tag_of_its_own_project(_embedder: None) -> None:
    """Agreement is not a contradiction: the scalar and the tag naming the
    same project is the shape a careful caller writes."""
    org, user = await _org()
    a, _b = await _projects(org, user)
    word = _token()
    blob = await _write(org, user, f"agree {word}", project=a, tags=[a])
    assert blob in await _search(org, user, a, word)


async def test_a_task_moved_to_another_project_leaves_the_old_one(_embedder: None) -> None:
    """The move rewrites the task's tags and not its text, so the content
    hash is unchanged and the index resync short-circuits: the blob kept the
    tag of the project the task left. Harmless while the filter ignored
    tags; under membership it would keep the task visible in a project it is
    no longer in."""
    org, user = await _org()
    a, b = await _projects(org, user)
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[a])
    blob = await _task_blob(org, user, task.id)
    async with tenant_session(str(org), str(user)) as s:
        await tk.attach_tag(s, org_id=org, actor_id=user, task_id=task.id, tag_id=b)

    async with tenant_session(str(org), str(user)) as s:
        blob_tags = set(
            (await s.execute(select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == blob)))
            .scalars()
            .all()
        )
    assert a not in blob_tags
    assert b in blob_tags
    assert blob not in await _search(org, user, a, word)
    assert blob in await _search(org, user, b, word)


async def test_a_note_moved_to_another_project_leaves_the_old_one(_embedder: None) -> None:
    """Asked for by mycelium-8a: ingest routing moves notes between projects,
    and a moved note must not stay visible in the old one through a tag."""
    org, user = await _org()
    a, b = await _projects(org, user)
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=a, text=word
        )
    blobs = await _note_blobs(org, user, note.id)
    async with tenant_session(str(org), str(user)) as s:
        await nt.attach_tag(s, org_id=org, actor_id=user, note_id=note.id, tag_id=b)

    assert blobs.isdisjoint(await _search(org, user, a, word))
    assert blobs <= await _search(org, user, b, word)


async def test_a_note_blob_follows_its_note_out_of_a_project_and_to_another_client(
    _embedder: None,
) -> None:
    """A note's blobs carry its client and project tags. Taken out of its
    project, the note goes back to the personal perimeter without the
    project's tag (else the membership filter would still admit it); and
    when its project moves to another client, the blobs' client tag moves
    with the note's."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        first = await taxonomy.create_client(
            s, org_id=org, actor_id=user, name="One", profile=taxonomy.ClientInput(legal_name="O")
        )
        second = await taxonomy.create_client(
            s, org_id=org, actor_id=user, name="Two", profile=taxonomy.ClientInput(legal_name="T")
        )
        project = await taxonomy.create_project(
            s, org_id=org, actor_id=user, name="Carried", client_tag_id=first.id
        )
        kept = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=project.id, text=_token()
        )
        left = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=project.id, text=_token()
        )
    kept_blobs = await _note_blobs(org, user, kept.id)
    left_blobs = await _note_blobs(org, user, left.id)
    async with tenant_session(str(org), str(user)) as s:
        await nt.detach_tag(s, org_id=org, actor_id=user, note_id=left.id, tag_id=project.id)
    for blob in left_blobs:
        assert project.id not in await _blob_tags(org, user, blob)
    async with tenant_session(str(org), str(user)) as s:
        await taxonomy.reassign_project_client(
            s, org_id=org, actor_id=user, project_tag_id=project.id, new_client_tag_id=second.id
        )
    for blob in kept_blobs:
        tags = await _blob_tags(org, user, blob)
        assert {second.id, project.id} <= tags
        assert first.id not in tags


async def test_an_erased_blob_stays_out_of_its_project(_embedder: None) -> None:
    """Asked for by mycelium-8a: a blob erased through its provenance stays
    invisible under the membership predicate, whatever tag it carried."""
    org, user = await _org()
    a, _b = await _projects(org, user)
    word = _token()
    source = ("manual", str(uuid.uuid4()))
    blob = await _write(org, user, word, project=None, tags=[a], sources=[source])
    assert blob in await _search(org, user, a, word)
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.gdpr_erase(
            s, org_id=org, actor_id=user, source_kind=source[0], source_id=source[1]
        )

    assert blob not in await _search(org, user, a, word)


async def _blob_tags(org: uuid.UUID, user: uuid.UUID, blob: uuid.UUID) -> set[uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        return set(
            (await s.execute(select(MemoryBlobTag.tag_id).where(MemoryBlobTag.blob_id == blob)))
            .scalars()
            .all()
        )


async def test_a_task_blob_gains_a_new_tag_and_keeps_one_curated_by_hand(
    _embedder: None,
) -> None:
    """The same resync, on the other writers of ``task_tags``: a tag
    attached to the task reaches its blob. Facets are only added: a tag
    attached to the blob by hand survives a change of the task's tags, since
    the row does not say whether it was inherited or curated (the rule the
    note indexer already followed)."""
    org, user = await _org()
    a, _b = await _projects(org, user)
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[a])
        facet = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="urgent-ish"
        )
        curated = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="by-hand"
        )
    blob = await _task_blob(org, user, task.id)
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.attach_blob_tag(
            s, org_id=org, actor_id=user, blob_id=blob, tag_id=curated.id
        )
    async with tenant_session(str(org), str(user)) as s:
        await tk.attach_tag(s, org_id=org, actor_id=user, task_id=task.id, tag_id=facet.id)
    tags = await _blob_tags(org, user, blob)
    assert {facet.id, curated.id, a} <= tags


async def test_tagging_a_blob_by_hand_refuses_a_second_project(_embedder: None) -> None:
    """``attach_blob_tag`` is the other door that writes a blob's tags, and
    it applies the rule ``write_blob`` applies: a task blob tagged A is not
    given B, and a note blob written in A is not given B either."""
    org, user = await _org()
    a, b = await _projects(org, user)
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[a])
    task_blob = await _task_blob(org, user, task.id)
    scoped = await _write(org, user, _token(), project=a, tags=[])
    for blob in (task_blob, scoped):
        with pytest.raises(UnprocessableError) as err:
            async with tenant_session(str(org), str(user)) as s:
                await memory_svc.attach_blob_tag(
                    s, org_id=org, actor_id=user, blob_id=blob, tag_id=b
                )
        assert err.value.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.attach_blob_tag(s, org_id=org, actor_id=user, blob_id=scoped, tag_id=a)
    assert a in await _blob_tags(org, user, scoped)


async def test_a_task_blob_follows_its_project_to_another_client(_embedder: None) -> None:
    """``rebind_project_client`` re-tags every task of a project in one
    statement; their blobs follow in the same transaction, and keep the
    memory-channel tag that is not one of the task's."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        first = await taxonomy.create_client(
            s, org_id=org, actor_id=user, name="First", profile=taxonomy.ClientInput(legal_name="F")
        )
        second = await taxonomy.create_client(
            s,
            org_id=org,
            actor_id=user,
            name="Second",
            profile=taxonomy.ClientInput(legal_name="S"),
        )
        project = await taxonomy.create_project(
            s, org_id=org, actor_id=user, name="Moving", client_tag_id=first.id
        )
        task = await tk.create_task(
            s, org_id=org, actor_id=user, title=_token(), tag_ids=[project.id]
        )
    blob = await _task_blob(org, user, task.id)
    before = await _blob_tags(org, user, blob)
    assert first.id in before
    async with tenant_session(str(org), str(user)) as s:
        await taxonomy.reassign_project_client(
            s, org_id=org, actor_id=user, project_tag_id=project.id, new_client_tag_id=second.id
        )

    after = await _blob_tags(org, user, blob)
    assert first.id not in after
    assert {second.id, project.id} <= after
    assert len(after) == len(before)
