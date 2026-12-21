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

import asyncio
import importlib.util
import os
import time
import uuid
from collections.abc import Awaitable, Callable, Iterator
from pathlib import Path
from types import ModuleType

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, get_engine, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob, MemoryBlobTag
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.models.task_tag import TaskTag
from mycelium_core.models.user import User
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import task_search, taxonomy
from mycelium_core.services import tasks as tk
from mycelium_core.services.auth import signup
from mycelium_core.services.memberships import add_member
from mycelium_core.services.retrieval.types import ProjectScope

_ROOT = Path(__file__).resolve().parents[2]


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _migration_0081() -> ModuleType:
    path = next((_ROOT / "core" / "migrations" / "versions").glob("0081_*.py"))
    spec = importlib.util.spec_from_file_location("m0081", path)
    assert spec is not None and spec.loader is not None
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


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


async def _blocked_by(pid: int) -> bool:
    """Whether a backend waits on a lock ``pid`` holds, read in a
    transaction of its own.

    Not one probe transaction for the whole wait: ``pg_stat_activity`` is
    read once per transaction and cached until it ends
    (``stats_fetch_consistency = cache``, the default). Measured on the test
    database: a backend opened after the first read is not in the second
    read of the same transaction, and is after ``pg_stat_clear_snapshot()``.
    A probe opened before the second request reached its lock never saw it
    wait, and the overlap failed after 10 s with the second request queued
    on the first (task d146a677: 4 of 30 CI attempts on 15 December 2026,
    with and without the change first suspected). Delaying the second
    request 0.5 s fails the old probe and passes this one.
    """
    async with admin_session() as probe:
        n = (
            await probe.execute(
                text(
                    "SELECT count(*) FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid))"
                ),
                {"pid": pid},
            )
        ).scalar_one()
    return bool(n)


async def _what_waits(
    probe: AsyncSession, a_pid: int, started: float, second: asyncio.Task[None]
) -> str:
    """What every other backend of this database is doing, for the message
    of a failed overlap: a verdict on time alone says nothing of whether the
    second request was slow, queued on the pool, or waiting on a lock the
    first does not hold."""
    rows = (
        await probe.execute(
            text(
                "SELECT pid, state, wait_event_type, wait_event,"
                "       round(extract(epoch FROM clock_timestamp() - query_start)::numeric, 2),"
                "       pg_blocking_pids(pid), left(query, 100)"
                " FROM pg_stat_activity"
                " WHERE datname = current_database() AND pid <> pg_backend_pid()"
            )
        )
    ).all()
    load = os.getloadavg()
    # ``Task.print_stack`` gives one frame for a suspended coroutine; the
    # chain of awaits below it is where the second request actually waits.
    where, coro = [], second.get_coro()
    while coro is not None:
        frame = getattr(coro, "cr_frame", None) or getattr(coro, "gi_frame", None)
        if frame is None:
            where.append(repr(coro)[:80])
            break
        where.append(
            f"{Path(frame.f_code.co_filename).name}:{frame.f_lineno} {frame.f_code.co_name}"
        )
        coro = getattr(coro, "cr_await", None) or getattr(coro, "gi_yieldfrom", None)
    return (
        f"after {time.monotonic() - started:.1f} s, first is pid {a_pid}, "
        f"load {load[0]:.1f}, pool {get_engine().pool.status()}, "
        f"backends: {[tuple(r) for r in rows]}, second awaits at: {' > '.join(where)}"
    )


