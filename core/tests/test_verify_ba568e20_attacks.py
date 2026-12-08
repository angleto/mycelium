"""Adversarial verification of task ba568e20 (ADR-0114), written by a verifier
that is not the author.

Claims attacked: the project filter is one membership predicate read by every
retrieval branch; a project filter never widens what a caller reads; a blob
names at most one project, enforced on ``write_blob`` and ``attach_blob_tag``.

Tests named ``test_red_*`` encode a claim and fail on 2.6 at 5f785844: they are
the defects of the verification report. The others pin observed behaviour
(what held, or a documented limit) so a later change to it is visible.

Same DB shape as ``test_memory_project_membership``: each step runs in its own
``tenant_session`` (the task and note indexes flush at teardown), FakeEmbedder,
one token per test that no other row contains.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.memory_blob import MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.user import User
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tk
from mycelium_core.services import taxonomy
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member
from mycelium_core.services.retrieval.types import ProjectScope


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
    return "zv" + uuid.uuid4().hex[:12]


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="VB")
    return r.org_id, r.user_id


async def _project(org: uuid.UUID, user: uuid.UUID, name: str) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (await taxonomy.create_project(s, org_id=org, actor_id=user, name=name)).id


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
            operation_id=f"vb-w-{uuid.uuid4().hex[:8]}",
            namespace="agent",
            tag_ids=tags,
            sources=sources or (),
        )
        return blob.id


async def _search(
    org: uuid.UUID,
    user: uuid.UUID,
    project: ProjectScope,
    query: str,
) -> dict[uuid.UUID, dict[str, float]]:
    async with tenant_session(str(org), str(user)) as s:
        hits = await memory_svc.retrieve(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            query=query,
            operation_id=f"vb-{uuid.uuid4().hex[:8]}",
            limit=100,
            humus=False,
        )
        return {h.blob.id: dict(h.scores_by_stage) for h in hits}


async def _task_blob(org: uuid.UUID, user: uuid.UUID, task_id: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (
            await s.execute(
                select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == task_id)
            )
        ).scalar_one()


async def _project_tags_of(org: uuid.UUID, user: uuid.UUID, blob: uuid.UUID) -> set[uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        return set(
            (
                await s.execute(
                    select(MemoryBlobTag.tag_id)
                    .join(Tag, Tag.id == MemoryBlobTag.tag_id)
                    .where(MemoryBlobTag.blob_id == blob, Tag.kind == TagKind.project)
                )
            )
            .scalars()
            .all()
        )


async def _note_blob(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (
            await s.execute(
                select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.note_id == note_id)
            )
        ).scalar_one()


# --------------------------------------------------------------- a. predicate


async def test_the_membership_matrix_in_every_shape_and_both_branches(
    _embedder: None,
) -> None:
    """Every blob shape, two projects, one token. A project filter returns
    exactly its members; ``None`` returns the NULL perimeter tagged or not;
    ANY_PROJECT returns all. The query is the exact text of every blob, so
    both the lexical and the dense branch admit every row they are allowed
    to see: a non-member leaking through either branch would show."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task_p = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[p])
        task_q = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[q])
    shapes = {
        "scalar_p": await _write(org, user, word, project=p, tags=[]),
        "tag_p_null": await _write(org, user, word, project=None, tags=[p]),
        "both_p": await _write(org, user, word, project=p, tags=[p]),
        "none": await _write(org, user, word, project=None, tags=[]),
        "scalar_q": await _write(org, user, word, project=q, tags=[]),
        "tag_q_null": await _write(org, user, word, project=None, tags=[q]),
        "task_p": await _task_blob(org, user, task_p.id),
        "task_q": await _task_blob(org, user, task_q.id),
    }
    members_p = {shapes[k] for k in ("scalar_p", "tag_p_null", "both_p", "task_p")}
    members_q = {shapes[k] for k in ("scalar_q", "tag_q_null", "task_q")}
    null_perimeter = {shapes[k] for k in ("tag_p_null", "none", "tag_q_null", "task_p", "task_q")}

    found_p = await _search(org, user, p, word)
    found_q = await _search(org, user, q, word)
    found_null = await _search(org, user, None, word)
    found_any = await _search(org, user, memory_svc.ANY_PROJECT, word)

    assert set(found_p) == members_p
    assert set(found_q) == members_q
    assert set(found_null) == null_perimeter
    assert set(found_any) == set(shapes.values())
    # Both branches ran on the filtered search (not a lexical-only pass that
    # would leave the dense predicate untested).
    stages = {k for scores in found_p.values() for k in scores}
    assert "semantic" in stages, stages


