"""What a creation is told it resembles, at the service (task afcfc1b2,
docs/adr/0136).

The embedder of the tests is a bag of words, so a cosine here is a share of
common words: it orders and it fails as the real one does, and says nothing of
what the real one finds. That is measured apart, on real duplicates
(docs/adr/0136).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import event, select, update
from sqlalchemy import text as sa_text
from sqlalchemy.exc import DBAPIError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import EmbedResult, EmbedSide, set_embedder_override
from mycelium_core.models.index_scope import IndexScope
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_title_index_pointer import NoteTitleIndexPointer
from mycelium_core.models.task import Task
from mycelium_core.models.task_index_pointer import TaskIndexPointer
from mycelium_core.services import notes, similar_existing, tasks
from mycelium_core.services.auth import signup
from mycelium_core.services.similar_existing import LIMIT, Similar

Ids = tuple[uuid.UUID, uuid.UUID]

_CALLS: list[str] = []


class _Counting(FakeEmbedder):
    async def embed(self, text: str, *, side: EmbedSide) -> EmbedResult:
        _CALLS.append(text)
        return await super().embed(text, side=side)


class _Broken(FakeEmbedder):
    async def embed(self, text: str, *, side: EmbedSide) -> EmbedResult:
        _CALLS.append(text)
        raise RuntimeError("no model")


class _OtherModel(FakeEmbedder):
    model_id = "another-model"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    _CALLS.clear()
    set_embedder_override(_Counting)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _org() -> Ids:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="S"
        )
    return r.org_id, r.user_id


def _session(ids: Ids, *, person: bool = False):  # type: ignore[no-untyped-def]
    if person:
        return tenant_session(str(ids[0]), str(ids[1]), actor_kind="human_api")
    return tenant_session(str(ids[0]), str(ids[1]))


async def _task(s: AsyncSession, ids: Ids, title: str, **kw: object) -> Task:
    return await tasks.create_task(s, org_id=ids[0], actor_id=ids[1], title=title, **kw)  # type: ignore[arg-type]


async def _note(s: AsyncSession, ids: Ids, title: str | None, text: str | None = "body") -> Note:
    return await notes.create_note(
        s, org_id=ids[0], actor_id=ids[1], kind=NoteKind.text, title=title, text=text
    )


async def _filed(ids: Ids, *titles: str) -> list[uuid.UUID]:
    """One task per title, each in a transaction of its own, as they come."""
    out = []
    for title in titles:
        async with _session(ids) as s:
            out.append((await _task(s, ids, title)).id)
    return out


async def _noted(ids: Ids, *titles: str) -> list[uuid.UUID]:
    out = []
    for title in titles:
        async with _session(ids) as s:
            out.append((await _note(s, ids, title)).id)
    return out


async def _similar(
    ids: Ids, title: str, *, person: bool = False, **kw: object
) -> list[Similar] | None:
    async with _session(ids, person=person) as s:
        task = await _task(s, ids, title, **kw)
        return await similar_existing.to_task(s, task, may_read=True)


def _ids(rows: list[Similar] | None) -> list[uuid.UUID]:
    assert rows is not None
    return [r.id for r in rows]


# ---------------------------------------------------------------- the order


async def test_a_model_gets_the_three_nearest_nearest_first() -> None:
    ids = await _org()
    far, one, two, three = await _filed(
        ids,
        "buy bread",
        "heron count drops twice",
        "heron count drops",
        "heron ledger drops twice weekly",
    )
    got = await _similar(ids, "heron count drops twice weekly")
    assert _ids(got) == [one, three, two]
    assert far not in _ids(got)
    assert got is not None and len(got) == LIMIT


async def test_a_row_says_the_title_and_the_state() -> None:
    ids = await _org()
    [first] = await _filed(ids, "heron count drops")
    assert await _similar(ids, "heron count falls") == [
        Similar(id=first, title="heron count drops", state="todo")
    ]


async def test_a_model_is_told_of_what_is_far_too() -> None:
    """No threshold: the reader decides, and with few tasks the nearest is
    simply the least far."""
    ids = await _org()
    [first] = await _filed(ids, "buy bread")
    assert _ids(await _similar(ids, "heron count drops")) == [first]


async def test_the_first_one_has_nothing_beside_it() -> None:
    """Compared, and nothing found: an empty list and not None."""
    ids = await _org()
    async with _session(ids) as s:
        await s.execute(update(Task).values(index_scope=IndexScope.none))
    async with _session(ids) as s:
        for tid in (await s.execute(select(Task.id))).scalars():
            await s.execute(
                MemoryBlob.__table__.delete().where(
                    MemoryBlob.id.in_(
                        select(TaskIndexPointer.blob_id).where(TaskIndexPointer.task_id == tid)
                    )
                )
            )
    assert await _similar(ids, "heron count drops") == []


# ---------------------------------------------------------------- a person


async def test_a_person_is_told_only_of_what_is_near() -> None:
    ids = await _org()
    near, _far = await _filed(ids, "heron count drops twice weekly", "buy bread")
    assert _ids(await _similar(ids, "heron count drops twice monthly", person=True)) == [near]
    assert await _similar(ids, "repaint the garage door", person=True) == []


async def test_a_person_is_told_of_a_near_note_only() -> None:
    ids = await _org()
    title = "heron count drops twice weekly in the north marsh since may"
    near, _far = await _noted(ids, title, "buy bread")
    async with _session(ids, person=True) as s:
        n = await _note(s, ids, title + " again")
        assert _ids(await similar_existing.to_note(s, n, text=None, may_read=True)) == [near]
    async with _session(ids, person=True) as s:
        n = await _note(s, ids, "repaint the garage door")
        assert await similar_existing.to_note(s, n, text=None, may_read=True) == []


# ---------------------------------------------------------------- left out


async def test_the_parent_is_left_out() -> None:
    ids = await _org()
    parent, other = await _filed(ids, "heron count drops", "heron count rises")
    assert _ids(await _similar(ids, "heron count drops", parent_task_id=parent)) == [other]


@pytest.mark.parametrize("form", ["@{0:.8}", "see {0:.8}.", "/tasks/{0}"])
async def test_what_the_text_cites_is_left_out(form: str) -> None:
    ids = await _org()
    cited, other = await _filed(ids, "heron count drops", "heron count rises")
    got = await _similar(ids, "heron count drops", description=form.format(str(cited)))
    assert _ids(got) == [other]


async def test_eight_digits_inside_a_longer_code_cite_nothing() -> None:
    ids = await _org()
    [first] = await _filed(ids, "heron count drops")
    got = await _similar(ids, "heron count drops", description=f"sha a{str(first)[:8]}b")
    assert _ids(got) == [first]


async def test_a_trashed_task_is_left_out() -> None:
    ids = await _org()
    gone, kept = await _filed(ids, "heron count drops", "heron count rises")
    async with _session(ids) as s:
        await tasks.soft_delete_task(
            s, org_id=ids[0], actor_id=ids[1], task_id=gone, expected_version=1
        )
    assert _ids(await _similar(ids, "heron count drops")) == [kept]


async def test_a_note_in_the_bin_or_held_at_review_is_left_out() -> None:
    ids = await _org()
    binned, held, kept = await _noted(
        ids, "heron count drops", "heron count drops now", "heron count rises"
    )
    async with _session(ids) as s:
        await notes.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=binned, expected_version=1
        )
        await s.execute(update(Note).where(Note.id == held).values(review_state="proposed"))
    async with _session(ids) as s:
        n = await _note(s, ids, "heron count drops")
        assert _ids(await similar_existing.to_note(s, n, text=None, may_read=True)) == [kept]


async def test_a_note_its_text_cites_is_left_out() -> None:
    ids = await _org()
    cited, other = await _noted(ids, "heron count drops", "heron count rises")
    async with _session(ids) as s:
        body = f"goes on from @{str(cited)[:8]}"
        n = await _note(s, ids, "heron count drops", body)
        assert _ids(await similar_existing.to_note(s, n, text=body, may_read=True)) == [other]


async def test_what_another_model_embedded_is_left_out() -> None:
    ids = await _org()
    set_embedder_override(_OtherModel)
    [other] = await _filed(ids, "heron count drops")
    set_embedder_override(_Counting)
    [same] = await _filed(ids, "heron count rises")
    got = _ids(await _similar(ids, "heron count drops"))
    assert same in got and other not in got


async def test_another_workspace_is_never_seen() -> None:
    theirs, mine = await _org(), await _org()
    [secret] = await _filed(theirs, "heron count drops")
    assert secret not in _ids(await _similar(mine, "heron count drops"))


# ---------------------------------------------------------------- not compared


async def test_none_when_the_caller_may_not_read_the_kind() -> None:
    ids = await _org()
    await _filed(ids, "heron count drops")
    async with _session(ids) as s:
        t = await _task(s, ids, "heron count drops")
        assert await similar_existing.to_task(s, t, may_read=False) is None
        n = await _note(s, ids, "heron count drops")
        assert await similar_existing.to_note(s, n, text=None, may_read=False) is None
        assert "heron count drops" not in _CALLS[1:]


async def test_none_when_the_item_is_out_of_the_index() -> None:
    ids = await _org()
    await _filed(ids, "heron count drops")
    _CALLS.clear()
    assert await _similar(ids, "heron count drops", index_scope=IndexScope.none) is None
    assert _CALLS == []


async def test_none_for_a_note_without_a_title() -> None:
    """A note with a body takes its title from it, so only an empty one has
    none."""
    ids = await _org()
    [first] = await _noted(ids, "heron count drops")
    async with _session(ids) as s:
        n = await _note(s, ids, None, None)
        assert await similar_existing.to_note(s, n, text=None, may_read=True) is None
        n = await _note(s, ids, None, "heron count drops")
        assert first in _ids(await similar_existing.to_note(s, n, text=None, may_read=True))


async def test_none_when_the_embedder_fails_and_the_task_is_made() -> None:
    ids = await _org()
    await _filed(ids, "heron count drops")
    set_embedder_override(_Broken)
    _CALLS.clear()
    async with _session(ids) as s:
        task = await _task(s, ids, "heron count falls")
        assert await similar_existing.to_task(s, task, may_read=True) is None
    # Asked once: the commit does not wait for the same failure again.
    assert _CALLS == ["heron count falls"]
    async with _session(ids) as s:
        blob = (
            await s.execute(
                select(MemoryBlob.text, MemoryBlob.embedding, MemoryBlob.model_id)
                .join(TaskIndexPointer, TaskIndexPointer.blob_id == MemoryBlob.id)
                .where(TaskIndexPointer.task_id == task.id)
            )
        ).one()
    assert (blob.text, blob.embedding, blob.model_id) == ("heron count falls", None, "none")


async def test_a_comparison_that_fails_leaves_the_creation(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    ids = await _org()
    await _filed(ids, "heron count drops")
    # What a cancelled statement does: the database refuses, inside the
    # savepoint, with the task already written.
    monkeypatch.setattr(
        similar_existing, "sa_text", lambda _sql: select(1 / (Task.version - Task.version))
    )
    async with _session(ids) as s:
        task = await _task(s, ids, "heron count falls")
        assert await similar_existing.to_task(s, task, may_read=True) is None
        with pytest.raises(DBAPIError):
            async with s.begin_nested():
                await s.execute(similar_existing.sa_text(""))
    async with _session(ids) as s:
        assert (await tasks.get_task(s, org_id=ids[0], task_id=task.id)).title == task.title


# ----------------------------------------------------------------- the index


@pytest.mark.parametrize("kind", ["task", "note"])
async def test_the_vector_index_can_answer_the_comparison(kind: str) -> None:
    """Read from the plan with sorting priced out: a query the index cannot
    answer in order has to sort whatever the price. It is what an id beside
    the distance in the order did, and it reads every vector there is."""
    ids = await _org()
    seen: list[tuple[str, Any]] = []

    def keep(_c: Any, _cur: Any, sql: str, params: Any, _ctx: Any, _many: bool) -> None:
        if "<#>" in sql:
            seen.append((sql, params))

    async with _session(ids) as s:
        engine = s.get_bind().engine
        event.listen(engine, "before_cursor_execute", keep)
        try:
            if kind == "task":
                task = await _task(s, ids, "heron count drops")
                await similar_existing.to_task(s, task, may_read=True)
            else:
                note = await _note(s, ids, "heron count drops")
                await similar_existing.to_note(s, note, text=None, may_read=True)
        finally:
            event.remove(engine, "before_cursor_execute", keep)
        [(sql, params)] = seen
        await s.execute(sa_text("SET LOCAL enable_sort = off"))
        conn = await s.connection()
        plan = "\n".join(r[0] for r in await conn.exec_driver_sql("EXPLAIN " + sql, params))
    assert "embedding_idx" in plan, plan


async def test_the_plan_is_made_for_the_workspace_at_every_call() -> None:
    """After five calls on a connection Postgres may keep one plan for all,
    and on a large workspace the one it keeps reads every vector. Planning is
    priced high here, so that it would keep one on a small workspace too."""
    ids = await _org()
    async with _session(ids) as s:
        task = await _task(s, ids, "heron count drops")
        await s.execute(sa_text("SET LOCAL cpu_operator_cost = 1"))
        for _ in range(8):
            await similar_existing.to_task(s, task, may_read=True)
        generic, custom = (
            await s.execute(
                sa_text(
                    "SELECT sum(generic_plans), sum(custom_plans) FROM pg_prepared_statements"
                    " WHERE statement LIKE 'SELECT near.id%'"
                )
            )
        ).one()
    assert custom >= 8
    assert generic == 0


# ---------------------------------------------------------------- one vector


async def test_a_task_embeds_once_and_stores_what_was_compared() -> None:
    ids = await _org()
    await _filed(ids, "heron count drops")
    _CALLS.clear()
    async with _session(ids) as s:
        task = await _task(s, ids, "heron count falls", description="since May")
        await similar_existing.to_task(s, task, may_read=True)
    assert _CALLS == ["heron count falls\n\nsince May"]
    async with _session(ids) as s:
        stored = (
            await s.execute(
                select(MemoryBlob.embedding)
                .join(TaskIndexPointer, TaskIndexPointer.blob_id == MemoryBlob.id)
                .where(TaskIndexPointer.task_id == task.id)
            )
        ).scalar_one()
    want = (await FakeEmbedder().embed(_CALLS[0], side=EmbedSide.document)).vector
    assert list(stored) == pytest.approx(want, abs=1e-6)


async def test_a_note_title_embeds_once_and_is_stored() -> None:
    ids = await _org()
    _CALLS.clear()
    async with _session(ids) as s:
        n = await _note(s, ids, "heron count falls", "the body")
        await similar_existing.to_note(s, n, text="the body", may_read=True)
    assert _CALLS.count("heron count falls") == 1
    async with _session(ids) as s:
        stored = (
            await s.execute(
                select(MemoryBlob.embedding)
                .join(NoteTitleIndexPointer, NoteTitleIndexPointer.blob_id == MemoryBlob.id)
                .where(NoteTitleIndexPointer.note_id == n.id)
            )
        ).scalar_one()
    assert stored is not None


async def test_an_edit_after_the_comparison_embeds_once_more_the_new_text() -> None:
    """The vector kept is that of a text, not of a task: a title changed in
    the same transaction is embedded for what it became."""
    ids = await _org()
    async with _session(ids) as s:
        task = await _task(s, ids, "heron count falls")
        await similar_existing.to_task(s, task, may_read=True)
        _CALLS.clear()
        task.title = "stork ledger"
        await s.flush()
    assert _CALLS == ["stork ledger"]
