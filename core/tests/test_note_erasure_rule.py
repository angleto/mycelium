"""The rule of the erasure of a note (docs/adr/0106), one row per kind.

``GOES`` are what is certainly only the note's: its distillations nobody has
touched, the memories a model derived from it, its facts. ``STAYS`` is
everything else. Each case writes one thing from a
source note through the product's own path, has the person erase the source,
and compares every row of the workspace in ``WATCHED`` before and after, read
as the owner of the tables:

- a row still there is the same byte for byte;
- a row that went belongs to something the response lists as erased;
- the thing written is listed where its table says: erased, or kept.

Then the acts that touch what stayed still work: emptying the bin, a merge, an
edit of the task the assistant wrote, and the erasure of a note that stayed.

Observed failing, with ``test_verify_gdpr_minimal_attacks`` and
``test_note_erasure_derivatives``, with one condition of ``note_erasure`` taken
out at a time: changes to the distillation ignored, its other sources ignored,
any generated note taken for a distillation, every memory deletable, no
distillation taken.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Awaitable, Callable, Sequence

import pytest
import sqlalchemy as sa
from sqlalchemy import select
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
from test_verify_ef7d062d_r2_attacks import (  # type: ignore[import-not-found]
    _EchoLLM,
    _FakeTg,
    _found,
    _handoff,
)

from mycelium_core.ai_providers import set_llm_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.email import EmailResponderJob
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import Note
from mycelium_core.models.note_derivation import NoteDerivation
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_handoff import TaskHandoff
from mycelium_core.models.telegram import TelegramAssistantJob
from mycelium_core.services import agent_runtime as runtime
from mycelium_core.services import (
    annotations,
    email_responder,
    entity_revisions,
    garden_review,
    handoff_form,
    kg,
    note_derivation,
    note_parts,
    trash,
    work_handoff,
)
from mycelium_core.services import assistant as assistant_svc
from mycelium_core.services import decomposition as decomp
from mycelium_core.services import email as email_svc
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as nt
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.note_erasure import KeptKind, NoteErasure, gdpr_erase_note
from mycelium_core.telegram_client import set_telegram_api_override

Ids = tuple[uuid.UUID, uuid.UUID]
#: Writes one thing from the source ``src``, whose text holds ``m``; returns
#: its kind and id.
Case = Callable[[Ids, uuid.UUID, str], Awaitable[tuple[KeptKind, uuid.UUID]]]

WATCHED = (
    "notes",
    "note_part",
    "note_part_trash",
    "entity_revision",
    "tasks",
    "comments",
    "task_handoffs",
    "task_contract_revisions",
    "notifications",
    "telegram_assistant_jobs",
    "email_responder_jobs",
    "memory_blobs",
    "kg_edge",
    "kg_entity",
)


def _rows(engine: sa.Engine, org: uuid.UUID) -> dict[tuple[str, str], dict[str, object]]:
    found: dict[tuple[str, str], dict[str, object]] = {}
    with engine.connect() as c:
        for table in WATCHED:
            for (row,) in c.execute(
                # A table name from the tuple above.
                sa.text(f"SELECT to_jsonb(t) FROM {table} t WHERE org_id = :o"),  # noqa: S608
                {"o": org},
            ):
                # The proposal a revision replaced can go: the foreign key
                # empties the link (``Reach.REFERENCE``).
                row.pop("revises_note_id", None)
                found[(table, row["id"])] = row
    return found


async def _erase(ids: Ids, note_id: uuid.UUID) -> NoteErasure:
    org, user = ids
    async with _person(org, user) as s:
        return await gdpr_erase_note(s, org_id=org, actor_id=user, note_id=note_id)


async def _other(ids: Ids, title: str = "other") -> uuid.UUID:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return (await _note(s, *ids, title, "words of another note")).id


async def _part_of(s: object, note_id: uuid.UUID) -> NotePart:
    return (  # type: ignore[no-any-return]
        await s.execute(select(NotePart).where(NotePart.note_id == note_id))  # type: ignore[attr-defined]
    ).scalar_one()


# --- goes ---------------------------------------------------------------------


async def _distillation(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """Approved by the person: a decision about the text, not an edit of it."""
    async with _person(*ids) as s:
        return KeptKind.note, await _approved_distillation(s, *ids, src, f"distilled {m}")


async def _distilled_twice(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, first = await _distillation(ids, src, m)
    return await _distillation(ids, first, m)


async def _distillation_in_the_bin(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
        await nt.soft_delete_note(
            s, org_id=ids[0], actor_id=ids[1], note_id=note_id, expected_version=note.version
        )
    return KeptKind.note, note_id


async def _assistant_note(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    await _assistant(ids, src, m, "create_note", lambda line: {"title": "x", "text": line})
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return KeptKind.note, (
            await s.execute(
                select(NoteDerivation.derived_note_id).where(NoteDerivation.source_note_id == src)
            )
        ).scalar_one()


async def _memory(
    ids: Ids, m: str, *sources: tuple[str, uuid.UUID], model: str | None = "test-model"
) -> tuple[KeptKind, uuid.UUID]:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        blob = await memory_svc.write_blob(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            text_body=f"remembered {m}",
            operation_id=uuid.uuid4().hex,
            sources=[(kind, str(i)) for kind, i in sources],
            origin_model_id=model,
        )
        return KeptKind.memory, blob.id


async def _memory_of_it(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    return await _memory(ids, m, ("note", src))


async def _memory_that_names_no_model(
    ids: Ids, src: uuid.UUID, m: str
) -> tuple[KeptKind, uuid.UUID]:
    return await _memory(ids, m, ("note", src), model=None)


async def _memory_of_it_and_its_distillation(
    ids: Ids, src: uuid.UUID, m: str
) -> tuple[KeptKind, uuid.UUID]:
    _, distilled = await _distillation(ids, src, m)
    return await _memory(ids, m, ("note", src), ("note", distilled))


async def _fact(ids: Ids, read: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        who = await kg.ensure_entity(s, org_id=ids[0], name=f"Paolo {m}", entity_type="person")
        where = await kg.ensure_entity(s, org_id=ids[0], name="Milano", entity_type="place")
        edge = await kg.add_fact(
            s,
            org_id=ids[0],
            subject_id=who.id,
            predicate="lives_in",
            object_id=where.id,
            source_note_id=read,
        )
        return KeptKind.kg_fact, edge.id


async def _run_note(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """The work note an agent run writes for its task."""
    org, user = ids
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="call")
        reads = note_derivation.ReadSet()
        await reads.read_note(s, src)
        note = await runtime._write_note(
            s,
            org_id=org,
            actor_id=user,
            task=task,
            title="work",
            text=f"learned {m}",
            reads=reads,
            model_id="test-model",
        )
        return KeptKind.note, note.id


GOES: dict[str, Case] = {
    "a distillation the person approved": _distillation,
    "a distillation of a distillation": _distilled_twice,
    "a distillation in the bin": _distillation_in_the_bin,
    "a memory a model derived from it": _memory_of_it,
    "a memory a model derived from it and its distillation": _memory_of_it_and_its_distillation,
    "a fact read in it": _fact,
}


# --- stays --------------------------------------------------------------------


async def _assistant(
    ids: Ids, src: uuid.UUID, m: str, tool: str, args: Callable[[str], object]
) -> None:
    await _turn(
        *ids,
        _scripted(
            lambda _: ("get_note", {"id": str(src)}),
            lambda ms: (tool, args(_found(ms, m))),
        ),
    )


async def _edited_distillation(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        part = await _part_of(s, note_id)
        await note_parts.update_part(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            part_id=part.id,
            expected_version=part.version,
            body=f"my own reading of {m}",
        )
    return KeptKind.note, note_id


async def _retitled_distillation(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
        await nt.update_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=note_id,
            expected_version=note.version,
            title="the title I gave it",
        )
    return KeptKind.note, note_id


async def _commented_distillation(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, note_id = await _distillation(ids, src, m)
    async with _person(*ids) as s:
        part = await _part_of(s, note_id)
        await annotations.create_comment(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            doc_kind="note_part",
            doc_id=part.id,
            body="ask him again",
        )
    return KeptKind.note, note_id


async def _pattern(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    other = await _other(ids)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        for n in (src, other):
            (await nt.get_note(s, org_id=ids[0], note_id=n)).is_archived = True
        await s.flush()
        made = await decomp.extract_cluster_pattern(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            source_note_ids=[src, other],
            synthesized_text=f"pattern over {m}",
            origin_model_id="test-model",
        )
        assert made.note_id is not None
        return KeptKind.note, made.note_id


async def _rewritten_note(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    mine = await _other(ids, "mine")
    await _assistant(ids, src, m, "update_note", lambda line: {"id": str(mine), "text": line})
    return KeptKind.note, mine


async def _host(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    host = await _other(ids, "host")
    async with _person(*ids) as s:
        await note_parts.merge_notes(
            s, org_id=ids[0], actor_id=ids[1], source_note_id=src, target_note_id=host
        )
    return KeptKind.note, host


async def _distillation_of_the_host(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, host = await _host(ids, src, m)
    return await _distillation(ids, host, m)


async def _fact_of_the_host(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, host = await _host(ids, src, m)
    return await _fact(ids, host, m)


async def _memory_of_the_host(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, host = await _host(ids, src, m)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        blob = (
            await memory_svc.write_memory(
                s,
                org_id=ids[0],
                actor_id=ids[1],
                project_id=None,
                text_body=f"remembered {m}",
                operation_id=uuid.uuid4().hex,
                sources=[("note", str(host))],
            )
        ).blob
        return KeptKind.memory, blob.id


async def _memory_of_two_notes(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    return await _memory(ids, m, ("note", src), ("note", await _other(ids)))


async def _existing_task(ids: Ids) -> uuid.UUID:
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return (await tasks_svc.create_task(s, org_id=ids[0], actor_id=ids[1], title="call")).id


async def _memory_of_a_task(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    return await _memory(ids, m, ("note", src), ("task", await _existing_task(ids)))


async def _task(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    await _assistant(
        ids, src, m, "create_task", lambda line: {"title": f"call {m}", "description": line}
    )
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return KeptKind.task, (await s.execute(select(Task.id))).scalar_one()


async def _comment(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    task = await _existing_task(ids)
    await _assistant(ids, src, m, "add_task_comment", lambda line: {"id": str(task), "body": line})
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return KeptKind.comment, (await s.execute(select(Annotation.id))).scalar_one()


async def _reply_to_the_comment(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    _, parent = await _comment(ids, src, m)
    async with _person(*ids) as s:
        task_id = (await s.execute(select(Task.id))).scalar_one()
        reply = await annotations.create_comment(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            doc_kind="task_description",
            doc_id=task_id,
            body="I will",
            parent_id=parent,
        )
        return KeptKind.comment, reply.id


async def _handoff_part(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """The task's work note, which holds the handoff, is what stays."""
    task = await _existing_task(ids)
    await _assistant(
        ids,
        src,
        m,
        "write_task_handoff",
        lambda line: {"id": str(task), "handoff": _handoff(line)},
    )
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return KeptKind.note, (await s.execute(select(Note.id).where(Note.id != src))).scalar_one()


