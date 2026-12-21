"""The dry run of the ``@`` migration (task 17013870), against the database:
it finds the old references in every kind of body, names what each becomes,
says what happens to the anchors of the comments on a changed document, and
writes nothing."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import delete as sa_delete
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import migrate_references as mr
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.body_reference import BodyReference, BodyReferenceSource
from mycelium_core.models.entity_revision import EntityRevision, RevisionLabelAuthor
from mycelium_core.models.note import NoteKind
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.reference_migration_ledger import ReferenceMigrationLedger
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.services import annotations as an
from mycelium_core.services import notes as nt
from mycelium_core.services import task_checklist as cl
from mycelium_core.services import tasks as ts
from mycelium_core.services.auth import signup


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def test_the_dry_run_reports_every_kind_of_body_and_writes_nothing() -> None:
    async with admin_session() as s:
        w = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MIG",
        )
    org, user = w.org_id, w.user_id
    async with tenant_session(str(org), str(user)) as s:
        target = await ts.create_task(s, org_id=org, actor_id=user, title="Bersaglio")
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="Nota", text="testo"
        )
    t8, n8 = str(target.id)[:8], str(note.id)[:8]
    description = f"vedi `{t8}` e {n8}, non `deadbeef`.\n"
    async with tenant_session(str(org), str(user)) as s:
        citing = await ts.create_task(
            s, org_id=org, actor_id=user, title="Cita", description=description
        )
        await an.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            body=f"anche {t8}",
            anchor_quote=f"`{t8}`",
            anchor_prefix="vedi ",
            anchor_suffix=" e",
        )
        await an.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            body="sul resto",
            anchor_quote="non",
        )
        await cl.add_item(s, org_id=org, actor_id=user, task_id=citing.id, text=f"chiudere `{n8}`")

    async with tenant_session(str(org), str(user)) as s:
        before = (
            await s.execute(select(Task.description).where(Task.id == citing.id))
        ).scalar_one()
        rows_before = (
            await s.execute(select(func.count()).select_from(BodyReference))
        ).scalar_one()

    report = mr.Report()
    await mr.dry_run_org(org, user, report)
    report.totals = mr.totals(report)
    by = {d["source"]: d for d in report.docs}

    desc = by["task"]
    assert desc["edits"] == 2 and desc["by_syntax"] == {"chip": 1, "bare": 1}
    assert desc["samples"] == [
        {"before": description.strip(), "after": f"vedi @{t8} e @{n8}, non `deadbeef`."}
    ]
    # The comment that quotes the chip is rewritten with it; the other one is
    # not touched.
    assert desc["anchors"] == {"rewritten": 1, "untouched": 1}
    assert by["comment"]["edits"] == 1
    assert by["checklist"]["edits"] == 1
    assert report.totals["documents_with_lost"] == 0
    assert report.totals["edits"] == 4

    # Nothing was written.
    async with tenant_session(str(org), str(user)) as s:
        after = (await s.execute(select(Task.description).where(Task.id == citing.id))).scalar_one()
        rows_after = (await s.execute(select(func.count()).select_from(BodyReference))).scalar_one()
    assert after == before
    assert rows_after == rows_before


async def test_the_dry_run_transaction_refuses_a_write(monkeypatch: pytest.MonkeyPatch) -> None:
    """The guarantee is the database's, not this code's care: a write in the
    dry run's transaction fails."""
    async with admin_session() as s:
        w = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MIG",
        )

    async def write_inside(session: AsyncSession, org_id: uuid.UUID) -> AsyncIterator[mr.Doc]:
        await ts.create_task(session, org_id=org_id, actor_id=w.user_id, title="no")
        return
        yield  # an async generator, like the one it stands in for

    monkeypatch.setattr(mr, "_docs", write_inside)
    with pytest.raises(Exception, match="read-only"):
        await mr.dry_run_org(w.org_id, w.user_id, mr.Report())


# ----------------------------------------------------------- the write


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        w = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="MIG",
        )
    return w.org_id, w.user_id