async def test_another_workspace_cannot_reach_a_project_by_its_id(_embedder: None) -> None:
    """A project id is a tag id, and tag ids are global uuids. A member of
    another workspace who knows P's id neither reads P's members by filtering
    on it, nor plants P's tag on a blob of their own (the tag is invisible to
    them and is dropped from ``write_blob``, refused by ``attach_blob_tag``)."""
    org, user = await _org()
    p = await _project(org, user, "P")
    word = _token()
    mine = await _write(org, user, word, project=None, tags=[p])
    other_org, other_user = await _org()
    theirs = await _write(other_org, other_user, word, project=None, tags=[p])

    assert set(await _search(other_org, other_user, p, word)) == set()
    assert await _project_tags_of(other_org, other_user, theirs) == set()
    with pytest.raises(DomainError):
        async with tenant_session(str(other_org), str(other_user)) as s:
            await memory_svc.attach_blob_tag(
                s, org_id=other_org, actor_id=other_user, blob_id=theirs, tag_id=p
            )
    assert set(await _search(org, user, p, word)) == {mine}


# ----------------------------------------------------------- b. access boundary


async def test_a_guest_reads_no_memory_with_or_without_a_project_filter(
    _embedder: None,
) -> None:
    """There is no project-scoped token and no per-project membership in this
    codebase (ADR-0101: the workspace is the reading boundary), so the only
    narrower reader is a guest. Retrieval requires ``member``; the project
    filter must not be a way around it."""
    org, owner = await _org()
    p = await _project(org, owner, "P")
    word = _token()
    await _write(org, owner, word, project=None, tags=[p])
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="G")
        email = (await s.execute(select(User.email).where(User.id == r.user_id))).scalar_one()
    async with tenant_session(str(org), str(owner)) as s:
        await add_member(s, org_id=org, actor_id=owner, email=email, role="guest")
    for scope in (p, None, memory_svc.ANY_PROJECT):
        with pytest.raises(DomainError):
            await _search(org, r.user_id, scope, word)


# ----------------------------------------------------------------- c. refusal


async def test_red_two_overlapping_hand_taggings_put_a_blob_in_two_projects(
    _embedder: None,
) -> None:
    """Claim: a blob names at most one project; ``attach_blob_tag`` refuses
    a second. The refusal reads the blob's committed tags and then inserts,
    with no lock on the blob and no constraint in the database. Two requests
    that overlap (two workers, two pods, an agent and a person) are modelled
    exactly by two open transactions: A tags P and has not committed yet; B
    tags Q, reads "no project", inserts. Neither blocks the other (different
    primary keys; the FK takes KEY SHARE on the blob row, which does not
    conflict). Both commit.

    Deterministic on purpose: an ``asyncio.gather`` of N sessions in one
    process does not show it, because the first coroutine's SQLAlchemy
    compile work runs ahead of the others on the single event loop and its
    commit lands before their read (measured: 1 ok, 7 refused, no DB lock
    wait in ``pg_locks``). That is an artefact of one process, not a lock."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[])

    async with tenant_session(str(org), str(user)) as a:
        await memory_svc.attach_blob_tag(a, org_id=org, actor_id=user, blob_id=blob, tag_id=p)
        async with tenant_session(str(org), str(user)) as b:
            await memory_svc.attach_blob_tag(b, org_id=org, actor_id=user, blob_id=blob, tag_id=q)

    landed = await _project_tags_of(org, user, blob)
    assert len(landed) <= 1, f"blob is in {len(landed)} projects: {landed}"


async def test_red_a_hand_tag_overlapping_a_note_move_contradicts_the_scalar(
    _embedder: None,
) -> None:
    """The other half of the rule under the same overlap. A note at the
    personal perimeter: A tags its blob Q by hand (the check reads
    ``project_id IS NULL`` and accepts) and has not committed; B moves the
    note into P (``rescope_note_blobs`` sets the scalar to P, then
    ``sync_note_blob_tags`` removes the structural tags the note lacks, but
    cannot see A's uncommitted row). B commits, then A. The blob ends with
    scalar P and tag Q, the state ``memory.project_tag_mismatch`` refuses.
    Under the predicate it is a member of P only (the scalar wins), so the
    tag is a silent contradiction; a later ``attach_blob_tag`` of any tag
    on that blob is then refused (see the legacy-blob test).

    Also observed non-deterministically with an ``asyncio.Barrier`` between
    the two sessions: 2 of 6 rounds ended in this state."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=None, text=_token()
        )
    blob = await _note_blob(org, user, note.id)

    async with tenant_session(str(org), str(user)) as a:
        await memory_svc.attach_blob_tag(a, org_id=org, actor_id=user, blob_id=blob, tag_id=q)
        async with tenant_session(str(org), str(user)) as b:
            await nt.attach_tag(b, org_id=org, actor_id=user, note_id=note.id, tag_id=p)

    async with tenant_session(str(org), str(user)) as s:
        scalar = (
            await s.execute(select(MemoryBlob.project_id).where(MemoryBlob.id == blob))
        ).scalar_one()
    tags = await _project_tags_of(org, user, blob)
    assert not (scalar == p and q in tags), f"scalar={scalar} project tags={tags}"


