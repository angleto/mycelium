"""The erasure of a note deletes what is only its own, and the records and
locks it relies on (task ef7d062d, docs/adr/0106).

Found by the independent verification of 2.6.3: after ``gdpr_erase_note`` of a
source, the note distilled from it was still the first hit of the query that
found the source (eval scenario ``erasure_propagation``, 3 events out of 3).

The main test plants a marker in the source, lets it travel into what is
written only from it (a distillation, a distillation of that, an agent's
memory, a fact, an attachment), erases the source, and reads every text-like
and binary column of every table in the database, as the owner, for the
marker. What stays is measured in ``test_note_erasure_rule``."""

from __future__ import annotations

import asyncio
import json
import logging
import logging.config
import os
import uuid
from collections.abc import Iterator
from decimal import Decimal
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_ai import FakeLLM
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select, text
from sqlalchemy.exc import DBAPIError, IntegrityError

from mycelium_core.ai_providers import LLMResult, set_llm_override
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError, ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_derivation import NoteDerivation
from mycelium_core.models.note_part import NotePart
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import attachments as att_svc
from mycelium_core.services import (
    billing,
    comment_search,
    kg,
    note_erasure,
    note_links,
    taxonomy,
    trash,
)
from mycelium_core.services import decomposition as decomp
from mycelium_core.services import entity_revisions as revs
from mycelium_core.services import garden_review as review
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import note_parts as parts_svc
from mycelium_core.services import notes as nt
from mycelium_core.services.auth import signup
from mycelium_core.services.retrieval.types import ANY_PROJECT
from mycelium_core.services.taxonomy import ClientInput


@pytest.fixture(autouse=True)
def _providers() -> Iterator[None]:
    set_llm_override(FakeLLM)
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_llm_override(None)
        set_embedder_override(None)


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


def _marker() -> str:
    return f"zq{uuid.uuid4().hex[:12]}"


def _person(org: uuid.UUID, user: uuid.UUID, project: str | None = None) -> Any:
    """A session of the person themself: the erasure is theirs only."""
    return tenant_session(str(org), str(user), project, actor_kind="human_api")


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ERASE",
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        await billing.grant_credits(s, org_id=r.org_id, actor_id=r.user_id, amount=Decimal(1000))
        for model in ("fake-llm", FakeEmbedder.model_id):
            await billing.upsert_rate_card(
                s,
                org_id=r.org_id,
                actor_id=r.user_id,
                model_id=model,
                provider="local",
                values={
                    "credits_per_input": Decimal("0.001"),
                    "credits_per_output": Decimal("0.001"),
                },
            )
    return r.org_id, r.user_id


#: The tables the scan must reach whatever else changes: the logs, where a
#: note's words travel without a foreign key to it.
_LOGS = {"activity_log", "event_outbox"}


def _where(owner: sa.Engine, marker: str) -> list[str]:
    """Every ``table.column`` of the public schema holding ``marker``, read as
    the owner (who sees every workspace). Text-like columns are compared as
    text, binary ones byte for byte; a tsvector holds the lexeme."""
    found: list[str] = []
    scanned: set[str] = set()
    with owner.connect() as c:
        cols = c.execute(
            text(
                "SELECT c.table_name, c.column_name, c.data_type FROM information_schema.columns c"
                " JOIN information_schema.tables t ON t.table_name = c.table_name"
                " AND t.table_schema = c.table_schema"
                " WHERE c.table_schema = 'public' AND t.table_type = 'BASE TABLE'"
                " AND c.data_type IN ('text', 'character varying', 'jsonb', 'json', 'bytea',"
                " 'tsvector', 'ARRAY')"
            )
        ).all()
        for table, column, dtype in cols:
            scanned.add(table)
            if dtype == "bytea":
                cond = f'position(CAST(:m AS bytea) IN "{column}") > 0'
            else:
                cond = f'CAST("{column}" AS text) ILIKE :like'
            hit = c.execute(
                # Names from the catalogue, quoted; the marker is a parameter.
                text(f'SELECT 1 FROM public."{table}" WHERE {cond} LIMIT 1'),  # noqa: S608
                {"m": marker, "like": f"%{marker}%"},
            ).first()
            if hit is not None:
                found.append(f"{table}.{column}")
    assert _LOGS <= scanned, _LOGS - scanned
    return sorted(set(found))


async def _note(s: Any, org: uuid.UUID, user: uuid.UUID, title: str, body: str) -> Note:
    return await nt.create_note(
        s, org_id=org, actor_id=user, kind=NoteKind.text, title=title, text=body
    )


