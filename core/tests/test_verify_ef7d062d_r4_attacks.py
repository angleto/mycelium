"""Independent verification of task ef7d062d at d154ad98 (docs/adr/0106): the
lineage recorded whole, followed through the outputs that are not notes, and
what an erasure must leave.

Each test plants a marker, checks it was written, erases as the person and
reads every text-like column of every table.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import func, select
from sqlalchemy.exc import DBAPIError
from test_note_derivation_backfill import _migration  # type: ignore[import-not-found]
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _source_and_target,
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_port_attacks import _handoff  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _dispatched_llm_task,
    _EchoLLM,
    _found,
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _erase,
    _merge,
    _parts_with,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import tenant_session
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import (
    annotations,
    kg,
    note_derivation,
    note_lineage,
    note_links,
    note_parts,
    trash,
)
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc


async def _purge(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> None:
    """Into the bin, and the bin emptied."""
    async with _person(org, user) as s:
        note = await s.get(Note, note_id)
        assert note is not None
        if note.deleted_at is None:
            await nt.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=note_id, expected_version=note.version
            )
    async with _person(org, user) as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)


async def test_a_run_s_memory_of_a_purged_distillation_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> distillation -> the memory an agent run wrote, which cites its
    task and the distillation. The purge of the distillation leaves the memory,
    because it cites the task too."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        reads = note_derivation.ReadSet()
        await reads.read_note(s, mid)
        await runtime._write_memory(
            s,
            org_id=org,
            actor_id=user,
            task=task,
            text=f"learned {m}",
            operation_id=uuid.uuid4().hex,
            reads=reads,
        )
    await _purge(org, user, mid)
    async with tenant_session(str(org), str(user)) as s:
        kept = select(func.count()).where(MemoryBlob.text == f"learned {m}")
        assert (await s.execute(kept)).scalar_one() == 1
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_a_consolidated_memory_of_a_purged_distillation_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The same, through the consolidation of two memories."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        other = (await _note(s, org, user, "other", "stays")).id
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
        members = [
            await memory_svc.write_blob(
                s,
                org_id=org,
                actor_id=user,
                project_id=None,
                text_body=words,
                operation_id=uuid.uuid4().hex,
                sources=[("note", str(cited))],
            )
            for words, cited in ((f"one {m}", mid), ("two", other))
        ]
        await memory_svc.consolidate(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            blob_ids=[b.id for b in members],
            operation_id=uuid.uuid4().hex,
        )
    await _purge(org, user, mid)
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_a_fact_read_in_a_purged_distillation_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
        who = await kg.ensure_entity(s, org_id=org, name=f"Paolo {m}", entity_type="person")
        where = await kg.ensure_entity(s, org_id=org, name="Milano", entity_type="place")
        await kg.add_fact(
            s,
            org_id=org,
            subject_id=who.id,
            predicate="lives_in",
            object_id=where.id,
            source_note_id=mid,
        )
    await _purge(org, user, mid)
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_the_erasure_of_a_passing_host_leaves_what_the_first_note_gave(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> host -> last, and the host is erased. The source, in the bin,
    and what was distilled from it before any merge came from no text of the
    host."""
    org, user = await _org()
    kept = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"words {kept}")).id
        host = (await _note(s, org, user, "host", "the host's words")).id
        last = (await _note(s, org, user, "last", "last words")).id
        atom = await _approved_distillation(s, org, user, src, f"distilled {kept}")
    await _merge(org, user, src, host)
    await _merge(org, user, host, last)
    done = await _erase(org, user, host)
    async with tenant_session(str(org), str(user)) as s:
        revisions = (
            await s.execute(
                select(func.count())
                .select_from(EntityRevision)
                .where(EntityRevision.entity_id == src)
            )
        ).scalar_one()
        found = await s.get(Note, atom)
    assert (found is not None, revisions > 1) == (True, True), done


async def test_a_reply_to_an_annotation_on_an_erased_part_goes(
    owner: sa.Engine,  # noqa: F811
) -> None:
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", "diagnosis")).id
        part = (await note_parts.list_parts(s, org_id=org, note_id=src))[0].id
    async with _person(org, user) as s:
        said = await annotations.create_comment(
            s, org_id=org, actor_id=user, doc_kind="note_part", doc_id=part, body=f"first {m}"
        )
        await annotations.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="note_part",
            doc_id=part,
            body=f"reply {m}",
            parent_id=said.id,
        )
    assert "memory_blobs.text" in _where(owner, m)
    await _erase(org, user, src)
    assert _where(owner, m) == []


