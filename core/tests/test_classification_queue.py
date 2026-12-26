"""On-create classification queue (ADR-0042 D5, task b8c60940 / WS-D2).

create_note / create_task enqueue a ``classification_jobs`` row in the
create's own transaction (gated, off by default); the garden worker drains
pending rows -- classify_node + cache in precomputed_suggestions -- with
per-job SAVEPOINT isolation. The queue NEVER gates the node (the note/task is
live immediately); it only precomputes read-only suggestions.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import select

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.classification_job import ClassificationJob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.precomputed_suggestion import PrecomputedSuggestion
from mycelium_core.models.tag import TagKind
from mycelium_core.services import garden_classify as gc
from mycelium_core.services import garden_review as review
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import taxonomy, trash
from mycelium_core.services.auth import signup


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="CJQ")
    return r.org_id, r.user_id


async def _note(s: object, org: uuid.UUID, user: uuid.UUID, title: str) -> Note:
    return await notes_svc.create_note(
        s,  # type: ignore[arg-type]
        org_id=org,
        actor_id=user,
        kind=NoteKind.text,
        title=title,
        text=f"body of {title}",
    )


async def _jobs_for(s: object, node_id: uuid.UUID) -> list[ClassificationJob]:
    # tenant_session runs with autoflush off; the create_* enqueue is added but
    # not flushed until the caller commits, so flush before reading it back.
    await s.flush()  # type: ignore[attr-defined]
    return list(
        (
            await s.execute(  # type: ignore[attr-defined]
                select(ClassificationJob).where(ClassificationJob.node_id == node_id)
            )
        ).scalars()
    )


async def test_create_note_enqueues_pending_job_when_flag_on(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """With the on-creation flag on, creating a note enqueues exactly one
    pending classification job in the same transaction."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "n")
        jobs = await _jobs_for(s, note.id)
    assert len(jobs) == 1
    assert jobs[0].status == "pending"
    assert jobs[0].node_kind == "note"


async def test_create_note_no_job_when_flag_off() -> None:
    """Default (flag off): no job is enqueued -- behaviour is unchanged."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "n")
        jobs = await _jobs_for(s, note.id)
    assert jobs == []


async def test_drain_classifies_and_caches(monkeypatch: pytest.MonkeyPatch) -> None:
    """The drain processes pending jobs: it classifies each node and caches the
    suggestions (D4). A note whose tag co-occurs on two related notes gets that
    tag cached; the job is marked done."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        a = await _note(s, org, user, "a")  # {x}
        b = await _note(s, org, user, "b")  # {x, y}
        c = await _note(s, org, user, "c")  # {x, y}
        x = (
            await taxonomy.create_tag(s, org_id=org, actor_id=user, kind=TagKind.generic, name="x")
        ).id
        y = (
            await taxonomy.create_tag(s, org_id=org, actor_id=user, kind=TagKind.generic, name="y")
        ).id
        for nid in (a.id, b.id, c.id):
            s.add(NoteTag(org_id=org, note_id=nid, tag_id=x))
        s.add(NoteTag(org_id=org, note_id=b.id, tag_id=y))
        s.add(NoteTag(org_id=org, note_id=c.id, tag_id=y))
        # Filler notes to clear cold-start damping, inserted by hand
        # (create_note would enqueue COLD_START_NODES more jobs and
        # change what the drain is asserted on). Migration 0086 checks
        # at COMMIT that every note carries exactly one client tag, so
        # they get the workspace default; the co-occurrence corpus is
        # kind='generic' only, so it stays untouched.
        filler_client = await taxonomy.ensure_default_client(s, org_id=org, actor_id=user)
        for i in range(gc.COLD_START_NODES):
            filler = Note(org_id=org, kind=NoteKind.text, title=f"filler-{i}")
            s.add(filler)
            await s.flush()
            s.add(NoteTag(org_id=org, note_id=filler.id, tag_id=filler_client))
        await s.flush()

        res = await gc.process_classification_jobs(s, org_id=org)
        assert res["errors"] == 0
        assert res["processed"] >= 3  # a, b, c were each enqueued at create

        job_a = (
            await s.execute(select(ClassificationJob).where(ClassificationJob.node_id == a.id))
        ).scalar_one()
        assert job_a.status == "done"
        assert job_a.processed_at is not None

        cached = await gc.read_classification(s, org_id=org, node_id=a.id)
        assert cached is not None
        assert any(
            r.suggestion_type == "tag" and r.suggestion_value.get("tag_id") == str(y)
            for r in cached
        )