async def _approved_distillation(
    s: Any, org: uuid.UUID, user: uuid.UUID, source: uuid.UUID, body: str
) -> uuid.UUID:
    res = await decomp.distill_note(
        s,
        org_id=org,
        actor_id=user,
        note_id=source,
        distilled_text=body,
        origin_model_id="test-model",
    )
    await review.approve_node(s, org_id=org, actor_id=user, note_id=res.distilled_note_id)
    return res.distilled_note_id


async def test_erasure_leaves_nothing_of_the_note_and_what_is_only_its_own(
    owner: sa.Engine,
) -> None:
    org, user = await _org()
    m = _marker()  # the erased content
    keep = _marker()  # content of the notes that stay
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, f"Source {m}", f"Paolo said {m} on Monday.")
        await parts_svc.create_part(
            s, org_id=org, actor_id=user, note_id=src.id, body=f"second part {m}"
        )
        alone = await _note(s, org, user, f"Alone {keep}", f"independent body {keep}")
        await att_svc.add_attachment(
            s,
            org_id=org,
            actor_id=user,
            note_id=src.id,
            filename="scan.txt",
            mime_type="text/plain",
            data=f"attachment {m}".encode(),
        )
        # An agent's memory citing the source.
        await memory_svc.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=None,
            text_body=f"agent memory: Paolo and {m}",
            operation_id=f"mem-{uuid.uuid4()}",
            namespace="agent",
            sources=[("note", str(src.id))],
            origin_model_id="test-model",
        )
        person = await kg.ensure_entity(s, org_id=org, name=f"Paolo {m}", entity_type="person")
        place = await kg.ensure_entity(s, org_id=org, name="Milano", entity_type="place")
        await kg.add_fact(
            s,
            org_id=org,
            subject_id=person.id,
            predicate="lives_in",
            object_id=place.id,
            source_note_id=src.id,
        )
        d1 = await _approved_distillation(s, org, user, src.id, f"Distilled: {m}")
        # A derivative of the derivative.
        d2 = await _approved_distillation(s, org, user, d1, f"Distilled twice: {m}")
        # Another note and its distillation, which nothing ties to the source.
        proposal = await decomp.distill_note(
            s,
            org_id=org,
            actor_id=user,
            note_id=alone.id,
            distilled_text=f"Distilled: {keep}",
            origin_model_id="test-model",
        )
        keeps = (alone.id, proposal.distilled_note_id)
        src_id, d1_id = src.id, d1
        # What the classifier cached about a derived note.
        await s.execute(
            text(
                "INSERT INTO precomputed_suggestions (id, org_id, node_kind, node_id,"
                " suggestion_type, suggestion_value, confidence, rationale, computed_at)"
                " VALUES (gen_random_uuid(), :o, 'note', :n, 'tag', '{}', 0.5, :r, now())"
            ),
            {"o": str(org), "n": str(d1_id), "r": f"because of {m}"},
        )
        await s.execute(
            text(
                "INSERT INTO classification_jobs (id, org_id, node_kind, node_id, status,"
                " created_at) VALUES (gen_random_uuid(), :o, 'note', :n, 'pending', now())"
            ),
            {"o": str(org), "n": str(d1_id)},
        )
    before = _where(owner, m)
    # An edit of a part logs which fields changed, not their words.
    assert "activity_log.diff" not in before, before

    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)

    assert erased.note_ids[0] == src_id
    assert set(erased.derived_note_ids) == {d1_id, d2}
    assert erased.kept == ()
    assert len(erased.part_ids) >= 2 and len(erased.attachment_ids) == 1
    assert len(erased.kg_fact_ids) == 1 and erased.memory_blob_ids
    assert erased.activity_rows_redacted >= 1
    assert _where(owner, m) == []
    gone = [str(n) for n in (src_id, *erased.derived_note_ids)]
    with owner.connect() as c:
        for table in ("classification_jobs", "precomputed_suggestions"):
            left = c.execute(
                # A table name from the two literals above.
                text(f"SELECT count(*) FROM {table} WHERE node_id = ANY(CAST(:ids AS uuid[]))"),  # noqa: S608
                {"ids": gone},
            ).scalar_one()
            assert left == 0, table
    async with tenant_session(str(org), str(user)) as s:
        for kept in keeps:
            await nt.get_note(s, org_id=org, note_id=kept, include_gated=True)
        hits = await memory_svc.retrieve(
            s,
            org_id=org,
            actor_id=user,
            project_id=ANY_PROJECT,
            query=m,
            operation_id=f"q-{uuid.uuid4()}",
        )
        assert not [h for h in hits if m in h.blob.text]
        kept_hits = await memory_svc.retrieve(
            s,
            org_id=org,
            actor_id=user,
            project_id=ANY_PROJECT,
            query=keep,
            operation_id=f"k-{uuid.uuid4()}",
        )
        assert kept_hits, "the notes that stay are still found"