@pytest.mark.parametrize("through_a_host", [False, True], ids=["source", "host"])
async def test_a_run_s_handoff_written_after_the_erasure_is_refused(
    owner: sa.Engine,  # noqa: F811
    through_a_host: bool,
) -> None:
    """The erasure commits between the run's read and its handoff: the hold of
    ``write_handoff`` in the agent run."""
    org, user, src, target, m = await _source_and_target(through_a_host)
    async with tenant_session(str(org), str(user)) as s:
        task_id = await _dispatched_llm_task(s, org, user)
        await note_links.ensure_artifact_link(
            s, org_id=org, actor_id=user, note_id=target, task_id=task_id
        )
    calls = {"n": 0}

    class _Model(_EchoLLM):
        async def complete(self, **kw: object) -> object:  # type: ignore[override]
            calls["n"] += 1
            if calls["n"] == 1:
                await _erase(org, user, src)
            return await super().complete(**kw)  # type: ignore[arg-type]

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        words = _found(msgs, m) if calls["n"] == 1 else "nothing"
        return json.dumps({"tool": "write_handoff", "args": _handoff(f"told {words}")})

    set_llm_override(lambda: _Model(answer))
    async with tenant_session(str(org), str(user)) as s:
        run = await runtime.start_run(s, org_id=org, actor_id=user, task_id=task_id)
        assert str(run.status) not in ("succeeded", "RunStatus.succeeded")
    assert calls["n"] >= 1
    assert _where(owner, m) == []


async def test_merges_and_generators_against_the_erasure_of_the_origin(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> a -> b is merged on into c, and distilled, while the source is
    erased. Whoever wins, nothing is left and PostgreSQL aborts nobody."""
    aborted: list[str] = []
    for _ in range(8):
        org, user = await _org()
        m = _marker()
        async with tenant_session(str(org), str(user)) as s:
            ids = [
                (await _note(s, org, user, n, f"{n} {m if n == 'src' else 'own'}")).id
                for n in ("src", "a", "b", "c")
            ]
        await _merge(org, user, ids[0], ids[1])
        await _merge(org, user, ids[1], ids[2])

        async def distil(o: uuid.UUID = org, u: uuid.UUID = user, n: uuid.UUID = ids[2]) -> None:
            async with tenant_session(str(o), str(u)) as s:
                body = await nt.get_body(s, note_id=n)
                await _approved_distillation(s, o, u, n, f"distilled {body}")

        done = await asyncio.gather(
            _erase(org, user, ids[0]),
            _merge(org, user, ids[2], ids[3]),
            distil(),
            return_exceptions=True,
        )
        aborted += [str(e)[:200] for e in done if isinstance(e, DBAPIError)]
        if isinstance(done[0], BaseException):
            await _erase(org, user, ids[0])
        left = _where(owner, m)
        assert left == [], done
    assert aborted == []


@pytest.mark.parametrize("case", ["a part deleted for good", "a binned part, its host purged"])
async def test_what_the_backfill_must_tie(
    owner: sa.Engine,  # noqa: F811
    case: str,
) -> None:
    """Rows written before the migration, then the backfill, then the erasure.
    One: the part merged into the host was deleted for good before it, and only
    the revisions, of the source and of the host, photographed it. Two: the
    host was distilled with the part in it, the part is in the bin, and after
    the migration the host is purged."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        host = (await _note(s, org, user, "host", "own words")).id
    part = (await _parts_with(org, user, m))[0]
    async with _person(org, user) as s:
        await note_parts.update_part(
            s,
            org_id=org,
            actor_id=user,
            part_id=part.id,
            expected_version=part.version,
            body=f"diagnosis {m}, edited",
        )
    await _merge(org, user, src, host)
    async with tenant_session(str(org), str(user)) as s:
        if case != "a part deleted for good":
            await _approved_distillation(s, org, user, host, f"distilled {m}")
    async with _person(org, user) as s:
        await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=part.id)
        if case == "a part deleted for good":
            await note_parts.delete_part(s, org_id=org, actor_id=user, part_id=part.id)
    mig = _migration()
    trigger = "TRIGGER trg_generation_source_same_workspace"
    with owner.begin() as conn:
        for table in ("generation_source", "note_derivation"):
            conn.execute(sa.text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org})  # noqa: S608 (two literals)
        conn.execute(sa.text(f"ALTER TABLE generation_source DISABLE {trigger}"))
        for statement in (mig._BACKFILL_LINKS, mig._BACKFILL_REVISIONS, *mig._BACKFILL_LINEAGE):
            conn.exec_driver_sql(statement)
        conn.execute(sa.text(f"ALTER TABLE generation_source ENABLE {trigger}"))
    if case != "a part deleted for good":
        async with _person(org, user) as s:
            note = await s.get(Note, host)
            assert note is not None
            await nt.soft_delete_note(
                s, org_id=org, actor_id=user, note_id=host, expected_version=note.version
            )
            await s.flush()
            # The host alone, as the removal of one note for good does: the
            # source is in the bin too, and the person erases it next.
            await trash.purge_rows(s, task_ids=[], note_ids=[host])
    assert _where(owner, m) != []
    await _erase(org, user, src)
    assert _where(owner, m) == []