async def _citing_task(org: uuid.UUID, user: uuid.UUID) -> dict[str, Any]:
    """A task citing another task and a note, with a comment anchored on the
    chip, a comment anchored elsewhere, a checklist item, a suggestion whose
    proposed text cites the task, and a note part citing the task."""
    async with tenant_session(str(org), str(user)) as s:
        target = await ts.create_task(s, org_id=org, actor_id=user, title="Bersaglio")
        note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="Nota", text="testo"
        )
    t8, n8 = str(target.id)[:8], str(note.id)[:8]
    description = f"vedi `{t8}` e {n8}, non `deadbeef`.\n"
    async with tenant_session(str(org), str(user)) as s:
        citing = await ts.create_task(
            s, org_id=org, actor_id=user, title="Cita", description=description
        )
        on_chip = await an.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            body=f"anche {t8}",
            anchor_quote=f"`{t8}`",
            anchor_prefix="vedi ",
            anchor_suffix=" e",
        )
        elsewhere = await an.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            body="sul resto",
            anchor_quote="non",
        )
        item = await cl.add_item(
            s, org_id=org, actor_id=user, task_id=citing.id, text=f"chiudere `{n8}`"
        )
        suggestion = await an.propose_suggestion(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            original_text="non",
            proposed_text=f"anche {t8}",
            rationale="cita",
        )
        part_note = await nt.create_note(
            s, org_id=org, actor_id=user, kind=NoteKind.text, title="P", text=f"cita `{t8}`\n"
        )
    return {
        "t8": t8,
        "n8": n8,
        "target": target.id,
        "note": note.id,
        "citing": citing.id,
        "on_chip": on_chip.id,
        "elsewhere": elsewhere.id,
        "item": item.id,
        "suggestion": suggestion.id,
        "part_note": part_note.id,
        "description": description,
    }


async def test_the_write_rewrites_every_body_once_as_the_platform() -> None:
    org, user = await _workspace()
    w = await _citing_task(org, user)
    t8, n8 = w["t8"], w["n8"]

    outcomes = await mr.write_org(org, user, mr.Report())
    by = {(o.source, o.id): o for o in outcomes}
    assert {o.status for o in outcomes} == {"written"}, outcomes
    assert by[("task", w["citing"])].edits == 2

    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == w["citing"]))).scalar_one()
        assert task.description == f"vedi @{t8} e @{n8}, non `deadbeef`.\n"
        on_chip = await s.get(Annotation, w["on_chip"])
        elsewhere = await s.get(Annotation, w["elsewhere"])
        suggestion = await s.get(Annotation, w["suggestion"])
        item = await s.get(TaskChecklistItem, w["item"])
        assert on_chip is not None and elsewhere is not None
        assert suggestion is not None and item is not None
        # The anchor moved with the text it quotes; the other did not move.
        assert (on_chip.anchor_quote, on_chip.anchor_prefix, on_chip.anchor_suffix) == (
            f"@{t8}",
            "vedi ",
            " e",
        )
        assert elsewhere.anchor_quote == "non"
        # The comment's own text, rewritten without the "edited" badge.
        assert on_chip.body == f"anche @{t8}" and on_chip.edited_at is None
        assert suggestion.proposed_text == f"anche @{t8}"
        assert item.text == f"chiudere @{n8}"
        part = (
            await s.execute(select(NotePart).where(NotePart.note_id == w["part_note"]))
        ).scalar_one()
        assert part.body == f"cita @{t8}\n"

        # A new version, on the platform's account, with the migration's label.
        rev = (
            await s.execute(
                select(EntityRevision)
                .where(EntityRevision.entity_id == w["citing"])
                .order_by(EntityRevision.started_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert (rev.channel, rev.actor_kind, rev.summary) == ("system", "system", mr.SUMMARY)
        assert rev.summary_author is RevisionLabelAuthor.system

        # The ledger holds what was there before.
        ledger = (
            (
                await s.execute(
                    select(ReferenceMigrationLedger).where(ReferenceMigrationLedger.org_id == org)
                )
            )
            .scalars()
            .all()
        )
        assert len(ledger) == len(outcomes)
        row = next(r for r in ledger if r.doc_id == w["citing"])
        assert row.before == w["description"] and row.after == task.description
        assert row.anchors == [
            {
                "id": str(w["on_chip"]),
                "before": {"anchor_quote": f"`{t8}`"},
                "after": {"anchor_quote": f"@{t8}"},
            }
        ]

        # The projection names what it named, now through ``@``.
        named = {
            (r.syntax, r.target_id)
            for r in (
                await s.execute(
                    select(BodyReference)
                    .join(BodyReferenceSource, BodyReferenceSource.id == BodyReference.source_id)
                    .where(
                        BodyReferenceSource.task_id == w["citing"],
                        BodyReference.status == "resolved",
                    )
                )
            ).scalars()
        }
        assert named == {("at", w["target"]), ("at", w["note"])}

    # A second run finds nothing to do.
    again = await mr.write_org(org, user, mr.Report())
    assert again == []


async def test_an_undo_restores_the_text_and_the_anchor_and_can_be_written_again() -> None:
    org, user = await _workspace()
    w = await _citing_task(org, user)
    await mr.write_org(org, user, mr.Report())

    undone = await mr.undo_doc(org, user, "task", w["citing"])
    assert undone.status == "undone", undone
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == w["citing"]))).scalar_one()
        on_chip = await s.get(Annotation, w["on_chip"])
        assert task.description == w["description"]
        assert on_chip is not None and on_chip.anchor_quote == f"`{w['t8']}`"
        rev = (
            await s.execute(
                select(EntityRevision)
                .where(EntityRevision.entity_id == w["citing"])
                .order_by(EntityRevision.started_at.desc())
                .limit(1)
            )
        ).scalar_one()
        assert rev.summary == mr.UNDO_SUMMARY
        assert rev.summary_author is RevisionLabelAuthor.system
    # Undone once; the second time there is nothing to take back.
    assert (await mr.undo_doc(org, user, "task", w["citing"])).status == "refused"
    # And the body can be rewritten again.
    redo = await mr.write_doc(org, user, "task", w["citing"])
    assert redo.status == "written"


