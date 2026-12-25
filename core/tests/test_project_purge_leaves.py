"""What a project or a client deleted for good leaves behind (task 6d20f922).

A marker is written everywhere a task and a note put their words, the project
is purged, and every column of the database is read for the marker: what the
purge leaves is found, not listed by hand. On the code before the fix the
same scan found, after the purge, the task's title and description in
``memory_blobs`` (returned by a search), the memories that cite only the task
or the note, the titles in ``webhook_deliveries``, the classifier's cache in
``precomputed_suggestions``, the facts of the note, and the activity log.

Seen failing on that code: every test here but the one of the sweep, which
makes its own orphans. That one was seen failing with the sweep taking a
memory for an index blob, and with it taking the blob of a task that exists.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Iterator
from dataclasses import dataclass
from decimal import Decimal
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from test_note_erasure_derivatives import _where  # type: ignore[import-not-found]

from mycelium_core import sweep_orphan_blobs
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.note import NoteKind
from mycelium_core.models.notification import NotificationChannelKind
from mycelium_core.services import (
    annotations,
    attachments,
    billing,
    contracts,
    dependencies,
    entity_revisions,
    kg,
    memory,
    note_parts,
    notes,
    notifications,
    task_checklist,
    task_search,
    tasks,
    taxonomy,
    trash,
    webhooks,
)
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import ClientInput

#: What a purge leaves of a task: the log of who did what, which quotes the
#: values an update wrote.
LEFT_OF_A_TASK = {"activity_log.diff"}
#: And of a note: the entities of the facts extracted from it, whose foreign
#: key forgets the note and keeps the fact.
LEFT_OF_A_NOTE = {"kg_entity.name", "kg_entity.normalized_name"}


@pytest.fixture(autouse=True)
def _providers(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    monkeypatch.setattr(get_settings(), "webhooks_enabled", True)
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@dataclass(frozen=True)
class Seeded:
    org: uuid.UUID
    user: uuid.UUID
    client: uuid.UUID
    project: uuid.UUID
    other_project: uuid.UUID
    task: uuid.UUID
    note: uuid.UUID
    # In every place a word of the task, and of the note, is written.
    of_task: str
    of_note: str
    # In the task of the other project, and in a memory with two sources.
    stays: str


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="W"
        )
    async with tenant_session(str(r.org_id), str(r.user_id)) as s:
        await billing.grant_credits(s, org_id=r.org_id, actor_id=r.user_id, amount=Decimal(1000))
        await billing.upsert_rate_card(
            s,
            org_id=r.org_id,
            actor_id=r.user_id,
            model_id=FakeEmbedder.model_id,
            provider="local",
            values={"credits_per_input": Decimal("0.001"), "credits_per_output": Decimal(0)},
        )
    return r.org_id, r.user_id


async def _suggest(s: Any, org: uuid.UUID, kind: str, node: uuid.UUID, words: str) -> None:
    """What the classifier caches about a node, and a job still to run on it."""
    await s.execute(
        text(
            "INSERT INTO precomputed_suggestions (id, org_id, node_kind, node_id,"
            " suggestion_type, suggestion_value, confidence, rationale, computed_at)"
            " VALUES (gen_random_uuid(), :o, :k, :n, 'tag', '{}', 0.5, :r, now())"
        ),
        {"o": str(org), "k": kind, "n": str(node), "r": f"because of {words}"},
    )
    await s.execute(
        text(
            "INSERT INTO classification_jobs (id, org_id, node_kind, node_id, status,"
            " created_at) VALUES (gen_random_uuid(), :o, :k, :n, 'pending', now())"
        ),
        {"o": str(org), "k": kind, "n": str(node)},
    )


async def _remember(s: Any, a: dict[str, Any], words: str, *sources: tuple[str, str]) -> None:
    await memory.write_blob(
        s,
        **a,
        project_id=None,
        text_body=f"a lesson from {words}",
        operation_id=str(uuid.uuid4()),
        namespace="agent",
        sources=sources,
        origin_model_id="a-model",
    )


async def _seed() -> Seeded:
    """A project whose task and note have a word in every place they can."""
    org, user = await _workspace()
    t, n, k = (f"zq{c}{uuid.uuid4().hex[:10]}" for c in "tnk")
    a: dict[str, Any] = {"org_id": org, "actor_id": user}
    async with tenant_session(str(org), str(user)) as s:
        await webhooks.create_endpoint(
            s,
            **a,
            issuer_profile_id=None,
            scope=webhooks.SCOPE_WORKSPACE,
            name="automation",
            url="https://1.1.1.1/hook",
            event_types=None,
            project_tag_ids=None,
        )
        client = await taxonomy.create_client(
            s, **a, name="Client", profile=ClientInput(legal_name="Client SRL")
        )
        project = await taxonomy.create_project(s, **a, name="Goes", client_tag_id=client.id)
        other = await taxonomy.create_project(s, **a, name="Stays")

        task = await tasks.create_task(
            s, **a, title=f"diagnosi {t}", description=f"descrizione {t}", tag_ids=[project.id]
        )
        on_task: dict[str, Any] = {"doc_kind": "task_description", "doc_id": task.id}
        await tasks.update_task(
            s,
            **a,
            task_id=task.id,
            expected_version=task.version,
            values={"title": f"diagnosi nuova {t}"},
        )
        comment = await annotations.create_comment(s, **a, **on_task, body=f"commento {t}")
        await annotations.create_comment(
            s, **a, **on_task, body=f"risposta {t}", parent_id=comment.id
        )
        await task_checklist.add_item(s, **a, task_id=task.id, text=f"voce {t}", body=f"corpo {t}")
        await contracts.revise(
            s,
            **a,
            task_id=task.id,
            contract=contracts.ContractIn.model_validate(
                {
                    "assertions": [{"number": 1, "kind": "judgment", "statement": f"vale {t}"}],
                    "sections": {"goal": f"scopo {t}"},
                }
            ),
            reason=f"perché {t}",
        )
        await notifications.enqueue(
            s,
            **a,
            user_id=user,
            channel=NotificationChannelKind.email,
            kind="reminder",
            title=f"promemoria {t}",
            body=f"testo {t}",
            task_id=task.id,
        )
        waits = await tasks.create_task(s, **a, title=f"resta {k}", tag_ids=[other.id])
        await dependencies.add_dependency(
            s,
            **a,
            predecessor_id=task.id,
            successor_id=waits.id,
            type=DependencyType.FS,
            reason=f"aspetta {t}",
        )

        note = await notes.create_note(
            s,
            **a,
            kind=NoteKind.text,
            title=f"nota {n}",
            text=f"corpo {n}",
            project_id=project.id,
        )
        part = await note_parts.create_part(s, **a, note_id=note.id, body=f"parte {n}")
        binned = await note_parts.create_part(s, **a, note_id=note.id, body=f"cestinata {n}")
        await note_parts.trash_part(s, **a, part_id=binned.id)
        await annotations.create_comment(
            s, **a, doc_kind="note_part", doc_id=part.id, body=f"annotazione {n}"
        )
        subject = await kg.ensure_entity(s, org_id=org, name=f"Paolo {n}", entity_type="person")
        place = await kg.ensure_entity(s, org_id=org, name="Milano", entity_type="place")
        await kg.add_fact(
            s,
            org_id=org,
            subject_id=subject.id,
            predicate="lives_in",
            object_id=place.id,
            source_note_id=note.id,
        )

        for kind, node, words in (("task", task.id, t), ("note", note.id, n)):
            await attachments.add_attachment(
                s,
                **a,
                **{f"{kind}_id": node},
                filename=f"{words}.txt",
                mime_type="text/plain",
                data=words.encode(),
            )
            await _remember(s, a, words, (kind, str(node)))
            await _suggest(s, org, kind, node, words)
        await _remember(s, a, k, ("task", str(task.id)), ("manual", "a book"))
    return Seeded(org, user, client.id, project.id, other.id, task.id, note.id, t, n, k)


async def _texts_found(w: Seeded, words: str) -> list[str]:
    async with tenant_session(str(w.org), str(w.user)) as s:
        hits = await task_search.search_unified(
            s,
            org_id=w.org,
            actor_id=w.user,
            project_id=None,
            query=words,
            kinds=["task", "blob", "note"],
            tag_ids=[],
            channel_keys=[],
            limit=20,
            include_archived=True,
            include_deleted=True,
            operation_id=str(uuid.uuid4()),
        )
    return [str(h) for h in hits if words in str(h)]


async def _purge(w: Seeded, what: str, *, asked_in: uuid.UUID | None = None) -> None:
    tag = w.project if what == "project" else w.client
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text("UPDATE tags SET status = 'archived', version = version + 1 WHERE id = :i"),
            {"i": str(tag)},
        )
    purge = taxonomy.purge_project if what == "project" else taxonomy.purge_client
    perimeter = str(asked_in) if asked_in else None
    async with tenant_session(str(w.org), str(w.user), perimeter) as s:
        await purge(s, org_id=w.org, actor_id=w.user, tag_id=tag)


@pytest.mark.parametrize("what", ["project", "client"])
async def test_a_purge_leaves_no_text_of_its_tasks_and_notes(what: str, owner: sa.Engine) -> None:
    w = await _seed()
    before_task, before_note = (set(_where(owner, m)) for m in (w.of_task, w.of_note))
    # The scan sees what it is asked for, in the places the purge must empty.
    everywhere = {"memory_blobs.text", "webhook_deliveries.payload_snapshot"} | {
        "precomputed_suggestions.rationale",
        "entity_revision.snapshot",
        "comments.body",
        "attachments.data",
    }
    assert before_task >= everywhere | {
        "tasks.title",
        "notifications.body",
        "task_checklist_items.text",
        "task_contract_revisions.assertions",
        "task_dependencies.reason",
    }
    assert before_note >= everywhere | {"notes.title", "note_part.body", "note_part_trash.body"}
    assert await _texts_found(w, w.of_task) and await _texts_found(w, w.of_note)

    await _purge(w, what)

    assert await _texts_found(w, w.of_task) == [] and await _texts_found(w, w.of_note) == []
    assert set(_where(owner, w.of_task)) <= LEFT_OF_A_TASK
    assert set(_where(owner, w.of_note)) <= LEFT_OF_A_NOTE
    # What is of another project, or has another source, is as it was.
    async with tenant_session(str(w.org), str(w.user)) as s:
        texts = (await s.execute(select(MemoryBlob.text))).scalars().all()
    assert sorted(t for t in texts if t and w.stays in t) == [
        f"a lesson from {w.stays}",
        f"resta {w.stays}",
    ]


async def test_a_purge_asked_from_another_project_erases_as_much(owner: sa.Engine) -> None:
    """A request can name a project, which hides the blobs of the others from
    it: the sources went and the text stayed, with nothing left to find it."""
    w = await _seed()
    await _purge(w, "project", asked_in=w.other_project)
    assert set(_where(owner, w.of_task)) <= LEFT_OF_A_TASK
    assert set(_where(owner, w.of_note)) <= LEFT_OF_A_NOTE


@pytest.mark.parametrize("who", ["person", "timer"])
async def test_the_bin_leaves_no_title_in_what_only_names_the_row(
    who: str, owner: sa.Engine
) -> None:
    """Emptied by the person or by the timer: a webhook's delivery and the
    classifier's cache hold words and no foreign key."""
    w = await _seed()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text("UPDATE tasks SET deleted_at = now() - interval '100 days' WHERE id = :i"),
            {"i": str(w.task)},
        )
        await s.execute(
            text("UPDATE notes SET deleted_at = now() - interval '100 days' WHERE id = :i"),
            {"i": str(w.note)},
        )
    async with tenant_session(str(w.org), str(w.user)) as s:
        if who == "person":
            await trash.empty_trash(s, org_id=w.org, actor_id=w.user)
        else:
            assert await entity_revisions.hard_delete_soft_deleted(s, after_days=90) == (1, 1)
    # The timer leaves the memories that cite the row (docs/adr/0041).
    memories = {"memory_blobs.text", "memory_blobs.fts", "memory_blobs.fts_lang"}
    for words, left in ((w.of_task, LEFT_OF_A_TASK), (w.of_note, LEFT_OF_A_NOTE)):
        found = {c for c in _where(owner, words) if not c.startswith("memory_blobs_p")}
        assert found - left == (memories if who == "timer" else set())


