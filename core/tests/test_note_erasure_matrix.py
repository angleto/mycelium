"""The erasure of a note, place by place and action by action (docs/adr/0106,
the matrix).

A *place* is where text written from a note is kept: a note a model wrote, a
memory, a fact, a task, a comment, a reply. An *action* is what happened to
the text between the note and that place: distilled, merged into a host,
merged twice, purged on the way, moved, binned, restored. One test per cell:
the source note holds a marker; the action carries it to an intermediate
note; the place is written from that note, through the product's own path;
the person erases the source. Then:

- no column of any table holds the marker (``_where`` reads every text-like
  column of every table, as the owner);
- an unrelated note, with the same place written from it, keeps every copy
  of its own marker;
- a host keeps its own words.

The product is checked to hold the marker before the erasure, so a cell that
wrote nothing cannot pass.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Iterator, Sequence
from contextlib import contextmanager
from dataclasses import dataclass

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from test_note_derivation_backfill import _migration  # type: ignore[import-not-found]
from test_note_erasure_derivatives import (  # type: ignore[import-not-found]
    _approved_distillation,
    _marker,
    _note,
    _org,
    _person,
    _providers,  # noqa: F401  (autouse fixture)
    _where,
    owner,  # noqa: F401  (fixture)
)
from test_note_erasure_read_set import (  # type: ignore[import-not-found]
    _account,
    _message,
    _scripted,
    _tg_job,
    _turn,
)
from test_verify_ef7d062d_attacks import _Mailbox  # type: ignore[import-not-found]
from test_verify_ef7d062d_port_attacks import _handoff  # type: ignore[import-not-found]
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _FakeTg,
    _found,
)
from test_verify_ef7d062d_r3_attacks import (  # type: ignore[import-not-found]
    _erase,
    _merge,
    _parts_with,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.email import EmailResponderJob
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.note import Note
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import email as email_svc
from mycelium_core.services import (
    email_responder,
    kg,
    note_derivation,
    note_parts,
    tag_assignment,
    taxonomy,
    trash,
)
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.telegram_client import set_telegram_api_override

# --- places -------------------------------------------------------------------

# A place writes, from the note ``read``, text holding ``words``, through the
# product's own path; ``COLUMN`` names where that text is. ``words`` is the
# marker the note holds, then a marker of the product's own: a model copies
# the line of the note that holds the first and adds the rest, so the product
# can be told apart from the notes it was written from.
Place = Callable[[uuid.UUID, uuid.UUID, uuid.UUID, str], Awaitable[None]]


def _line(messages: Sequence[tuple[str, str]], words: str) -> str:
    """What a model writes: the line of what it read holding the note's
    marker, and the product's own marker."""
    first, *rest = words.split()
    return " ".join([_found(messages, first), *rest])