async def test_erasure_takes_the_search_text_of_the_annotations(
    owner: sa.Engine,
) -> None:
    """An annotation on a part is indexed for search with the passage it
    quotes (docs/adr/0120). Its row goes with the part by a foreign key no
    listener of the search index sees."""
    org, user = await _org()
    marker = _marker()
    async with _person(org, user) as s:
        src = (await _note(s, org, user, "src", f"the plan names {marker} once")).id
        part = (await s.execute(select(NotePart.id).where(NotePart.note_id == src))).scalar_one()
    async with _person(org, user) as s:
        comment = await annotations_svc.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="note_part",
            doc_id=part,
            body=f"why {marker} here",
            anchor_quote=marker,
        )
        comment_id = comment.id

    async def blobs_of_the_annotation() -> list[uuid.UUID]:
        async with _person(org, user) as s:
            rows = await s.execute(
                select(MemoryBlob.id)
                .join(BlobSource, BlobSource.blob_id == MemoryBlob.id)
                .where(
                    BlobSource.source_kind == comment_search.SOURCE_KIND,
                    BlobSource.source_id == str(comment_id),
                )
            )
            return list(rows.scalars())

    assert await blobs_of_the_annotation(), "not indexed: the test would prove nothing"
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    assert await blobs_of_the_annotation() == []
    assert _where(owner, marker) == []


async def test_emptying_the_bin_keeps_what_was_written_from_the_note() -> None:
    """Only the erasure follows the derivation. A person who distils a note
    and then throws the note away keeps the distillation (ADR-0041): emptying
    the bin is not an erasure, and the derivation row goes with the source."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "to bin", "a body to distil")
        d = await _approved_distillation(s, org, user, src.id, "the lesson")
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=src.id, expected_version=src.version
        )
    async with tenant_session(str(org), str(user)) as s:
        await trash.empty_trash(s, org_id=org, actor_id=user)
    async with tenant_session(str(org), str(user)) as s:
        await nt.get_note(s, org_id=org, note_id=d)
        assert await s.scalar(select(func.count()).select_from(NoteDerivation)) == 0


async def test_a_proposal_at_the_gate_is_erased_with_its_source() -> None:
    """A pending proposal is invisible to the ordinary read path, and is
    reached by the erasure of its source all the same."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", "body to distil")
        res = await decomp.distill_note(
            s, org_id=org, actor_id=user, note_id=src.id, distilled_text="pending atom"
        )
        src_id = src.id
    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
        assert erased.derived_note_ids == (res.distilled_note_id,)
        assert await s.get(Note, res.distilled_note_id) is None


async def test_a_distillation_whose_lineage_link_was_removed_stays_and_is_named() -> None:
    """With no ``hypha_of`` link to the source, by a person's act or because the
    distilled note was deleted for good, nothing says which note the text came
    from; the derivation, which nobody can remove, still names it."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", "body to distil")
        d = await _approved_distillation(s, org, user, src.id, "atom")
        await note_links.unlink_notes(
            s,
            org_id=org,
            actor_id=user,
            parent_note_id=src.id,
            child_note_id=d,
            kind="hypha_of",
        )
        src_id = src.id
    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
        assert erased.derived_note_ids == ()
        assert erased.kept == ((note_erasure.KeptKind.note, d),)


@pytest.mark.parametrize(
    "sql",
    [
        "DELETE FROM note_derivation WHERE derived_note_id = :d",
        "UPDATE note_derivation SET created_at = now() WHERE derived_note_id = :d",
    ],
    ids=["delete", "update"],
)
async def test_the_application_cannot_rewrite_a_derivation(sql: str) -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", "body to distil")
        d = await _approved_distillation(s, org, user, src.id, "atom")
    with pytest.raises(DBAPIError) as e:
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text(sql), {"d": d})
    assert "permission denied" in str(e.value)


async def test_a_note_a_model_wrote_names_its_source_or_is_refused() -> None:
    org, user = await _org()
    with pytest.raises(IntegrityError) as e:
        async with tenant_session(str(org), str(user)) as s:
            n = await _note(s, org, user, "orphan", "written by nobody knows what from")
            n.origin_model_id = "some-model"
            await s.flush()
    assert "records no source" in str(e.value)


async def test_a_derivation_never_crosses_workspaces() -> None:
    org_a, user_a = await _org()
    org_b, user_b = await _org()
    async with tenant_session(str(org_b), str(user_b)) as s:
        theirs = (await _note(s, org_b, user_b, "b", "their note")).id
    async with tenant_session(str(org_a), str(user_a)) as s:
        mine = (await _note(s, org_a, user_a, "a", "my note")).id
    with pytest.raises(DBAPIError) as e:
        async with tenant_session(str(org_a), str(user_a)) as s:
            await s.execute(
                text(
                    "INSERT INTO note_derivation (org_id, source_note_id, derived_note_id)"
                    " VALUES (:o, :src, :d)"
                ),
                {"o": str(org_a), "src": str(theirs), "d": str(mine)},
            )
    assert "own workspace" in str(e.value)
    async with _person(org_a, user_a) as s:
        with pytest.raises(NotFoundError):
            await note_erasure.gdpr_erase_note(s, org_id=org_a, actor_id=user_a, note_id=theirs)
    async with tenant_session(str(org_b), str(user_b)) as s:
        await nt.get_note(s, org_id=org_b, note_id=theirs)


class _SlowLLM:
    """A model that answers only when told to: the window between a
    generation reading its source and writing what it made of it."""

    model_id = "slow-llm"

    def __init__(self) -> None:
        self.reading = asyncio.Event()
        self.answer = asyncio.Event()

    async def complete(self, *, system: str | None, messages: Any) -> LLMResult:
        self.reading.set()
        await self.answer.wait()
        return LLMResult(
            text=f"atom of: {messages[-1][1]}", tokens_in=1, tokens_out=1, model_id="slow-llm"
        )


async def _source() -> tuple[uuid.UUID, uuid.UUID, uuid.UUID, str]:
    """(org, user, the note a generation reads, marker)."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", f"the source's words {m}")).id
    return org, user, src, m