async def _blob_texts(w: Seeded) -> set[str]:
    async with tenant_session(str(w.org), str(w.user)) as s:
        return {t for t in (await s.execute(select(MemoryBlob.text))).scalars() if t}


async def test_the_sweep_counts_first_and_deletes_only_the_orphans_when_told() -> None:
    w = await _seed()
    a: dict[str, Any] = {"org_id": w.org, "actor_id": w.user}
    async with tenant_session(str(w.org), str(w.user)) as s:
        binned = await tasks.create_task(s, **a, title="nel cestino")
    async with tenant_session(str(w.org), str(w.user)) as s:
        await tasks.soft_delete_task(
            s,
            **a,
            task_id=binned.id,
            expected_version=(await s.get_one(type(binned), binned.id)).version,
        )
        # A memory somebody wrote under the index's namespace is a memory.
        await memory.write_blob(
            s,
            **a,
            project_id=None,
            text_body="written by a person",
            operation_id=str(uuid.uuid4()),
            namespace="task",
            sources=[("task", str(w.task))],
        )
    assert await sweep_orphan_blobs.sweep_workspace(
        w.org, w.user, delete_them=True
    ) == sweep_orphan_blobs.Counts(orphans=0, memories_left=0)
    before = await _blob_texts(w)

    # What the purge used to do: the rows go, and nothing tells the index.
    # One comment's blob has lost its source too, as an erasure under another
    # project's perimeter left it.
    async with tenant_session(str(w.org), str(w.user)) as s:
        comments = select(MemoryBlob.id).where(MemoryBlob.text.like("risposta%"))
        await s.execute(sa.delete(BlobSource).where(BlobSource.blob_id.in_(comments)))
        await s.execute(text("DELETE FROM tasks WHERE id = :i"), {"i": str(w.task)})
    orphans = {t for t in before if w.of_task in t and not t.startswith("a lesson")}
    assert len(orphans) == 3, "the task and its two comments"

    counted = await sweep_orphan_blobs.sweep(delete_them=False, org_ids=[w.org])
    assert counted == sweep_orphan_blobs.Counts(orphans=3, memories_left=2)
    assert await _blob_texts(w) == before

    deleted = await sweep_orphan_blobs.sweep(delete_them=True, org_ids=[w.org])
    assert deleted == counted
    left = await _blob_texts(w)
    assert before - left == orphans
    assert "nel cestino" in left and "written by a person" in left

    again = await sweep_orphan_blobs.sweep(delete_them=True, org_ids=[w.org])
    assert again == sweep_orphan_blobs.Counts(orphans=0, memories_left=2)
    assert await _blob_texts(w) == left