async def test_there_is_no_database_constraint_behind_the_refusal(_embedder: None) -> None:
    """The rule lives only in the service: the app role inserts a second
    project tag on a blob directly and the database accepts it."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    async with tenant_session(str(org), str(user)) as s:
        s.add(MemoryBlobTag(blob_id=blob, org_id=org, tag_id=q))
        await s.flush()
    assert await _project_tags_of(org, user, blob) == {p, q}


async def test_a_hand_tagged_project_on_a_personal_note_blob_is_dropped_when_the_note_moves(
    _embedder: None,
) -> None:
    """The sequential version of the race above holds: tagged Q by hand at
    the personal perimeter, then moved into P, the blob ends scalar P with
    tag P only (the note sync removes a structural tag the note lacks)."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=None, text=_token()
        )
    blob = await _note_blob(org, user, note.id)
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.attach_blob_tag(s, org_id=org, actor_id=user, blob_id=blob, tag_id=q)
    async with tenant_session(str(org), str(user)) as s:
        await nt.attach_tag(s, org_id=org, actor_id=user, note_id=note.id, tag_id=p)
    assert await _project_tags_of(org, user, blob) == {p}


async def test_a_blob_written_from_tasks_of_two_projects_is_refused(_embedder: None) -> None:
    """The inherited door: ``sources`` naming tasks of two projects would
    give the blob both project tags. Refused (by design of decision 3)."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    async with tenant_session(str(org), str(user)) as s:
        tp = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[p])
        tq = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[q])
    with pytest.raises(UnprocessableError) as err:
        await _write(
            org,
            user,
            _token(),
            project=None,
            tags=[],
            sources=[("task", str(tp.id)), ("task", str(tq.id))],
        )
    assert err.value.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH


# ------------------------------------------------------------- d. existing data


async def test_a_blob_derived_from_a_task_stays_in_the_project_the_task_left(
    _embedder: None,
) -> None:
    """Observation. ``write_blob(sources=[task])`` copies the task's project
    tag onto an agent blob; the resync of decision 4 follows only the task's
    own index blob (``TaskIndexPointer``), so when the task moves from P to
    Q the derived blob stays a member of P and never becomes one of Q."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[p])
    derived = await _write(org, user, word, project=None, tags=[], sources=[("task", str(task.id))])
    async with tenant_session(str(org), str(user)) as s:
        await tk.attach_tag(s, org_id=org, actor_id=user, task_id=task.id, tag_id=q)
    assert derived in await _search(org, user, p, word)
    assert derived not in await _search(org, user, q, word)