async def _assistant_reply(
    engine: sa.Engine, ids: Ids, src: uuid.UUID, m: str
) -> tuple[KeptKind, uuid.UUID]:
    steps = {"n": 0}

    def answer(msgs: Sequence[tuple[str, str]]) -> str:
        steps["n"] += 1
        if steps["n"] == 1:
            return json.dumps({"tool": "get_note", "args": {"id": str(src)}})
        return json.dumps({"tool": "finish", "args": {"output": f"so: {_found(msgs, m)}"}})

    # The worker claims every pending job of every workspace: two tests that
    # run it take turns, so neither runs the other's job with its model.
    turn = "pg_advisory_{}(hashtext('test telegram assistant jobs'))"
    with engine.connect() as c:
        c.execute(sa.text(f"SELECT {turn.format('lock')}"))
        try:
            async with admin_session() as s:
                await _tg_job(s, *ids, uuid.uuid4().int & 0x7FFFFFFF, "what did he say?")
            set_llm_override(lambda: _EchoLLM(answer))
            set_telegram_api_override(lambda: _FakeTg())
            try:
                assert await assistant_svc.process_pending_jobs(limit=10) >= 1
            finally:
                set_llm_override(None)
                set_telegram_api_override(None)
        finally:
            c.execute(sa.text(f"SELECT {turn.format('unlock')}"))
            c.commit()
    # The queue is open to every workspace (its policy hides nothing), so the
    # job is looked up by its own: another test's is there too, whenever one
    # that enqueues ran before on the same database.
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        return KeptKind.assistant_reply, (
            await s.execute(
                select(TelegramAssistantJob.id).where(TelegramAssistantJob.org_id == ids[0])
            )
        ).scalar_one()