async def test_an_erasure_does_not_wait_for_a_model_reading_and_its_reading_is_dropped(
    owner: sa.Engine,
) -> None:
    """A distillation that has read its source and is waiting for the model
    when the erasure starts: the erasure does not wait for the model, and
    the distillation, once the model answers, finds its source gone and
    writes nothing.

    The first version held the source from before the read, so the erasure
    waited for the model call; that held the person's erasure behind a call
    of seconds or minutes, and behind a knowledge-graph extraction in flight
    it did not return until the extraction did (independent verification of
    6e7f9c0e)."""
    org, user, src, m = await _source()
    llm = _SlowLLM()

    async def generate() -> uuid.UUID:
        async with tenant_session(str(org), str(user)) as s:
            res = await decomp.distill_note(s, org_id=org, actor_id=user, note_id=src, llm=llm)
        return res.distilled_note_id

    gen = asyncio.create_task(generate())
    await llm.reading.wait()
    async with _person(org, user) as s:
        await asyncio.wait_for(
            note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src), timeout=20
        )
    llm.answer.set()
    with pytest.raises(NotFoundError):
        await asyncio.wait_for(gen, timeout=30)
    assert _where(owner, m) == []


async def test_an_erasure_waits_for_a_generation_that_holds_its_sources(
    owner: sa.Engine,
) -> None:
    """A distillation that has held its source and written, and has not
    committed yet, when the erasure starts: the erasure waits for the commit,
    then finds the distillation and erases it."""
    org, user, src, m = await _source()
    written = asyncio.Event()
    commit = asyncio.Event()

    async def generate() -> uuid.UUID:
        async with tenant_session(str(org), str(user)) as s:
            res = await decomp.distill_note(
                s, org_id=org, actor_id=user, note_id=src, distilled_text=f"atom of {m}"
            )
            written.set()
            await commit.wait()
        return res.distilled_note_id

    async def erase() -> note_erasure.NoteErasure:
        async with _person(org, user) as s:
            return await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)

    gen = asyncio.create_task(generate())
    await written.wait()
    era = asyncio.create_task(erase())
    await asyncio.sleep(1.0)
    assert not era.done(), "the erasure did not wait for the generation"
    commit.set()
    atom = await gen
    erased = await asyncio.wait_for(era, timeout=30)
    assert atom in erased.derived_note_ids
    assert _where(owner, m) == []


async def test_a_generation_waiting_on_an_erasure_writes_nothing() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", "the source's words")).id
    erased = asyncio.Event()
    commit = asyncio.Event()

    async def erase() -> None:
        async with _person(org, user) as s:
            await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
            erased.set()
            await commit.wait()

    async def generate() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await decomp.distill_note(
                s, org_id=org, actor_id=user, note_id=src, distilled_text="the atom"
            )

    era = asyncio.create_task(erase())
    await erased.wait()
    gen = asyncio.create_task(generate())
    await asyncio.sleep(1.0)
    commit.set()
    await era
    with pytest.raises((NotFoundError, DomainError)):
        await asyncio.wait_for(gen, timeout=30)
    async with tenant_session(str(org), str(user)) as s:
        assert await s.scalar(select(func.count()).select_from(Note)) == 0