async def test_a_proposal_waits_for_its_reviewer_instead_of_failing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A node awaiting human review is neither done nor poison, it is EARLY
    (task 24de74e5): the job stays pending, is not counted as an error, and
    is drained on the tick after approval. The enqueue happens BEFORE the
    caller stamps the review state, so this is the ordinary order of events
    for autonomously-produced humus, not an edge case."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "proposed")
        note.review_state = "proposed"
        await s.flush()

        res = await gc.process_classification_jobs(s, org_id=org)
        assert res["errors"] == 0
        assert res["deferred"] == 0  # not even looked at: filtered in the query
        job = (
            await s.execute(select(ClassificationJob).where(ClassificationJob.node_id == note.id))
        ).scalar_one()
        assert job.status == "pending"
        assert job.processed_at is None
        # And the panel refuses it too, for the same reason.
        with pytest.raises(NotFoundError):
            await gc.classify_node(s, org_id=org, node_id=note.id)

        # A human approves: the very next drain does the work.
        note.review_state = "approved"
        await s.flush()
        res = await gc.process_classification_jobs(s, org_id=org)
        assert res["processed"] >= 1 and res["errors"] == 0
        await s.refresh(job)
        assert job.status == "done"
        assert await gc.read_classification(s, org_id=org, node_id=note.id) is not None