async def _email_draft(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """Grounded in a memory of the note, retrieved for context."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await memory_svc.write_blob(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            text_body=f"any news of {m}",
            operation_id=uuid.uuid4().hex,
            namespace="email",
            sources=[("note", str(src))],
            channel_key="email",
        )
        acc = await _account(s, *ids)
        incoming = _message(
            None,
            "any news?",
            provider_id=uuid.uuid4().hex,
            header=f"<{uuid.uuid4().hex}@example.test>",
        )
        await email_svc.sync_account(
            s, org_id=ids[0], actor_id=ids[1], account_id=acc, connector=_Mailbox([incoming])
        )
        await email_svc.enqueue_pending_drafts(s, org_id=ids[0], user_id=ids[1], account_id=acc)
        await email_responder.claim_pending(s, limit=10)
        job_id: uuid.UUID = (await s.execute(select(EmailResponderJob.id))).scalar_one()
        await email_responder.draft_job(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            job_id=job_id,
            provider=_EchoLLM(lambda ms: f"About it: {_found(ms, m)}"),  # type: ignore[arg-type]
        )
    return KeptKind.email_draft, job_id


async def _run_note_with_a_handoff(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """Another session's handoff in the work note the run wrote."""
    kind, note_id = await _run_note(ids, src, m)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        task_id = (await s.execute(select(Task.id))).scalar_one()
        done = await work_handoff.write(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            task_id=task_id,
            handoff=handoff_form.from_model(_handoff("called him")),
        )
        assert done.note_id == note_id
    return kind, note_id


async def _revised_distillation(ids: Ids, src: uuid.UUID, m: str) -> tuple[KeptKind, uuid.UUID]:
    """A model wrote it again after reading what the person said of the first."""
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        first = await decomp.distill_note(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=src,
            distilled_text=f"distilled {m}",
            origin_model_id="test-model",
        )
        note = await nt.get_note(
            s, org_id=ids[0], note_id=first.distilled_note_id, include_gated=True
        )
        revision = await garden_review.revise_node(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            note_id=note.id,
            text=f"distilled again {m}",
            origin_model_id="test-model",
            expected_version=note.version,
        )
        return KeptKind.note, revision.id


STAYS: dict[str, Case] = {
    "a work note an agent run wrote": _run_note,
    "a note the assistant wrote": _assistant_note,
    "a revision of its distillation": _revised_distillation,
    "a memory that names no model": _memory_that_names_no_model,
    "a run's work note with another's handoff": _run_note_with_a_handoff,
    "a distillation the person edited": _edited_distillation,
    "a distillation the person retitled": _retitled_distillation,
    "a distillation with a comment on it": _commented_distillation,
    "a pattern over it and another note": _pattern,
    "a person's note the assistant rewrote": _rewritten_note,
    "the host it was merged into": _host,
    "a distillation of the host": _distillation_of_the_host,
    "a fact read in the host": _fact_of_the_host,
    "a memory of the host": _memory_of_the_host,
    "a memory citing it and another note": _memory_of_two_notes,
    "a memory citing it and a task": _memory_of_a_task,
    "a task the assistant wrote": _task,
    "a comment the assistant wrote": _comment,
    "a person's reply to that comment": _reply_to_the_comment,
    "the work note of a handoff written from it": _handoff_part,
    "a drafted email": _email_draft,
}


async def _erased_and_compared(
    engine: sa.Engine, ids: Ids, src: uuid.UUID, kind: KeptKind, made: uuid.UUID
) -> NoteErasure:
    """Erase the source; every row still there is unchanged, and every row
    that went belongs to what the response lists."""
    before = _rows(engine, ids[0])
    res = await _erase(ids, src)
    after = _rows(engine, ids[0])
    assert {k: r for k, r in after.items() if before.get(k) != r} == {}
    gone: dict[str, set[str]] = {}
    for table, key in before.keys() - after.keys():
        gone.setdefault(table, set()).add(key)
    notes, parts = {str(n) for n in res.note_ids}, {str(p) for p in res.part_ids}
    assert gone.pop("notes") == notes
    assert gone.pop("note_part", set()) | gone.pop("note_part_trash", set()) == parts
    assert gone.pop("memory_blobs", set()) == {str(b) for b in res.memory_blob_ids}
    assert gone.pop("kg_edge", set()) == {str(f) for f in res.kg_fact_ids}
    for key in gone.pop("entity_revision", set()):
        assert before["entity_revision", key]["entity_id"] in notes
    # An entity named only by a fact that went.
    assert not gone.pop("kg_entity", set()) or res.kg_fact_ids
    assert gone == {}
    erased = {*res.note_ids, *res.memory_blob_ids, *res.kg_fact_ids}
    assert not erased & {i for _, i in res.kept}
    with engine.connect() as c:
        cited = c.execute(
            select(sa.func.count())
            .select_from(BlobSource)
            .where(BlobSource.source_id.in_([*notes, *parts]))
        ).scalar_one()
    assert cited == 0, "a memory still cites what went"
    return res


async def _source(ids: Ids, m: str) -> uuid.UUID:
    async with _person(*ids) as s:
        return (await _note(s, *ids, "visit", f"Paolo said {m}")).id


@pytest.mark.parametrize("what", GOES)
async def test_written_only_from_the_note_goes(
    owner: sa.Engine,  # noqa: F811
    what: str,
) -> None:
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    kind, made = await GOES[what](ids, src, m)
    res = await _erased_and_compared(owner, ids, src, kind, made)
    listed = {
        KeptKind.note: res.note_ids,
        KeptKind.memory: res.memory_blob_ids,
        KeptKind.kg_fact: res.kg_fact_ids,
    }
    assert made in listed[kind]
    assert res.kept == ()
    assert _where(owner, m) == []


@pytest.mark.parametrize("what", [*STAYS, "a reply of the assistant"])
async def test_everything_else_stays_as_it_was_and_is_named(
    owner: sa.Engine,  # noqa: F811
    what: str,
) -> None:
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    if what in STAYS:
        kind, made = await STAYS[what](ids, src, m)
    else:
        kind, made = await _assistant_reply(owner, ids, src, m)
    turns = sa.text("SELECT turns FROM telegram_conversations WHERE user_id = :u")
    with owner.connect() as c:
        said = c.execute(turns, {"u": ids[1]}).all()
    res = await _erased_and_compared(owner, ids, src, kind, made)
    assert (kind, made) in res.kept
    assert src in res.note_ids and made not in res.note_ids
    with owner.connect() as c:
        assert c.execute(turns, {"u": ids[1]}).all() == said


async def test_a_handoff_that_stays_loses_the_link_to_an_artifact_that_went(
    owner: sa.Engine,  # noqa: F811
) -> None:
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, artifact = await _run_note(ids, src, m)
    after = await _existing_task(ids)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        before = (await s.execute(select(Task.id).where(Task.id != after))).scalar_one()
        s.add(
            TaskHandoff(
                org_id=ids[0],
                predecessor_task_id=before,
                successor_task_id=after,
                message="over to you",
                artifact_note_id=artifact,
            )
        )
    await _erase(ids, artifact)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        left = (await s.execute(select(TaskHandoff))).scalar_one()
        assert (left.message, left.artifact_note_id) == ("over to you", None)


async def test_a_memory_left_with_no_citation_is_swept_by_no_bin_or_retention() -> None:
    """Every path that deletes a memory by its provenance looks it up by a
    source it cites, so one that cites nothing is found by none of them."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, memory = await _memory_that_names_no_model(ids, src, m)
    binned, expired = await _other(ids, "binned"), await _other(ids, "expired")
    res = await _erase(ids, src)
    assert res.kept == ((KeptKind.memory, memory),)

    async def bin_it(note_id: uuid.UUID) -> None:
        async with _person(*ids) as s:
            note = await nt.get_note(s, org_id=ids[0], note_id=note_id)
            await nt.soft_delete_note(
                s, org_id=ids[0], actor_id=ids[1], note_id=note_id, expected_version=note.version
            )

    await bin_it(binned)
    async with _person(*ids) as s:
        await trash.empty_trash(s, org_id=ids[0], actor_id=ids[1])
    await bin_it(expired)
    async with tenant_session(str(ids[0]), str(ids[1])) as s:
        await s.execute(
            sa.update(Note).values(deleted_at=sa.func.now() - sa.text("interval '9 years'"))
        )
        assert await entity_revisions.hard_delete_soft_deleted(s, after_days=90) == (0, 1)
        assert (
            await s.execute(select(MemoryBlob.text).where(MemoryBlob.id == memory))
        ).scalar_one()


async def test_a_memory_a_person_rewrote_is_the_person_s() -> None:
    """The write that finds a near copy puts its text in the memory it finds,
    which then names the author of that text and not of the one it replaced."""
    ids, m = await _org(), _marker()
    src = await _source(ids, m)
    _, derived = await _memory_of_it(ids, src, m)
    async with _person(*ids) as s:
        mine = await memory_svc.write_memory(
            s,
            org_id=ids[0],
            actor_id=ids[1],
            project_id=None,
            text_body=f"remembered {m}",
            operation_id=uuid.uuid4().hex,
            sources=[("note", str(src))],
            dedupe=True,
        )
    assert mine.merged_into is not None and mine.blob.id == derived
    res = await _erase(ids, src)
    assert res.kept == ((KeptKind.memory, derived),)


async def test_what_stayed_still_works(owner: sa.Engine) -> None:  # noqa: F811
    """The erasure leaves no row in a state another act trips on."""
    ids, m = await _org(), _marker()
    org, user = ids
    src = await _source(ids, m)
    _, task_id = await _task(ids, src, m)
    _, edited = await _edited_distillation(ids, src, m)
    _, host = await _host(ids, src, m)
    await _erase(ids, src)

    async with _person(org, user) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=task_id)
        await tasks_svc.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task_id,
            expected_version=task.version,
            values={"title": "call him"},
        )
    async with _person(org, user) as s:
        await note_parts.merge_notes(
            s, org_id=org, actor_id=user, source_note_id=edited, target_note_id=host
        )
    async with _person(org, user) as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)
    async with _person(org, user) as s:
        assert m in await nt.get_body(s, note_id=host)
        assert (await tasks_svc.get_task(s, org_id=org, task_id=task_id)).title == "call him"
    assert (await _erase(ids, host)).note_ids == (host,)