async def test_work_queued_for_an_erased_note_recreates_nothing(owner: sa.Engine) -> None:
    """What may still run after the erasure: a distillation asked for the
    erased note, the indexer's resync of one of its parts, the classifier's
    pending job. None of them brings anything back."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", f"body {m}")
        part_ids = list(
            (await s.execute(select(NotePart.id).where(NotePart.note_id == src.id))).scalars()
        )
        src_id = src.id
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(NotFoundError):
            await decomp.distill_note(
                s, org_id=org, actor_id=user, note_id=src_id, distilled_text=f"atom {m}"
            )
    async with tenant_session(str(org), str(user)) as s:
        from mycelium_core.services import garden_classify, note_search

        for pid in part_ids:
            note_search.mark_note_part_dirty(s, pid)
        await garden_classify.process_classification_jobs(s, org_id=org)
    assert _where(owner, m) == []


async def test_every_reference_to_a_note_is_classified(owner: sa.Engine) -> None:
    """Every foreign key into ``notes`` and ``note_part`` is declared in
    ``note_erasure.REFERENCES_TO_A_NOTE`` with what the erasure does about
    it, and the declared action is the catalogue's: missing, stale and
    duplicated entries all fail."""
    declared = [(t, c) for t, c, _ in note_erasure.REFERENCES_TO_A_NOTE]
    assert len(declared) == len(set(declared)), "a reference is declared twice"
    expected_action = {
        note_erasure.Reach.CASCADE: "c",
        note_erasure.Reach.DERIVATION: "c",
        note_erasure.Reach.ERASED: "n",
        note_erasure.Reach.REFERENCE: "n",
    }
    with owner.connect() as c:
        rows = c.execute(
            text(
                "SELECT c.conrelid::regclass::text, a.attname, c.confdeltype"
                " FROM pg_constraint c"
                " JOIN pg_attribute a ON a.attrelid = c.conrelid AND a.attnum = ANY(c.conkey)"
                " WHERE c.contype = 'f'"
                " AND c.confrelid IN ('notes'::regclass, 'note_part'::regclass)"
                " AND cardinality(c.conkey) = 1"
            )
        ).all()
    catalogue = {(t, col): action for t, col, action in rows}
    assert set(catalogue) == set(declared)
    for table, column, reach in note_erasure.REFERENCES_TO_A_NOTE:
        assert catalogue[(table, column)] == expected_action[reach], (table, column)


#: The ``uuid`` columns with no foreign key that can hold the id of a note or
#: of a part. The erasure empties or deletes those of ``_CLEARED``; the others
#: name what happened, or a decision, with none of the note's words.
_CLEARED = (
    "agent_runs.artifact_note_id",
    "classification_jobs.node_id",
    "entity_revision.entity_id",
    "method_release_files.note_id",
    "precomputed_suggestions.node_id",
    "task_handoffs.artifact_note_id",
    "webhook_deliveries.entity_id",
)
_NAMES_ONLY = (
    "activity_log.entity_id",
    "activity_log_erasure_pending.entity_id",
    "body_reference.target_id",
    "capability_tokens.resource_id",
    "classification_feedback.node_id",
    "delegated_decision.result_id",
    "delegated_decision.target_id",
    "event_outbox.node_id",
    "generation_source.moved_part_id",
    "generation_source.part_id",
    "memory_exposure.source_id",
    "note_part.merged_from_note_id",
    "note_part_trash.merged_from_note_id",
    "search_clicks.hit_id",
)
#: Columns that never name a note: people, credentials, tags, other tables.
_OF_SOMETHING_ELSE = (
    "activity_log.actor_id",
    "activity_log.actor_subject_id",
    "activity_log.worker_id",
    "agent_machines.token_id",
    "agent_sessions.opened_by_token_id",
    "agent_workers.opened_by_token_id",
    "body_reference.chosen_by",
    "capability_tokens.worker_id",
    "credit_ledger.created_by",
    "decision_requests.created_by_subject",
    "dispatch_requests.decided_by",
    "email_account_default_tags.org_id",
    "entity_revision.actor_id",
    "entity_revision.actor_subject_id",
    "entity_revision.worker_id",
    "event_outbox.actor_id",
    "invoice_counters.issuer_profile_id",
    "invoices.client_tag_id",
    "link_proposal.decided_by",
    "link_proposal_exposure.shown_to",
    "link_rejection.rejected_by",
    "memory_blob_revision.worker_id",
    "memory_blobs.cluster_id",
    "memory_blobs.id",
    "memory_blobs.project_id",
    "memory_blobs.text_worker_id",
    "memory_exposure.call_id",
    "method_releases.project_id",
    "note_part_trash.trashed_by",
    "oauth_authorization_requests.ingest_connector_id",
    "payment_customer_links.client_tag_id",
    "project_profile.workflow_id",
    "refresh_tokens.family_id",
    "revoked_tokens.revoked_by",
    "revoked_tokens.subject_id",
    "task_leases.holder_token_id",
    "tasks.external_subscription_id",
    "usage_record.created_by",
    "work_handoff_bases.note_revision_id",
)


async def test_every_reference_with_no_foreign_key_is_declared_once(owner: sa.Engine) -> None:
    """A ``uuid`` with no foreign key is the reference the catalogue cannot
    classify, so a new one fails here until somebody says whether it can name
    a note, and has ``gdpr_erase_note`` deal with it if it can."""
    declared = [*_CLEARED, *_NAMES_ONLY, *_OF_SOMETHING_ELSE]
    assert len(declared) == len(set(declared)), "a column is declared twice"
    with owner.connect() as c:
        live = set(
            c.execute(
                text(
                    "SELECT cl.relname || '.' || a.attname FROM pg_class cl"
                    " JOIN pg_attribute a ON a.attrelid = cl.oid AND a.attnum > 0"
                    " WHERE cl.relnamespace = 'public'::regnamespace"
                    " AND cl.relkind IN ('r', 'p') AND NOT cl.relispartition"
                    " AND a.atttypid = 'uuid'::regtype"
                    " AND NOT EXISTS (SELECT 1 FROM pg_constraint k WHERE k.conrelid = cl.oid"
                    "   AND (k.contype = 'f' AND a.attnum = ANY(k.conkey)"
                    "     OR k.contype = 'p' AND k.conkey = ARRAY[a.attnum]))"
                )
            ).scalars()
        )
    assert live == set(declared)


async def test_an_erasure_from_another_project_s_request_reaches_the_blobs(
    owner: sa.Engine,
) -> None:
    """A request scoped to one project erases a note of another: the note's
    blobs carry the note's project, which the request's perimeter hides."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        projects = []
        for label in ("here", "there"):
            client = await taxonomy.create_client(
                s,
                org_id=org,
                actor_id=user,
                name=f"client-{label}-{uuid.uuid4().hex[:6]}",
                profile=ClientInput(legal_name=f"{label} SRL"),
            )
            projects.append(
                await taxonomy.create_project(
                    s,
                    org_id=org,
                    actor_id=user,
                    name=f"{label}-{uuid.uuid4().hex[:6]}",
                    client_tag_id=client.id,
                )
            )
        here, there = projects
        src = await nt.create_note(
            s,
            org_id=org,
            actor_id=user,
            kind=NoteKind.text,
            title="t",
            text=f"body {m}",
            project_id=there.id,
        )
        src_id = src.id
    assert "memory_blobs.text" in _where(owner, m)
    async with _person(org, user, str(here.id)) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
    assert _where(owner, m) == []


