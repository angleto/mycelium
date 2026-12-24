"""The order the tags of a note and of a memory come back in, on every read.

A task's tags have had one since ``test_task_tag_chip_order``; a note's, a
memory's and those of the revision snapshots were left to the plan, so two
reads of one unchanged note could answer the same tags in two orders. Found on
929f7f1b by the whole suite, where ``test_read_budget_inventory`` saw the two
readings of ``get_note`` differ; run alone that test passes, because the plan
is the same twice.

Here the tags are attached in the reverse of the order expected, so the order
of insertion cannot pass for the contract. A memory takes its task's tags from
a set, so without the ORDER BY its part of this test passes one time in 24.
Observed failing without the ORDER BY on each of the four reads.
"""

from __future__ import annotations

import uuid

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.note import NoteKind
from mycelium_core.models.tag import TagKind
from mycelium_core.services import entity_revisions, memory, taxonomy
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.taxonomy import ClientInput

EXPECTED = [("project", "Acme-proj"), ("client", "Acme"), ("generic", "alfa"), ("generic", "zeta")]


async def test_every_read_of_tags_answers_them_in_one_order() -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="NOTE-TAGS",
        )
    org, user = r.org_id, r.user_id
    async with tenant_session(str(org), str(user)) as s:
        client = await taxonomy.create_client(
            s,
            org_id=org,
            actor_id=user,
            name="Acme",
            profile=ClientInput(legal_name="Acme SRL"),
        )
        project = await taxonomy.create_project(
            s, org_id=org, actor_id=user, name="Acme-proj", client_tag_id=client.id
        )
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, text="b"
        )
        task = await tasks_svc.create_task(s, org_id=org, actor_id=user, title="t")
        ids = [
            (
                await taxonomy.create_tag(
                    s, org_id=org, actor_id=user, kind=TagKind.generic, name=name
                )
            ).id
            for name in ("zeta", "alfa")
        ]
        for tag_id in (*ids, project.id):
            await notes_svc.attach_tag(s, org_id=org, actor_id=user, note_id=note.id, tag_id=tag_id)
            await tasks_svc.attach_tag(s, org_id=org, actor_id=user, task_id=task.id, tag_id=tag_id)
        blob = await memory.write_blob(
            s,
            org_id=org,
            actor_id=user,
            project_id=project.id,
            text_body="b",
            operation_id=f"tag-order:{uuid.uuid4()}",
            sources=[("task", str(task.id))],
        )
        note_id, task_id, blob_id = note.id, task.id, blob.id

    async with tenant_session(str(org), str(user)) as s:
        read = (await notes_svc.tags_by_note(s, note_ids=[note_id]))[note_id]
        of_blob = (await memory.tags_by_blob(s, blob_ids=[blob_id]))[blob_id]
        of_note = await entity_revisions._tags_for_note(s, note_id=note_id)
        of_task = await entity_revisions._tags_for_task(s, task_id=task_id)

    assert {
        "read": [(t.kind.value, t.name) for t in read],
        "memory": [(t.kind.value, t.name) for t in of_blob],
        "note revision": [(t["kind"], t["name"]) for t in of_note],
        "task revision": [(t["kind"], t["name"]) for t in of_task],
    } == dict.fromkeys(("read", "memory", "note revision", "task revision"), EXPECTED)