async def test_a_declined_proposal_waits_and_a_removed_one_stops_waiting(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Deferral is not a leak. A declined proposal (ADR-0075) can still be
    reopened and approved, so its job keeps waiting, outside the batch, as a
    pending one's does. Removing it for good is what ends the wait: the job
    goes with the note, so the queue never holds a row that can no longer
    become work."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note = await _note(s, org, user, "declined")
        note.review_state = "proposed"
        await s.flush()
        declined = await review.decline_node(s, org_id=org, actor_id=user, note_id=note.id)
        note_id, version = declined.id, declined.version

        res = await gc.process_classification_jobs(s, org_id=org)
        assert res == {"processed": 0, "errors": 0, "deferred": 0}
        job = (
            await s.execute(select(ClassificationJob).where(ClassificationJob.node_id == note_id))
        ).scalar_one()
        assert job.status == "pending"

        await review.remove_declined(
            s, org_id=org, actor_id=user, note_id=note_id, expected_version=version
        )
        # ``node_id`` is polymorphic and carries no FK: the permanent delete
        # takes the job itself. Seen failing with the job left in the queue.
        left = select(ClassificationJob.id).where(ClassificationJob.node_id == note_id)
        assert (await s.execute(left)).all() == []


async def test_a_waiting_proposal_does_not_starve_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch is oldest-first, so a proposal nobody reviews would sit at
    its head forever. Deferred jobs are excluded in the QUERY precisely so
    they cannot hold a slot: with room for exactly one job, the younger
    effective node is the one that gets it."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        waiting = await _note(s, org, user, "waiting")
        waiting.review_state = "proposed"
        await s.flush()
        later = await _note(s, org, user, "later")
        await s.flush()

        res = await gc.process_classification_jobs(s, org_id=org, limit=1)
        assert res["processed"] == 1 and res["errors"] == 0
        by_node = {
            j.node_id: j
            for j in (
                await s.execute(select(ClassificationJob).where(ClassificationJob.org_id == org))
            ).scalars()
        }
        assert by_node[later.id].status == "done"
        assert by_node[waiting.id].status == "pending"


async def test_drain_isolates_a_poison_job(monkeypatch: pytest.MonkeyPatch) -> None:
    """A job for a non-existent node fails in its own SAVEPOINT and is marked
    'error'; the good job in the same batch still completes."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    poison = uuid.uuid4()
    async with tenant_session(str(org), str(user)) as s:
        good = await _note(s, org, user, "good")  # enqueues a job at create
        s.add(ClassificationJob(org_id=org, node_kind="note", node_id=poison))
        await s.flush()
        res = await gc.process_classification_jobs(s, org_id=org)
        assert res["processed"] >= 1
        assert res["errors"] >= 1
        rows = list(
            (
                await s.execute(select(ClassificationJob).where(ClassificationJob.org_id == org))
            ).scalars()
        )
    by_node = {j.node_id: j for j in rows}
    assert by_node[good.id].status == "done"
    assert by_node[poison].status == "error"
    assert by_node[poison].error  # the message was recorded


# ------------------------------------------------- a node deleted for good meanwhile


def _reading_of(node_id: uuid.UUID) -> gc.ClassifyResult:
    """What a classification of the node leaves a row about."""
    return gc.ClassifyResult(
        node_id=node_id,
        node_kind="note",
        tags=[],
        links=[],
        maturity=None,
        cluster=gc.ClusterSuggestion(leiden_id=1, modularity=None, confidence=0.5),
        signals_used=[],
        model_version="test",
        generated_at=dt.datetime.now(dt.UTC),
    )


async def _ended_or_waits(work: asyncio.Task[Any], pid: int) -> bool:
    """True once ``work`` has ended, False once it waits for the backend ``pid``."""
    waits = sa.text(
        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity WHERE :pid = ANY(pg_blocking_pids(pid)))"
    )
    for _ in range(3000):
        if work.done():
            return True
        async with admin_session() as s:
            if (await s.execute(waits, {"pid": pid})).scalar_one():
                return False
        await asyncio.sleep(0.02)
    pytest.fail("the other transaction neither ended nor waited")


async def _backend(s: Any) -> int:
    return int((await s.execute(sa.text("SELECT pg_backend_pid()"))).scalar_one())


async def _two_notes(ids: tuple[uuid.UUID, uuid.UUID]) -> tuple[uuid.UUID, uuid.UUID]:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return (await _note(s, *ids, "gone")).id, (await _note(s, *ids, "kept")).id


async def _left(ids: tuple[uuid.UUID, uuid.UUID]) -> tuple[dict[uuid.UUID, str], set[uuid.UUID]]:
    """The jobs of the workspace with their status, and the nodes something
    is cached about."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        jobs = await s.execute(select(ClassificationJob.node_id, ClassificationJob.status))
        read = await s.scalars(select(PrecomputedSuggestion.node_id))
        return {node: status for node, status in jobs.all()}, set(read)


@pytest.mark.parametrize("when", ["before it is read", "after it is read"])
async def test_a_note_deleted_for_good_during_the_batch_costs_it_nothing_else(
    when: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The permanent delete takes the job with the note. Seen failing: the
    batch wrote the status of a row that was gone, and the error, raised at the
    write of the next one, rolled all of it back."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    ids = await _org()
    gone, kept = await _two_notes(ids)

    async def classify(_s: Any, *, node_id: uuid.UUID, **_: Any) -> gc.ClassifyResult:
        if node_id == gone:
            async with tenant_session(str(ids[0]), str(ids[1])) as other:
                await trash.purge_rows(other, task_ids=[], note_ids=[gone])
            if when == "before it is read":
                raise NotFoundError(MessageCode.NOTE_NOT_FOUND)
        return _reading_of(node_id)

    monkeypatch.setattr(gc, "classify_node", classify)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        res = await gc.process_classification_jobs(s, org_id=ids[0])
    assert res == {"processed": 1, "errors": 0, "deferred": 0}
    assert await _left(ids) == ({kept: "done"}, {kept})


async def test_a_batch_leaves_a_job_to_the_deletion_that_is_taking_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The batch holds the jobs it has finished, and a deletion of many notes
    waits for one of them while it holds others: to wait for it in turn would
    be a deadlock. Undone, the deletion leaves the job where it was."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    ids = await _org()
    gone, kept = await _two_notes(ids)

    async def batch() -> dict[str, int]:
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            return await gc.process_classification_jobs(s, org_id=ids[0])

    class _Undone(Exception):
        pass

    with pytest.raises(_Undone):
        async with tenant_session(str(ids[0]), str(ids[1])) as s:
            await trash.purge_rows(s, task_ids=[], note_ids=[gone])
            draining = asyncio.create_task(batch())
            waited = not await _ended_or_waits(draining, await _backend(s))
            raise _Undone
    assert (await draining)["processed"] == 1
    assert not waited, "the batch waited for the deletion"
    assert (await _left(ids))[0] == {gone: "pending", kept: "done"}


async def test_a_deletion_that_waits_for_the_batch_takes_what_the_batch_wrote(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Seen failing with the cached suggestions deleted before the job: the
    deletion had passed them by when it came to wait."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    ids = await _org()
    gone, kept = await _two_notes(ids)

    async def classify(_s: Any, *, node_id: uuid.UUID, **_: Any) -> gc.ClassifyResult:
        return _reading_of(node_id)

    async def delete() -> None:
        async with tenant_session(str(ids[0]), str(ids[1])) as other:
            await trash.purge_rows(other, task_ids=[], note_ids=[gone])

    monkeypatch.setattr(gc, "classify_node", classify)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await gc.process_classification_jobs(s, org_id=ids[0])
        deleting = asyncio.create_task(delete())
        assert not await _ended_or_waits(deleting, await _backend(s))
    await deleting
    assert await _left(ids) == ({kept: "done"}, {kept})


async def test_create_task_enqueues_only_when_unified(monkeypatch: pytest.MonkeyPatch) -> None:
    """A task is enqueued on create only when BOTH the on-creation flag and the
    unified-task-graph flag are on (classify_node accepts a task only then)."""
    monkeypatch.setattr(get_settings(), "garden_autoclassify_on_creation_enabled", True)
    org, user = await _org()
    # unified OFF (default) -> no task job.
    async with tenant_session(str(org), str(user)) as s:
        t1 = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t1")
        assert await _jobs_for(s, t1.id) == []
    # unified ON -> a task job is enqueued.
    monkeypatch.setattr(get_settings(), "garden_unified_task_graph_enabled", True)
    async with tenant_session(str(org), str(user)) as s:
        t2 = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t2")
        jobs = await _jobs_for(s, t2.id)
    assert len(jobs) == 1
    assert jobs[0].node_kind == "task"