async def test_the_timer_spares_the_source_of_a_derivation() -> None:
    """ADR-0041 spares the source of a distillation from the retention timer.
    The lineage link is a person's to remove; the recorded derivation still
    spares the source."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", "body to distil")
        res = await decomp.distill_note(
            s, org_id=org, actor_id=user, note_id=src.id, distilled_text="atom"
        )
        # What ``note_links.unlink_notes`` does, which refuses a pending child.
        await s.execute(
            text("DELETE FROM note_note_link WHERE child_note_id = :c"),
            {"c": str(res.distilled_note_id)},
        )
        await nt.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=src.id, expected_version=src.version
        )
        await s.execute(
            text("UPDATE notes SET deleted_at = now() - interval '400 days' WHERE id = :i"),
            {"i": str(src.id)},
        )
        await revs.hard_delete_soft_deleted(s, after_days=90)
        assert (await s.execute(select(Note.id).where(Note.id == src.id))).first() is not None


@pytest.mark.parametrize(
    ("kind", "subject"),
    [("mcp_token", str(uuid.uuid4())), ("human_telegram", None), ("human_direct", None)],
    ids=["agent", "mediated", "server"],
)
async def test_only_a_person_erases(kind: str, subject: str | None) -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, "s", "the person's words")).id
    async with tenant_session(
        str(org),
        str(user),
        actor_kind=kind,  # type: ignore[arg-type]
        actor_subject_id=subject,
    ) as s:
        with pytest.raises(ForbiddenError) as refused:
            await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    assert refused.value.code is MessageCode.AGENT_PERSON_ONLY
    async with tenant_session(str(org), str(user)) as s:
        await nt.get_note(s, org_id=org, note_id=src)


async def test_the_log_keeps_no_words_of_an_erased_note(owner: sa.Engine) -> None:
    """The activity log is append-only, and a part's edit logged the text it
    wrote until this revision. The erasure replaces the ``diff`` of the rows about what it erased
    with a marker, and nothing else: the other columns, the other rows and
    the erasure's own row (which holds ids) are as they were."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = await _note(s, org, user, "s", "first words")
        other = await _note(s, org, user, "o", "other words")
        parts: list[uuid.UUID] = []
        for note in (src, other):
            part = (
                await s.execute(select(NotePart).where(NotePart.note_id == note.id))
            ).scalar_one()
            await parts_svc.update_part(
                s,
                org_id=org,
                actor_id=user,
                part_id=part.id,
                expected_version=part.version,
                body=f"edited {m}",
            )
            parts.append(part.id)
        src_id, other_id = src.id, other.id
    # An edit logs which fields it changed, not their words. A row written
    # before that held the body, under the part's id and nothing naming the
    # note: planted as it was written, for both notes.
    assert "activity_log.diff" not in _where(owner, m)
    with owner.begin() as c:
        for part_id in parts:
            c.execute(
                text(
                    "INSERT INTO activity_log (org_id, actor_id, entity, entity_id, action, diff)"
                    " VALUES (:o, :u, 'note_part', :p, 'update', CAST(:d AS jsonb))"
                ),
                {"o": org, "u": user, "p": part_id, "d": json.dumps({"body": f"edited {m}"})},
            )
    with owner.connect() as c:
        before = {
            r[0]: r
            for r in c.execute(text("SELECT * FROM activity_log WHERE org_id = :o"), {"o": org})
        }
    async with _person(org, user) as s:
        erased = await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src_id)
    assert erased.activity_rows_redacted >= 1
    with owner.connect() as c:
        after = {
            r[0]: r
            for r in c.execute(text("SELECT * FROM activity_log WHERE org_id = :o"), {"o": org})
        }
        cols = list(c.execute(text("SELECT * FROM activity_log LIMIT 0")).keys())
    diff = cols.index("diff")
    changed = [i for i in before if before[i] != after[i]]
    assert changed
    for i in changed:
        assert after[i][diff] == {"redacted": "gdpr_erase"}
        assert [v for k, v in enumerate(after[i]) if k != diff] == [
            v for k, v in enumerate(before[i]) if k != diff
        ]
    # The erased note's row lost its words; the other note's kept them.
    with owner.connect() as c:
        holding = c.execute(
            text("SELECT count(*) FROM activity_log WHERE org_id = :o AND diff::text LIKE :m"),
            {"o": org, "m": f"%{m}%"},
        ).scalar_one()
    assert holding == 1
    async with tenant_session(str(org), str(user)) as s:
        assert m in await nt.get_body(s, note_id=other_id)
    erasure_rows = [r for r in after.values() if r[cols.index("action")] == "gdpr_erase"]
    assert len(erasure_rows) == 1 and erasure_rows[0][diff]["notes"] == [str(src_id)]