async def _overlap(
    first: Callable[[AsyncSession], Awaitable[None]],
    second: Callable[[], Awaitable[None]],
    org: uuid.UUID,
    user: uuid.UUID,
) -> BaseException | None:
    """Two overlapping requests, the second starting while the first has
    written and not committed.

    The first runs in an open session; the second is started as its own task
    and the first commits only once the second is either finished or waiting
    on a lock the first holds (``pg_blocking_pids``), then the second is
    awaited. Returns what the second raised, if anything.

    Amended by the correction of task ba568e20. The verification wrote the
    overlap as two NESTED sessions in one coroutine: the inner one had to
    finish before the outer could commit. Any fix that serialises the two
    writes (a lock on the blob, the unique index, a trigger that reads under
    a lock) makes the inner wait for the outer, which waits for the inner:
    measured on 2026-12-09, both tests hung until killed at 60 s with the
    second backend in ``Lock/transactionid``, blocked by the first's pid.
    The overlap is the same here; only the waiting is allowed to happen.
    The assertions are the verification's, unchanged.
    """
    async with tenant_session(str(org), str(user)) as a:
        await first(a)
        a_pid = (await a.execute(select(func.pg_backend_pid()))).scalar_one()
        started = time.monotonic()
        b = asyncio.create_task(second())
        for _ in range(200):
            if b.done() or await _blocked_by(a_pid):
                break
            await asyncio.sleep(0.05)
        else:
            async with admin_session() as probe:
                raise AssertionError(
                    "the second request neither finished nor waited on the first; "
                    + await _what_waits(probe, a_pid, started, b)
                )
    try:
        await b
    except Exception as exc:  # what the second request did is the result
        return exc
    return None


async def test_red_two_overlapping_hand_taggings_put_a_blob_in_two_projects(
    _embedder: None,
) -> None:
    """Claim: a blob names at most one project; ``attach_blob_tag`` refuses
    a second. The refusal reads the blob's committed tags and then inserts,
    with no lock on the blob and no constraint in the database. Two requests
    that overlap (two workers, two pods, an agent and a person): A tags P and
    has not committed yet; B tags Q, reads "no project", inserts. Neither
    blocks the other (different primary keys; the FK takes KEY SHARE on the
    blob row, which does not conflict). Both commit.

    Deterministic on purpose: an ``asyncio.gather`` of N sessions in one
    process does not show it, because the first coroutine's SQLAlchemy
    compile work runs ahead of the others on the single event loop and its
    commit lands before their read (measured: 1 ok, 7 refused, no DB lock
    wait in ``pg_locks``). That is an artefact of one process, not a lock.

    After the correction B waits on the blob's lock, reads A's tag, and is
    refused with the readable error."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[])

    async def tag_p(a: AsyncSession) -> None:
        await memory_svc.attach_blob_tag(a, org_id=org, actor_id=user, blob_id=blob, tag_id=p)

    async def tag_q() -> None:
        async with tenant_session(str(org), str(user)) as b:
            await memory_svc.attach_blob_tag(b, org_id=org, actor_id=user, blob_id=blob, tag_id=q)

    second = await _overlap(tag_p, tag_q, org, user)

    landed = await _project_tags_of(org, user, blob)
    assert len(landed) <= 1, f"blob is in {len(landed)} projects: {landed}"
    assert isinstance(second, UnprocessableError), second
    assert second.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    assert str(p) in second.params["project_tags"]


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
    the two sessions: 2 of 6 rounds ended in this state.

    After the correction the move waits on the blob's lock, sees A's tag,
    and removes it as a structural tag the note does not carry."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=None, text=_token()
        )
    blob = await _note_blob(org, user, note.id)

    async def tag_q(a: AsyncSession) -> None:
        await memory_svc.attach_blob_tag(a, org_id=org, actor_id=user, blob_id=blob, tag_id=q)

    async def move_to_p() -> None:
        async with tenant_session(str(org), str(user)) as b:
            await nt.attach_tag(b, org_id=org, actor_id=user, note_id=note.id, tag_id=p)

    second = await _overlap(tag_q, move_to_p, org, user)
    assert second is None, second

    async with tenant_session(str(org), str(user)) as s:
        scalar = (
            await s.execute(select(MemoryBlob.project_id).where(MemoryBlob.id == blob))
        ).scalar_one()
    tags = await _project_tags_of(org, user, blob)
    assert not (scalar == p and q in tags), f"scalar={scalar} project tags={tags}"
    assert (scalar, tags) == (p, {p})


async def test_a_hand_tag_written_while_a_note_moves_waits_and_is_refused(
    _embedder: None,
) -> None:
    """The same overlap in the other order: the move holds the blob, the
    hand tag waits for it, then reads scalar P and is refused for naming Q.
    Added by the correction of task ba568e20."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    async with tenant_session(str(org), str(user)) as s:
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, project_id=None, text=_token()
        )
    blob = await _note_blob(org, user, note.id)

    async def move_to_p(a: AsyncSession) -> None:
        await nt.attach_tag(a, org_id=org, actor_id=user, note_id=note.id, tag_id=p)

    async def tag_q() -> None:
        async with tenant_session(str(org), str(user)) as b:
            await memory_svc.attach_blob_tag(b, org_id=org, actor_id=user, blob_id=blob, tag_id=q)

    second = await _overlap(move_to_p, tag_q, org, user)
    assert isinstance(second, UnprocessableError), second
    # Refused by the service's own check, which read the move under the
    # blob's lock and names the project; the database's backstop alone
    # would have refused it too, naming neither.
    assert second.params["project_id"] == str(p)
    assert await _project_tags_of(org, user, blob) == {p}


