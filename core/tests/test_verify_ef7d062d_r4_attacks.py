"""Independent verification of task ef7d062d at d154ad98 (docs/adr/0106): the
lineage recorded whole, what an erasure must leave, and the order in which the
notes are held."""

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
    _source,
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _dispatched_llm_task,
    _EchoLLM,
    _found,
    _handoff,
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _erase,
    _merge,
    _parts_with,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import tenant_session
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.note import Note
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import (
    annotations,
    note_lineage,
    note_links,
    note_parts,
    trash,
)
from mycelium_core.services import notes as nt
from mycelium_core.services.note_erasure import KeptKind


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


async def test_a_run_s_handoff_written_after_the_erasure_is_refused(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """The erasure commits between the run's read and its handoff: the hold of
    ``write_handoff`` in the agent run."""
    org, user, src, m = await _source()
    async with tenant_session(str(org), str(user)) as s:
        task_id = await _dispatched_llm_task(s, org, user)
        await note_links.ensure_artifact_link(
            s, org_id=org, actor_id=user, note_id=src, task_id=task_id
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
    erased. Whoever wins, the source is gone, the merged words stay with the
    note that holds them (docs/adr/0106) and PostgreSQL aborts nobody."""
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
        assert not isinstance(done[0], BaseException), done
        assert done[0].note_ids == (ids[0],)
        assert "note_part.body" in _where(owner, m)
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
        atom = (
            None
            if case == "a part deleted for good"
            else await _approved_distillation(s, org, user, host, f"distilled {m}")
        )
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
    done = await _erase(org, user, src)
    # The host stays, with its revisions, or its distillation does, the host
    # being gone: tied, each is named (docs/adr/0106).
    assert (KeptKind.note, host if atom is None else atom) in done.kept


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
    # A host keeps the revisions that photographed the part (docs/adr/0106).
    assert _where(owner, m) == (["entity_revision.snapshot"] if merged else [])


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