@pytest.mark.parametrize(
    "sql",
    [
        'UPDATE activity_log SET diff = \'{"redacted": "gdpr_erase"}\'::jsonb WHERE org_id = :o',
        "DELETE FROM activity_log WHERE org_id = :o",
    ],
    ids=["update", "delete"],
)
async def test_the_application_cannot_rewrite_the_log(sql: str) -> None:
    org, user = await _org()
    with pytest.raises(DBAPIError) as e:
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text("SELECT set_config('app.activity_log_redact', 'on', true)"))
            await s.execute(text(sql), {"o": str(org)})
    assert "permission denied" in str(e.value)


async def test_the_redaction_takes_only_an_erasure_that_happened() -> None:
    """The function reads its ids from an erasure row of the caller's
    workspace and refuses one that names a note still there: a row the
    application wrote itself does not open the log."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        live = (await _note(s, org, user, "s", "still here")).id
    with pytest.raises(DBAPIError) as e:
        async with _person(org, user) as s:
            from mycelium_core.services import audit

            row = await audit.log(
                s,
                org_id=org,
                actor_id=user,
                entity="note",
                entity_id=live,
                action="gdpr_erase",
                diff={"notes": [str(live)], "parts": []},
            )
            await s.execute(text("SELECT activity_log_redact_erasure(:r)"), {"r": row})
    assert "still exists" in str(e.value)
    # Nor does an erasure of another workspace, or one that never happened.
    org_b, user_b = await _org()
    async with tenant_session(str(org_b), str(user_b)) as s:
        theirs = (await _note(s, org_b, user_b, "b", "their words")).id
    async with _person(org_b, user_b) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org_b, actor_id=user_b, note_id=theirs)
        their_row = await s.scalar(
            text("SELECT id FROM activity_log WHERE action = 'gdpr_erase' AND entity_id = :n"),
            {"n": theirs},
        )
    for row_id in (their_row, uuid.uuid4()):
        with pytest.raises(DBAPIError) as e:
            async with _person(org, user) as s:
                await s.execute(text("SELECT activity_log_redact_erasure(:r)"), {"r": row_id})
        assert "no erasure" in str(e.value)


async def test_the_log_s_owner_changes_only_the_diff_and_only_to_the_marker(
    owner: sa.Engine,
) -> None:
    """The trigger lets the redaction's UPDATE through and nothing else, even
    for the owner with the setting on."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        await _note(s, org, user, "s", "words")
    with owner.connect() as c:
        row = c.execute(
            text("SELECT id FROM activity_log WHERE org_id = :o LIMIT 1"), {"o": org}
        ).first()
    assert row is not None
    for sql in (
        "UPDATE activity_log SET diff = '{\"x\": 1}'::jsonb WHERE id = :i",
        'UPDATE activity_log SET diff = \'{"redacted": "gdpr_erase"}\'::jsonb,'
        " action = 'other' WHERE id = :i",
    ):
        with pytest.raises(sa.exc.DBAPIError) as e, owner.begin() as c:
            c.execute(text("SELECT set_config('app.activity_log_redact', 'on', true)"))
            c.execute(text(sql), {"i": row[0]})
        assert "append-only" in str(e.value)