async def test_a_hand_tag_written_while_a_source_task_moves_is_replaced_by_the_move(
    _embedder: None,
) -> None:
    """The overlap on a blob derived from tasks. Its sources are in P and in
    R, so it names no project (``sync_task_blob_tags``). A tags it Q by hand
    and has not committed; B moves the R task into P, so the sources agree on
    P. The move waits for A, then removes Q as a structural tag its sources
    do not give it and writes P. Without the wait the move's insert of P met
    A's Q on the unique index, and the MOVE was refused for a tag it never
    wrote. A task blob cannot show this: a task always has a project, so a
    second one by hand is refused whatever the timing. Added by the
    correction of task ba568e20."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    r = await _project(org, user, "R")
    async with tenant_session(str(org), str(user)) as s:
        in_p = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[p])
        in_r = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[r])
    blob = await _write(
        org, user, _token(), project=None, tags=[], sources=[("task", str(in_p.id))]
    )
    async with tenant_session(str(org), str(user)) as s:
        s.add(BlobSource(blob_id=blob, org_id=org, source_kind="task", source_id=str(in_r.id)))
        await s.flush()
        await task_search.sync_task_blob_tags(s, task_ids=[in_r.id])
    assert await _project_tags_of(org, user, blob) == set()

    async def tag_q(a: AsyncSession) -> None:
        await memory_svc.attach_blob_tag(a, org_id=org, actor_id=user, blob_id=blob, tag_id=q)

    async def move_to_p() -> None:
        async with tenant_session(str(org), str(user)) as b:
            await tk.attach_tag(b, org_id=org, actor_id=user, task_id=in_r.id, tag_id=p)

    second = await _overlap(tag_q, move_to_p, org, user)
    assert second is None, second
    assert await _project_tags_of(org, user, blob) == {p}


async def test_the_database_refuses_a_second_project_written_around_the_service(
    _embedder: None,
) -> None:
    """Inverted by the correction of task ba568e20. The verification pinned
    that the rule lived only in the service: the app role inserted a second
    project tag on a blob directly and the database accepted it
    (``test_there_is_no_database_constraint_behind_the_refusal``). The rule
    is now in the database (migration 0081): the same insert is refused,
    and so is a scalar set against the blob's project tag, each as
    ``memory.project_tag_mismatch``."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(UnprocessableError) as err:
        async with tenant_session(str(org), str(user)) as s:
            s.add(MemoryBlobTag(blob_id=blob, org_id=org, tag_id=q))
            await s.flush()
    assert err.value.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    assert await _project_tags_of(org, user, blob) == {p}
    with pytest.raises(UnprocessableError) as err:
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                MemoryBlob.__table__.update()
                .where(MemoryBlob.__table__.c.id == blob)
                .values(project_id=q)
            )
    assert err.value.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    async with tenant_session(str(org), str(user)) as s:
        scalar = (
            await s.execute(select(MemoryBlob.project_id).where(MemoryBlob.id == blob))
        ).scalar_one()
    assert scalar is None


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