async def test_a_task_moved_before_the_fix_is_still_filed_under_its_old_project(
    _embedder: None,
) -> None:
    """Observation on existing data. Before 5f785844 a task move left the
    blob's old project tag in place (the defect decision 4 fixes). The
    state is reproduced by moving the task's junction row without the new
    sync, as the old code did. Nothing in the delivery resyncs blobs written
    before it: such a task is returned under the project it left and not
    under the one it is in, until its tags change again."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[p])
    blob = await _task_blob(org, user, task.id)
    async with tenant_session(str(org), str(user)) as s:  # the pre-fix move: junction only
        row = (
            await s.execute(select(TaskTag).where(TaskTag.task_id == task.id, TaskTag.tag_id == p))
        ).scalar_one()
        row.tag_id = q
    assert blob in await _search(org, user, p, word)
    assert blob not in await _search(org, user, q, word)


async def test_a_legacy_blob_in_two_projects_blocks_even_an_unrelated_facet(
    _embedder: None,
) -> None:
    """Observation on existing data. A blob that already carries two project
    tags is a member of both (ADR-0114 consequences). The refusal then fires
    on ANY later ``attach_blob_tag`` to it, a generic facet included, since
    the check reads ``current | {tag}``: the legacy blob cannot be curated
    until someone repairs it by hand, and the error names a rule the caller
    did not break."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    blob = await _write(org, user, word, project=None, tags=[p])
    async with tenant_session(str(org), str(user)) as s:
        s.add(MemoryBlobTag(blob_id=blob, org_id=org, tag_id=q))
    async with tenant_session(str(org), str(user)) as s:
        facet = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="facet"
        )
    assert blob in await _search(org, user, p, word)
    assert blob in await _search(org, user, q, word)
    with pytest.raises(UnprocessableError):
        async with tenant_session(str(org), str(user)) as s:
            await memory_svc.attach_blob_tag(
                s, org_id=org, actor_id=user, blob_id=blob, tag_id=facet.id
            )
    async with tenant_session(str(org), str(user)) as s:
        n = (
            await s.execute(
                select(func.count()).select_from(MemoryBlobTag).where(MemoryBlobTag.blob_id == blob)
            )
        ).scalar_one()
    assert n == 2


# ------------------------------------------------------ a. the unified search


async def _unified(
    org: uuid.UUID, user: uuid.UUID, project: uuid.UUID | None, query: str, scope: str
) -> list[tuple[str, uuid.UUID]]:
    from mycelium_core.services import task_search

    async with tenant_session(str(org), str(user)) as s:
        hits, _meta = await task_search.search_unified_with_meta(
            s,
            org_id=org,
            actor_id=user,
            project_id=project,
            query=query,
            kinds=["task", "blob", "note"],
            tag_ids=[],
            channel_keys=[],
            limit=50,
            include_archived=False,
            include_deleted=False,
            operation_id=f"vb-u-{uuid.uuid4().hex[:8]}",
            task_scope=scope,
        )
        return [(h.kind, h.blob_id) for h in hits]


async def test_the_unified_task_branch_scoped_to_a_project_returns_its_tasks_only(
    _embedder: None,
) -> None:
    """The task branch now passes the project as its perimeter instead of
    ANDing the tag: with ``task_scope='project'`` it returns the tasks of P
    and none of Q, and a project-scoped note of P is a note hit."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        tp = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[p])
        tq = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[q])
    bp, bq = await _task_blob(org, user, tp.id), await _task_blob(org, user, tq.id)
    hits = await _unified(org, user, p, word, "project")
    assert ("task", bp) in hits
    assert all(b != bq for _k, b in hits)


async def test_an_archived_task_of_the_project_comes_back_as_an_opaque_blob(
    _embedder: None,
) -> None:
    """Observation. The unified search drops an archived task (or one that
    fails a due/assignee/state facet) from its task branch, but its blob
    branch does not apply those filters. Before ADR-0114 a project-scoped
    blob branch could not reach a task blob (NULL perimeter); now it admits
    every task blob of the project, so the hidden task returns as
    ``kind='blob'``. The unscoped search (blob branch on ANY_PROJECT) did
    this before; the scoped one now does too."""
    org, user = await _org()
    p = await _project(org, user, "P")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=word, tag_ids=[p])
    async with tenant_session(str(org), str(user)) as s:
        await tk.archive_task(
            s, org_id=org, actor_id=user, task_id=task.id, expected_version=task.version
        )
    blob = await _task_blob(org, user, task.id)
    scoped = await _unified(org, user, p, word, "org")
    unscoped = await _unified(org, user, None, word, "org")
    assert ("blob", blob) in scoped
    assert ("blob", blob) in unscoped