async def test_a_proposal_removed_before_the_erasure_leaves_no_title_behind(
    owner: sa.Engine,
) -> None:
    """A declined proposal removed for good takes its derivation with it, so
    a later erasure of its source cannot find the log row of the removal.
    That row therefore holds no title: the title was written from the
    source."""
    org, user = await _org()
    m = _marker()
    async with tenant_session(str(org), str(user)) as s:
        src = (await _note(s, org, user, f"Source {m}", "words")).id
        res = await decomp.distill_note(
            s, org_id=org, actor_id=user, note_id=src, distilled_text="an atom"
        )
        declined = await review.decline_node(
            s, org_id=org, actor_id=user, note_id=res.distilled_note_id
        )
        await review.remove_declined(
            s,
            org_id=org,
            actor_id=user,
            note_id=res.distilled_note_id,
            expected_version=declined.version,
        )
    async with _person(org, user) as s:
        await note_erasure.gdpr_erase_note(s, org_id=org, actor_id=user, note_id=src)
    assert _where(owner, m) == []


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


@pytest.mark.usefixtures("own_migrated_database")
async def test_the_upgrade_records_what_it_can_and_declares_what_it_cannot(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A generated note whose ``hypha_of`` source still exists gets its
    derivation row; one whose source is gone is counted, and named by
    workspace, in the upgrade's log as a warning: no row can say what it was
    written from."""
    org, user = await _org()
    async with tenant_session(str(org), str(user)) as s:
        src, child, orphan = [
            (await _note(s, org, user, t, "words")).id for t in ("src", "child", "orphan")
        ]
    lines: list[logging.LogRecord] = []

    class _Keep(logging.Handler):
        def emit(self, record: logging.LogRecord) -> None:
            lines.append(record)

    log = logging.getLogger("alembic.runtime.migration")
    handler = _Keep(level=logging.INFO)
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0121")
        with engine.begin() as c:
            c.execute(
                text("UPDATE notes SET origin_model_id = 'm' WHERE id IN (:c, :o)"),
                {"c": child, "o": orphan},
            )
            c.execute(
                text(
                    "INSERT INTO note_note_link (org_id, parent_note_id, child_note_id, kind)"
                    " VALUES (:g, :p, :c, 'hypha_of')"
                ),
                {"g": org, "p": src, "c": child},
            )
        # env.py's fileConfig empties the handlers of every alembic logger,
        # this one included; the upgrade keeps the one attached here.
        monkeypatch.setattr(logging.config, "fileConfig", lambda *a, **k: None)
        monkeypatch.setattr(log, "level", logging.INFO)
        log.addHandler(handler)
        await asyncio.to_thread(_alembic, "upgrade", "head")
        with engine.connect() as c:
            rows = c.execute(
                text("SELECT source_note_id, derived_note_id FROM note_derivation")
            ).all()
    finally:
        log.removeHandler(handler)
        engine.dispose()
    assert rows == [(src, child)]
    warned = [r.getMessage() for r in lines if r.levelno == logging.WARNING]
    assert any(m.startswith("0122: 1 generated note(s) record no source") for m in warned)
    assert f"0122: workspace {org}: 1 generated note(s) with no recorded source" in warned