async def _distilled_note(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await _approved_distillation(s, org, user, read, f"distilled {words}")


async def _agent_run_memory(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        reads = note_derivation.ReadSet()
        await reads.read_note(s, read)
        await runtime._write_memory(
            s,
            org_id=org,
            actor_id=user,
            task=task,
            text=f"learned {words}",
            operation_id=uuid.uuid4().hex,
            reads=reads,
        )


async def _free_memory(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    """A memory an agent writes over MCP from the note it read and another:
    the purge of one note leaves it, as it leaves a memory that cites its
    task (a memory citing one note alone goes with that note's purge)."""
    async with tenant_session(str(org), str(user)) as s:
        other = (await _note(s, org, user, "other", "stays")).id
        await memory_svc.write_memory(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"remembered {words}",
            operation_id=uuid.uuid4().hex,
            sources=[("note", str(read)), ("note", str(other))],
        )


async def _consolidated_memory(
    org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str
) -> None:
    async with tenant_session(str(org), str(user)) as s:
        other = (await _note(s, org, user, "other", "stays")).id
        members = [
            await memory_svc.write_blob(
                s,
                org_id=org,
                actor_id=user,
                project_id=None,
                text_body=body,
                operation_id=uuid.uuid4().hex,
                sources=[("note", str(cited))],
            )
            for body, cited in ((f"one {words}", read), ("two", other))
        ]
        await memory_svc.consolidate(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            blob_ids=[b.id for b in members],
            operation_id=uuid.uuid4().hex,
        )


async def _kg_fact(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    """A fact read in the note; its entity is named only through the fact."""
    async with tenant_session(str(org), str(user)) as s:
        who = await kg.ensure_entity(s, org_id=org, name=f"Paolo {words}", entity_type="person")
        where = await kg.ensure_entity(s, org_id=org, name="Milano", entity_type="place")
        await kg.add_fact(
            s,
            org_id=org,
            subject_id=who.id,
            predicate="lives_in",
            object_id=where.id,
            source_note_id=read,
        )


async def _kg_entity(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    """An entity read in the note with no fact about it."""
    async with tenant_session(str(org), str(user)) as s:
        who = await kg.ensure_entity(s, org_id=org, name=f"Anna {words}", entity_type="person")
        await kg._link_entity_source(s, org_id=org, entity_id=who.id, source_note_id=read)


async def _assistant(
    org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str, tool: str, args: object
) -> None:
    """One assistant turn: it reads the note, then calls ``tool`` with what
    it found (``args`` is a callable of that line)."""
    await _turn(
        org,
        user,
        _scripted(
            lambda _: ("get_note", {"id": str(read)}),
            lambda ms: (tool, args(_line(ms, words))),  # type: ignore[operator]
        ),
    )


async def _assistant_note(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    await _assistant(
        org, user, read, words, "create_note", lambda line: {"title": "x", "text": line}
    )


async def _assistant_rewritten_note(
    org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str
) -> None:
    """The assistant rewrites another note with what it read: that note is
    written from this one from then on, and goes with it whole."""
    async with tenant_session(str(org), str(user)) as s:
        target = (await _note(s, org, user, "to rewrite", "draft")).id
    await _assistant(
        org, user, read, words, "update_note", lambda line: {"id": str(target), "text": line}
    )


async def _assistant_task(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    await _assistant(org, user, read, words, "create_task", lambda line: {"title": f"call {line}"})


async def _existing_task(org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (await tasks_svc.create_task(s, org_id=org, actor_id=user, title="follow up")).id


async def _assistant_comment(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    task = await _existing_task(org, user)
    await _assistant(
        org,
        user,
        read,
        words,
        "add_task_comment",
        lambda line: {"id": str(task), "body": f"noted {line}"},
    )


async def _assistant_handoff(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    """A handoff part in the task's work note: a host of the note read."""
    task = await _existing_task(org, user)
    await _assistant(
        org,
        user,
        read,
        words,
        "write_task_handoff",
        lambda line: {"id": str(task), "handoff": _handoff(line)},
    )


@contextmanager
def _telegram_alone(engine: sa.Engine) -> Iterator[None]:
    """The worker claims every pending job of every workspace: the cells
    that run it take turns, so one never runs another's job with its model."""
    with engine.connect() as c:
        c.execute(sa.text("SELECT pg_advisory_lock(hashtext('test telegram assistant jobs'))"))
        try:
            yield
        finally:
            c.execute(
                sa.text("SELECT pg_advisory_unlock(hashtext('test telegram assistant jobs'))")
            )
            c.commit()


def _telegram_reply(engine: sa.Engine) -> Place:
    async def place(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
        chat_id = uuid.uuid4().int & 0x7FFFFFFF
        steps = {"n": 0}

        def answer(msgs: Sequence[tuple[str, str]]) -> str:
            steps["n"] += 1
            if steps["n"] == 1:
                return json.dumps({"tool": "get_note", "args": {"id": str(read)}})
            return json.dumps({"tool": "finish", "args": {"output": f"so: {_line(msgs, words)}"}})

        with _telegram_alone(engine):
            async with admin_session() as s:
                await _tg_job(s, org, user, chat_id, "what did the doctor say?")
            set_llm_override(lambda: _EchoLLM(answer))
            set_telegram_api_override(lambda: _FakeTg())
            try:
                assert await assistant_svc.process_pending_jobs(limit=10) >= 1
            finally:
                set_llm_override(None)
                set_telegram_api_override(None)

    return place


async def _email_draft(org: uuid.UUID, user: uuid.UUID, read: uuid.UUID, words: str) -> None:
    """A reply drafted to an email, grounded in a memory written from the
    note (as in ``test_a_draft_grounded_in_a_note_by_retrieval_goes_with_the_note``)."""
    async with tenant_session(str(org), str(user)) as s:
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"Background: {words}",
            operation_id=f"ctx:{uuid.uuid4().hex}",
            namespace="email",
            sources=[("note", str(read))],
            channel_key="email",
        )
        accounts = await email_svc.list_accounts(s, org_id=org)
        acc = accounts[0].id if accounts else await _account(s, org, user)
        incoming = _message(
            None,
            "any news?",
            provider_id=f"p-{uuid.uuid4().hex}",
            header=f"<{uuid.uuid4().hex}@example.test>",
        )
        await email_svc.sync_account(
            s, org_id=org, actor_id=user, account_id=acc, connector=_Mailbox([incoming])
        )
        await email_svc.enqueue_pending_drafts(s, org_id=org, user_id=user, account_id=acc)
        await email_responder.claim_pending(s, limit=10)
        jobs = (
            (
                await s.execute(
                    select(EmailResponderJob).where(EmailResponderJob.draft_reply.is_(None))
                )
            )
            .scalars()
            .all()
        )
        for job in jobs:
            await email_responder.draft_job(
                s,
                org_id=org,
                actor_id=user,
                job_id=job.id,
                provider=_EchoLLM(lambda ms: f"About it: {_line(ms, words)}"),  # type: ignore[arg-type]
            )


def _places(engine: sa.Engine) -> dict[str, Place]:
    return {
        "distilled note": _distilled_note,
        "agent run memory": _agent_run_memory,
        "free memory": _free_memory,
        "consolidated memory": _consolidated_memory,
        "kg fact": _kg_fact,
        "kg entity": _kg_entity,
        "assistant note": _assistant_note,
        "assistant rewritten note": _assistant_rewritten_note,
        "assistant task": _assistant_task,
        "assistant comment": _assistant_comment,
        "assistant handoff": _assistant_handoff,
        "telegram reply": _telegram_reply(engine),
        "email draft": _email_draft,
    }


COLUMN = {
    "distilled note": "note_part.body",
    "agent run memory": "memory_blobs.text",
    "free memory": "memory_blobs.text",
    "consolidated memory": "memory_blobs.text",
    "kg fact": "kg_entity.name",
    "kg entity": "kg_entity.name",
    "assistant note": "note_part.body",
    "assistant rewritten note": "note_part.body",
    "assistant task": "tasks.title",
    "assistant comment": "comments.body",
    "assistant handoff": "note_part.body",
    "telegram reply": "telegram_assistant_jobs.reply_text",
    "email draft": "email_responder_jobs.draft_reply",
}
PLACES = list(COLUMN)


# --- actions ------------------------------------------------------------------


@dataclass
class _Scene:
    """What an action leaves to check: the words of a host's own part, which
    stay, when there is a host that stays. Only the part: what a model wrote
    from the host goes whole, the host's words with it (point 4)."""

    host_words: str | None = None


Produce = Callable[[uuid.UUID], Awaitable[None]]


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


async def _bin(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> None:
    async with _person(org, user) as s:
        note = await s.get(Note, note_id)
        assert note is not None
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=note_id, expected_version=note.version
        )


async def _host(org: uuid.UUID, user: uuid.UUID, name: str) -> tuple[uuid.UUID, str]:
    words = _marker()
    async with tenant_session(str(org), str(user)) as s:
        return (await _note(s, org, user, name, f"{name}'s own {words}")).id, words


async def _delete_for_good(org: uuid.UUID, user: uuid.UUID, words: str) -> uuid.UUID:
    part = (await _parts_with(org, user, words))[0]
    async with _person(org, user) as s:
        await note_parts.trash_part(s, org_id=org, actor_id=user, part_id=part.id)
        await note_parts.delete_part(s, org_id=org, actor_id=user, part_id=part.id)
    return part.id


async def _direct(org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce) -> _Scene:
    await made(src)
    return _Scene()


async def _distilled(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    async with tenant_session(str(org), str(user)) as s:
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
    await made(mid)
    return _Scene()


async def _distilled_then_purged(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    async with tenant_session(str(org), str(user)) as s:
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
    await made(mid)
    await _purge(org, user, mid)
    return _Scene()


async def _merged(org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce) -> _Scene:
    host, own = await _host(org, user, "host")
    await _merge(org, user, src, host)
    await made(host)
    return _Scene(host_words=own)


async def _merged_then_host_purged(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    """The merge put the source in the bin, and emptying the bin purges
    every note in it: the source is restored first, so the host goes alone
    and the source is still there to erase."""
    host, _ = await _host(org, user, "host")
    await _merge(org, user, src, host)
    await made(host)
    await _restore(org, user, src)
    await _purge(org, user, host)
    return _Scene()


async def _merged_twice(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    host, own = await _host(org, user, "host")
    last, _ = await _host(org, user, "last")
    await _merge(org, user, src, host)
    await _merge(org, user, host, last)
    await made(last)
    # The first host's own part is in the last note now: it came from no
    # text of the source, and stays.
    return _Scene(host_words=own)


async def _merged_twice_middle_purged(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    host, own = await _host(org, user, "host")
    last, _ = await _host(org, user, "last")
    await _merge(org, user, src, host)
    await _merge(org, user, host, last)
    # Both are in the bin: the source restored, the middle note purged alone.
    await _restore(org, user, src)
    await _purge(org, user, host)
    await made(last)
    return _Scene(host_words=own)


async def _merged_then_part_deleted(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    """Written from the host while it held the part; the part then deleted
    for good from the host."""
    host, own = await _host(org, user, "host")
    await _merge(org, user, src, host)
    await made(host)
    await _delete_for_good(org, user, m)
    return _Scene(host_words=own)


async def _merged_part_restored(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    """The part deleted for good from the host, and brought back by restoring
    a revision of the host that held it, under its own id."""
    host, own = await _host(org, user, "host")
    await _merge(org, user, src, host)
    part_id = await _delete_for_good(org, user, m)
    async with _person(org, user) as s:
        revisions = (
            (
                await s.execute(
                    select(EntityRevision)
                    .where(EntityRevision.entity_id == host)
                    .order_by(EntityRevision.started_at.desc())
                )
            )
            .scalars()
            .all()
        )
        held = next(
            r for r in revisions if str(part_id) in json.dumps((r.snapshot or {}).get("parts"))
        )
        note = await s.get(Note, host)
        assert note is not None
        await nt.restore_revision(
            s,
            org_id=org,
            actor_id=user,
            note_id=host,
            revision_id=held.id,
            expected_version=note.version,
            fields=["transcript"],
        )
    assert [p.id for p in await _parts_with(org, user, m)] == [part_id]
    await made(host)
    return _Scene(host_words=own)


async def _binned(org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce) -> _Scene:
    await made(src)
    await _bin(org, user, src)
    return _Scene()


async def _restore(org: uuid.UUID, user: uuid.UUID, note_id: uuid.UUID) -> None:
    async with _person(org, user) as s:
        note = (
            await s.execute(
                select(Note).where(Note.id == note_id).execution_options(include_deleted=True)
            )
        ).scalar_one()
        await nt.restore_note(
            s, org_id=org, actor_id=user, note_id=note_id, expected_version=note.version
        )


async def _restored_from_bin(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    await _bin(org, user, src)
    await _restore(org, user, src)
    await made(src)
    return _Scene()


async def _moved_to_another_project(
    org: uuid.UUID, user: uuid.UUID, src: uuid.UUID, m: str, made: Produce
) -> _Scene:
    async with _person(org, user) as s:
        there = await taxonomy.create_project(
            s, org_id=org, actor_id=user, name=f"elsewhere {uuid.uuid4().hex[:6]}"
        )
        await tag_assignment.move_to_project(
            s, org_id=org, actor_id=user, entity="note", entity_id=src, project_tag_id=there.id
        )
    await made(src)
    return _Scene()


Action = Callable[[uuid.UUID, uuid.UUID, uuid.UUID, str, Produce], Awaitable[_Scene]]

ACTIONS: dict[str, Action] = {
    "direct": _direct,
    "distilled": _distilled,
    "distilled, then purged": _distilled_then_purged,
    "merged": _merged,
    "merged, then the host purged": _merged_then_host_purged,
    "merged twice": _merged_twice,
    "merged twice, the middle purged": _merged_twice_middle_purged,
    "merged, then the part deleted for good": _merged_then_part_deleted,
    "merged, the part restored by a revision": _merged_part_restored,
    "binned": _binned,
    "restored from the bin": _restored_from_bin,
    "moved to another project": _moved_to_another_project,
}


# --- the cells ----------------------------------------------------------------


def _own_parts(engine: sa.Engine, words: str) -> int:
    """The parts that hold a host's own words as the person wrote them."""
    with engine.connect() as c:
        return int(
            c.execute(
                sa.text("SELECT count(*) FROM note_part WHERE body LIKE :w"),
                {"w": f"%'s own {words}"},
            ).scalar_one()
        )


@pytest.mark.parametrize("action", list(ACTIONS))
@pytest.mark.parametrize("place", PLACES)
async def test_cell(
    owner: sa.Engine,  # noqa: F811
    place: str,
    action: str,
) -> None:
    org, user = await _org()
    m, k = _marker(), _marker()
    write = _places(owner)[place]
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        bystander = (await _note(s, org, user, "bystander", f"unrelated {k}")).id
    await write(org, user, bystander, k)

    tag = _marker()

    async def made(read: uuid.UUID) -> None:
        await write(org, user, read, f"{m} {tag}")

    scene = await ACTIONS[action](org, user, src, m, made)
    # The place holds the source's words when the erasure begins: a cell
    # whose product was never written, or went before the erasure (with a
    # purge), tests nothing and fails here.
    assert COLUMN[place] in _where(owner, tag), f"{place} holds nothing {action}"
    kept = _where(owner, k)
    own = _own_parts(owner, scene.host_words) if scene.host_words else 0

    await _erase(org, user, src)

    assert _where(owner, m) == []
    assert _where(owner, k) == kept
    if scene.host_words:
        assert own == 1
        assert _own_parts(owner, scene.host_words) == own
    async with tenant_session(str(org), str(user)) as s:
        assert await s.get(Note, bystander) is not None


# --- the backfill -------------------------------------------------------------


def _forget_lineage(engine: sa.Engine, org: uuid.UUID) -> None:
    """What the migration found: no record of any generation, then the
    backfill, as the migration runs it."""
    mig = _migration()
    trigger = "TRIGGER trg_generation_source_same_workspace"
    with engine.begin() as conn:
        for table in ("generation_source", "note_derivation"):
            conn.execute(sa.text(f"DELETE FROM {table} WHERE org_id = :o"), {"o": org})  # noqa: S608 (two literals)
        # A memory and an entity cited only the note they were written from.
        conn.execute(
            sa.text(
                "DELETE FROM blob_sources b USING memory_blobs mb "
                "WHERE b.blob_id = mb.id AND mb.org_id = :o AND b.source_kind = 'note' "
                "AND NOT EXISTS (SELECT 1 FROM notes n WHERE n.id::text = b.source_id "
                "                AND n.origin_model_id IS NOT NULL) "
                "AND b.source_id NOT IN (SELECT source_id FROM blob_sources x "
                "                        WHERE x.blob_id = b.blob_id AND x.chunk_index > 0)"
            ),
            {"o": org},
        )
        conn.execute(
            sa.text(
                "DELETE FROM kg_entity_source s USING notes n "
                "WHERE s.source_note_id = n.id AND s.org_id = :o AND n.origin_model_id IS NULL"
            ),
            {"o": org},
        )
        conn.execute(sa.text(f"ALTER TABLE generation_source DISABLE {trigger}"))
        for statement in (mig._BACKFILL_LINKS, mig._BACKFILL_REVISIONS, *mig._BACKFILL_LINEAGE):
            conn.exec_driver_sql(statement)
        conn.execute(sa.text(f"ALTER TABLE generation_source ENABLE {trigger}"))


@pytest.mark.parametrize(
    "place", ["agent run memory", "free memory", "consolidated memory", "kg fact", "kg entity"]
)
async def test_written_from_a_distillation_before_the_migration(
    owner: sa.Engine,  # noqa: F811
    place: str,
) -> None:
    """Written from a distillation before the lineage was recorded; the
    migration runs; the distillation is purged; the source is erased."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
        mid = await _approved_distillation(s, org, user, src, f"distilled {m}")
    await _places(owner)[place](org, user, mid, m)
    _forget_lineage(owner, org)
    with owner.connect() as c:
        # The backfill tied the place to the source.
        tied = c.execute(
            sa.text(
                "SELECT count(*) FROM blob_sources WHERE org_id = :o AND source_id = :s "
                "UNION ALL SELECT count(*) FROM generation_source "
                "WHERE org_id = :o AND source_note_id = :src AND kg_edge_id IS NOT NULL "
                "UNION ALL SELECT count(*) FROM kg_entity_source "
                "WHERE org_id = :o AND source_note_id = :src"
            ),
            {"o": org, "s": str(src), "src": src},
        ).scalars()
        assert sum(tied) > 0
    await _purge(org, user, mid)
    await _erase(org, user, src)
    assert _where(owner, m) == []


# --- the erasure of a note in between -----------------------------------------


async def test_the_erasure_of_a_middle_note_leaves_what_came_before_it(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> host -> last, the host erased. What the source wrote before
    any merge (a distillation, a memory, a fact), the source's revisions and
    the last note's own words stay: they came from no text of the host. The
    source's part, which passed through the host, goes."""
    org, user = await _org()
    m, before = _marker(), _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
    await _distilled_note(org, user, src, before)
    await _free_memory(org, user, src, before)
    await _kg_fact(org, user, src, before)
    host, host_own = await _host(org, user, "host")
    last, last_own = await _host(org, user, "last")
    await _merge(org, user, src, host)
    await _merge(org, user, host, last)
    kept = _where(owner, before)
    async with tenant_session(str(org), str(user)) as s:
        revisions = (
            await s.execute(
                select(sa.func.count())
                .select_from(EntityRevision)
                .where(EntityRevision.entity_id == src)
            )
        ).scalar_one()
    await _erase(org, user, host)
    assert _where(owner, before) == kept
    assert _where(owner, host_own) == []
    assert "note_part.body" in _where(owner, last_own)
    async with tenant_session(str(org), str(user)) as s:
        assert (
            await s.execute(
                select(sa.func.count())
                .select_from(EntityRevision)
                .where(EntityRevision.entity_id == src)
            )
        ).scalar_one() == revisions


async def test_the_erasure_of_the_source_leaves_the_host_s_own_part_merged_on(
    owner: sa.Engine,  # noqa: F811
) -> None:
    """source -> host -> last, a model then writes into the host's work, and
    the source is erased: the host's own part, now in the last note, stays."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "source", f"diagnosis {m}")).id
    host, own = await _host(org, user, "host")
    last, last_own = await _host(org, user, "last")
    await _merge(org, user, src, host)
    await _merge(org, user, host, last)
    await _erase(org, user, src)
    assert _where(owner, m) == []
    assert "note_part.body" in _where(owner, own)
    assert "note_part.body" in _where(owner, last_own)