async def test_a_blob_derived_from_a_task_follows_it_to_another_project(
    _embedder: None,
) -> None:
    """Inverted by the correction of task ba568e20. The verification
    observed that ``write_blob(sources=[task])`` copies the task's project
    tag onto an agent blob and the resync followed only the task's own
    index blob, so when the task moved from P to Q the derived blob stayed
    a member of P (``test_a_blob_derived_from_a_task_stays_in_the_project_the_task_left``).
    The sync now follows the blobs derived from the task too."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    async with tenant_session(str(org), str(user)) as s:
        task = await tk.create_task(s, org_id=org, actor_id=user, title=_token(), tag_ids=[p])
    derived = await _write(org, user, word, project=None, tags=[], sources=[("task", str(task.id))])
    async with tenant_session(str(org), str(user)) as s:
        await tk.attach_tag(s, org_id=org, actor_id=user, task_id=task.id, tag_id=q)
    assert derived not in await _search(org, user, p, word)
    assert derived in await _search(org, user, q, word)


async def test_a_task_moved_before_the_fix_is_realigned_by_the_migration(
    _embedder: None,
) -> None:
    """Inverted by the correction of task ba568e20. Before 5f785844 a task
    move left the blob's old project tag in place; the verification
    reproduced that state by moving the task's junction row without the
    sync, as the old code did, and observed that nothing realigned it
    (``test_a_task_moved_before_the_fix_is_still_filed_under_its_old_project``).
    Migration 0081 realigns every task and note blob before it adds the
    constraint: run here on that state, the task is filed under the project
    it is in."""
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
    assert blob in await _search(org, user, p, word)  # the state the migration finds

    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            _migration_0081().realign(conn)
    finally:
        engine.dispose()

    assert blob not in await _search(org, user, p, word)
    assert blob in await _search(org, user, q, word)


async def test_a_legacy_blob_in_two_projects_stops_the_migration_and_cannot_be_written_again(
    _embedder: None,
) -> None:
    """Inverted by the correction of task ba568e20. The verification
    observed that a blob already carrying two project tags was a member of
    both, and that every later ``attach_blob_tag`` on it was refused, a
    generic facet included, with an error naming a rule the caller had not
    broken (``test_a_legacy_blob_in_two_projects_blocks_even_an_unrelated_facet``).

    Such a blob cannot be written any more (the database refuses the second
    tag). One that exists when migration 0081 runs, with no task or note to
    decide between its projects, stops the migration with its id (ADR-0114,
    decision 7): the state is built here with the constraint lifted inside
    a transaction that is rolled back. A blob in one project takes a facet."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    blob = await _write(org, user, word, project=None, tags=[p])
    with pytest.raises(UnprocessableError):
        async with tenant_session(str(org), str(user)) as s:
            s.add(MemoryBlobTag(blob_id=blob, org_id=org, tag_id=q))

    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            tx = conn.begin()
            try:
                conn.execute(sa.text("DROP INDEX uq_memory_blob_tags_one_project"))
                kind = "ALTER TABLE memory_blob_tags {} TRIGGER trg_memory_blob_tags_set_kind"
                conn.execute(sa.text(kind.format("DISABLE")))
                conn.execute(
                    sa.text(
                        "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind) "
                        "VALUES (:b, :o, :t, 'project')"
                    ),
                    {"b": blob, "o": org, "t": q},
                )
                # The deferred check fires now (scalar NULL: it passes), so
                # the table has no pending event and can be altered again.
                conn.execute(sa.text("SET CONSTRAINTS ALL IMMEDIATE"))
                conn.execute(sa.text(kind.format("ENABLE")))
                with pytest.raises(RuntimeError, match=str(blob)):
                    _migration_0081().realign(conn)
            finally:
                tx.rollback()
    finally:
        engine.dispose()

    async with tenant_session(str(org), str(user)) as s:
        facet = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="facet"
        )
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
    assert await _project_tags_of(org, user, blob) == {p}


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


async def test_an_archived_task_of_the_project_stays_hidden_from_the_blob_branch(
    _embedder: None,
) -> None:
    """Inverted by the correction of task ba568e20. The verification
    observed that the unified search drops an archived task (or one that
    fails a due/assignee/state facet) from its task branch, but its blob
    branch did not apply those filters: a project-scoped blob branch now
    admits every task blob of the project, so the hidden task came back as
    ``kind='blob'``, as the unscoped search already did
    (``test_an_archived_task_of_the_project_comes_back_as_an_opaque_blob``).
    The task branch now owns its blobs whenever 'task' is asked for."""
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
    assert all(b != blob for _k, b in scoped)
    assert all(b != blob for _k, b in unscoped)