@pytest.mark.parametrize("merged", [False, True], ids=["in the note", "in a host"])
async def test_the_log_of_a_part_deleted_for_good_keeps_no_words(
    owner: sa.Engine,  # noqa: F811
    merged: bool,
) -> None:
    """An edit of a part logged its new body under the part's id. The part is
    deleted for good, so it is in no table when the note is erased.

    An edit no longer logs the words (they are in the note's revision), and a
    row written before that is redacted: it is planted here as the edit wrote
    it, ``{"body": ...}`` under the part's id and nothing naming the note."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", "first part")).id
        host = (await _note(s, org, user, "host", "own words")).id
        part = await note_parts.create_part(
            s, org_id=org, actor_id=user, note_id=src, body="second part"
        )
        part_id, version = part.id, part.version
    if merged:
        await _merge(org, user, src, host)
    async with _person(org, user) as s:
        await note_parts.update_part(
            s,
            org_id=org,
            actor_id=user,
            part_id=part_id,
            expected_version=version,
            body=f"diagnosis {m}",
        )
    async with _person(org, user) as s:
        await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=part_id)
        await note_parts.delete_part(s, org_id=org, actor_id=user, part_id=part_id)
    assert "activity_log.diff" not in _where(owner, m)
    with owner.begin() as c:
        c.execute(
            sa.text(
                "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action, diff) "
                "VALUES (:org, :user, 'note_part', :part, 'update', CAST(:diff AS jsonb))"
            ),
            {
                "org": org,
                "user": user,
                "part": part_id,
                "diff": json.dumps({"body": f"diagnosis {m}"}),
            },
        )
    assert "activity_log.diff" in _where(owner, m)
    await _erase(org, user, src)
    assert _where(owner, m) == []


async def test_the_erasure_of_the_only_host_leaves_what_the_first_note_gave() -> None:
    """The control of the passing host: one merge, the same erasure."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", "words")).id
        host = (await _note(s, org, user, "host", "the host's words")).id
        atom = await _approved_distillation(s, org, user, src, "distilled")
    await _merge(org, user, src, host)
    await _erase(org, user, host)
    async with tenant_session(str(org), str(user)) as s:
        assert await s.get(Note, atom) is not None


async def test_a_writer_locks_the_origin_before_a_note_that_passed_its_parts_on() -> None:
    """source -> a -> b: ``a`` holds no live part, so it counts no origin, as
    the source does, and the two are locked in the order of their ids. The
    erasure holds the source and then takes ``a``. With ``a`` first by id the
    writer holds ``a`` and waits for the source: a deadlock (seen in the
    concurrent test above, as PostgreSQL's DeadlockDetectedError)."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        two = sorted([(await _note(s, org, user, "n", "words")).id for _ in range(2)])
        b = (await _note(s, org, user, "b", "own words")).id
    a, src = two
    await _merge(org, user, src, a)
    await _merge(org, user, a, b)

    async def write() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await note_lineage.hold_lineage(s, [b])

    async with _person(org, user) as s:
        await s.execute(select(Note.id).where(Note.id == src).with_for_update())
        running = asyncio.create_task(write())
        await asyncio.sleep(1.5)
        assert not running.done()
        await s.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
        free = True
        try:
            async with s.begin_nested():
                await s.execute(select(Note.id).where(Note.id == a).with_for_update())
        except DBAPIError:
            free = False
    await running
    assert free, "the writer holds the middle note while it waits for the source"


@pytest.mark.parametrize("second", ["an edit by the person", "another generator"])
async def test_a_generator_s_hold_stops_only_an_erasure(second: str) -> None:
    """``hold_sources`` says it takes KEY SHARE, which conflicts "with nothing
    an ordinary edit takes". An agent run holds to its commit."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        note_id = (await _note(s, org, user, "n", "words")).id
    async with tenant_session(str(org), str(user)) as run:
        await note_lineage.hold_lineage(run, [note_id])
        async with _person(org, user) as s:
            await s.execute(sa.text("SET LOCAL lock_timeout = '2s'"))
            if second == "another generator":
                await note_lineage.hold_lineage(s, [note_id])
            else:
                note = await s.get(Note, note_id)
                assert note is not None
                await nt.update_note(
                    s,
                    org_id=org,
                    actor_id=user,
                    note_id=note_id,
                    expected_version=note.version,
                    title="renamed",
                )