async def test_an_undo_over_a_later_edit_is_refused() -> None:
    org, user = await _workspace()
    w = await _citing_task(org, user)
    await mr.write_org(org, user, mr.Report())
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == w["citing"]))).scalar_one()
        await ts.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task.id,
            expected_version=int(task.version),
            values={"description": task.description + "Aggiunto dopo.\n"},
        )
    out = await mr.undo_doc(org, user, "task", w["citing"])
    assert (out.status, out.reason) == ("refused", "changed since the rewrite")
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == w["citing"]))).scalar_one()
        assert task.description.endswith("Aggiunto dopo.\n")


async def test_a_rewrite_that_would_cut_an_anchor_leaves_the_body_alone() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        target = await ts.create_task(s, org_id=org, actor_id=user, title="Bersaglio")
    t8 = str(target.id)[:8]
    description = f"vedi `{t8}` qui\n"
    async with tenant_session(str(org), str(user)) as s:
        citing = await ts.create_task(
            s, org_id=org, actor_id=user, title="Cita", description=description
        )
        # The quote takes the opening backtick and half the code.
        await an.create_comment(
            s,
            org_id=org,
            actor_id=user,
            doc_kind="task_description",
            doc_id=citing.id,
            body="taglio",
            anchor_quote=f"vedi `{t8[:4]}",
        )
    out = await mr.write_doc(org, user, "task", citing.id)
    assert out.status == "refused" and "cuts the anchor" in out.reason
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == citing.id))).scalar_one()
        ledger = (
            await s.execute(
                select(func.count())
                .select_from(ReferenceMigrationLedger)
                .where(ReferenceMigrationLedger.doc_id == citing.id)
            )
        ).scalar_one()
    assert task.description == description and ledger == 0


async def test_only_the_platform_rewrites_an_annotation_without_its_author() -> None:
    org, user = await _workspace()
    w = await _citing_task(org, user)
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        ann = await s.get(Annotation, w["on_chip"])
        assert ann is not None
        with pytest.raises(ForbiddenError):
            await an.rewrite_by_system(
                s,
                org_id=org,
                actor_id=user,
                annotation_id=ann.id,
                expected_version=int(ann.version),
                values={"body": "riscritto"},
            )


async def test_a_projection_that_names_less_after_the_write_rolls_the_body_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last check before commit: the projection recomputed on the new
    text names at least what it named. Made to fail here by a projection
    that drops the rows, the body and its ledger row are rolled back."""
    org, user = await _workspace()
    w = await _citing_task(org, user)

    async def losing(session: AsyncSession, source: str, doc_id: uuid.UUID) -> None:
        src = (
            await session.execute(
                select(BodyReferenceSource.id).where(BodyReferenceSource.task_id == doc_id)
            )
        ).scalar_one()
        await session.execute(sa_delete(BodyReference).where(BodyReference.source_id == src))

    monkeypatch.setattr(mr, "_project_now", losing)
    out = await mr.write_doc(org, user, "task", w["citing"])
    assert out.status == "refused" and "projection lost" in out.reason
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == w["citing"]))).scalar_one()
        on_chip = await s.get(Annotation, w["on_chip"])
        ledger = (
            await s.execute(
                select(func.count())
                .select_from(ReferenceMigrationLedger)
                .where(ReferenceMigrationLedger.doc_id == w["citing"])
            )
        ).scalar_one()
    assert task.description == w["description"] and ledger == 0
    assert on_chip is not None and on_chip.anchor_quote == f"`{w['t8']}`"
