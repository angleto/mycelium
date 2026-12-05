"""The dry run of the ``@`` migration (task 17013870), against the database:
it finds the old references in every kind of body, names what each becomes,
says what happens to the anchors of the comments on a changed document, and
writes nothing."""

from __future__ import annotations

import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import migrate_references as mr
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.body_reference import BodyReference
from mycelium_core.models.note import NoteKind
from mycelium_core.models.task import Task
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
