"""Inbound connectors (docs/adr/0086): key lifecycle and delivery semantics.

Against the real engine, because the claim on a reference is a unique index and
the key verifier is a SECURITY DEFINER function: neither exists in a double.
"""

from __future__ import annotations

import asyncio
import datetime
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager

import pytest
from sqlalchemy import delete, func, select
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core import keyed_secret
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, DomainError, NotFoundError, UnprocessableError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.ingest_connector import IngestConnector, IngestItem, IngestKind
from mycelium_core.models.ingest_connector import IngestOutcome as Out
from mycelium_core.models.note import Note
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.models.task import Task
from mycelium_core.services import ingest_connectors as svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import payment_connectors, taxonomy
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Ingest",
        )
    return r.org_id, r.user_id


async def _connector(
    org: uuid.UUID, user: uuid.UUID, *, kinds: tuple[str, ...] = ("note", "task")
) -> tuple[uuid.UUID, str]:
    async with tenant_session(str(org), str(user)) as s:
        res = await svc.create(
            s,
            org_id=org,
            actor_id=user,
            name="Plaud via Zapier",
            source="zapier",
            accepted_kinds=kinds,
        )
        return res.connector.id, res.raw


@asynccontextmanager
async def _as_connector(raw: str) -> AsyncIterator[tuple[AsyncSession, IngestConnector]]:
    """What deps.ingest_key_ctx does, without HTTP."""
    princ = await svc.authenticate(raw)
    assert princ is not None
    async with tenant_session(
        str(princ.org_id),
        str(princ.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(princ.connector_id),
    ) as s:
        yield s, await svc.load_connector(s, principal=princ)


async def _deliver(raw: str, delivery: svc.Delivery) -> svc.DeliveryResult:
    async with _as_connector(raw) as (s, connector):
        return await svc.deliver(s, connector=connector, delivery=delivery)


def _note(ref: str, text: str, title: str | None = "Recording") -> svc.Delivery:
    return svc.Delivery(kind=IngestKind.note, external_ref=ref, title=title, text=text)


# --- the key ---------------------------------------------------------------------


async def test_key_is_returned_once_and_stored_only_as_a_digest() -> None:
    org, user = await _workspace()
    cid, raw = await _connector(org, user)
    assert raw.startswith(svc.RAW_PREFIX)
    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(select(IngestConnector).where(IngestConnector.id == cid))
        ).scalar_one()
    assert raw.encode() not in row.key_hash
    assert row.key_hash == keyed_secret.digest(raw, domain=b"ingest_connector.api_key.v1:")
    princ = await svc.authenticate(raw)
    assert princ is not None
    assert (princ.connector_id, princ.org_id, princ.acting_user_id) == (cid, org, user)


async def test_unknown_revoked_and_expired_keys_are_refused_alike() -> None:
    org, user = await _workspace()
    assert await svc.authenticate(svc.RAW_PREFIX + "not-a-key") is None
    assert await svc.authenticate("mycelium_ik_wrong-family") is None

    cid, raw = await _connector(org, user)
    async with tenant_session(str(org), str(user)) as s:
        await svc.revoke(s, org_id=org, actor_id=user, connector_id=cid)
    assert await svc.authenticate(raw) is None

    cid2, raw2 = await _connector(org, user)
    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(select(IngestConnector).where(IngestConnector.id == cid2))
        ).scalar_one()
        row.expires_at = datetime.datetime.now(tz=datetime.UTC) - datetime.timedelta(seconds=1)
    assert await svc.authenticate(raw2) is None


async def test_rotation_keeps_the_old_key_for_the_grace_window_only() -> None:
    org, user = await _workspace()
    cid, old = await _connector(org, user)
    async with tenant_session(str(org), str(user)) as s:
        new = (
            await svc.rotate(s, org_id=org, actor_id=user, connector_id=cid, grace_seconds=600)
        ).raw
    old_princ = await svc.authenticate(old)
    assert old_princ is not None and old_princ.matched_previous
    assert await svc.authenticate(new) is not None

    async with tenant_session(str(org), str(user)) as s:
        hard = (
            await svc.rotate(s, org_id=org, actor_id=user, connector_id=cid, grace_seconds=0)
        ).raw
    assert await svc.authenticate(new) is None
    assert await svc.authenticate(old) is None
    assert await svc.authenticate(hard) is not None


async def test_a_pepper_rotation_does_not_lock_keys_out(monkeypatch: pytest.MonkeyPatch) -> None:
    """Keys minted under the old pepper keep working while it is the previous
    one, for ingest connectors AND payment connectors. Before the shared
    ``keyed_secret`` module, the payment-connector copy of the hash ignored
    ``issuer_key_pepper_previous``: its check failed on this test (observed on
    2.5 at 7678ad7c, ``api_key_matches`` returned False)."""
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    pc_raw = payment_connectors.generate_api_key()
    pc_hash = payment_connectors._hash_key(pc_raw)

    settings = get_settings()
    old_pepper = settings.issuer_key_pepper
    monkeypatch.setattr(settings, "issuer_key_pepper", old_pepper + "-rotated")
    monkeypatch.setattr(settings, "issuer_key_pepper_previous", old_pepper)

    princ = await svc.authenticate(raw)
    assert princ is not None and princ.matched_previous_pepper
    resolved = payment_connectors.ResolvedConnector(
        connector_id=uuid.uuid4(),
        org_id=org,
        issuer_profile_id=uuid.uuid4(),
        provider="stripe",
        enabled=True,
        signing_secret=None,
        previous_signing_secret=None,
        api_key_hash=pc_hash,
        previous_api_key_hash=None,
    )
    assert resolved.api_key_matches(pc_raw)
    assert not resolved.api_key_matches(pc_raw + "x")

    monkeypatch.setattr(settings, "issuer_key_pepper_previous", None)
    assert await svc.authenticate(raw) is None


async def test_only_the_acting_person_or_an_owner_manages_a_connector() -> None:
    org, user = await _workspace()
    cid, _ = await _connector(org, user)
    stranger_org, stranger = await _workspace()
    async with tenant_session(str(stranger_org), str(stranger)) as s:
        with pytest.raises(NotFoundError):
            await svc.rotate(s, org_id=stranger_org, actor_id=stranger, connector_id=cid)


async def test_update_refuses_a_stale_version() -> None:
    org, user = await _workspace()
    cid, _ = await _connector(org, user)
    async with tenant_session(str(org), str(user)) as s:
        row = await svc.update(
            s, org_id=org, actor_id=user, connector_id=cid, expected_version=1, name="Renamed"
        )
        assert row.version == 2
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(ConflictError):
            await svc.update(
                s, org_id=org, actor_id=user, connector_id=cid, expected_version=1, name="Lost"
            )


# --- delivery: notes -------------------------------------------------------------


async def test_the_same_reference_twice_is_one_note() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    first = await _deliver(raw, _note("rec-1", "Summary v1"))
    again = await _deliver(raw, _note("rec-1", "Summary v1"))
    assert first.outcome is Out.created
    assert again.outcome is Out.unchanged
    assert again.target_id == first.target_id
    async with tenant_session(str(org), str(user)) as s:
        n = (
            await s.execute(
                select(func.count()).select_from(IngestItem).where(IngestItem.org_id == org)
            )
        ).scalar_one()
    assert n == 1


async def test_a_changed_payload_updates_the_note() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    first = await _deliver(raw, _note("rec-1", "Summary v1"))
    second = await _deliver(raw, _note("rec-1", "Summary v2, re-summarised"))
    assert second.outcome is Out.updated
    assert second.target_id == first.target_id
    assert first.target_id is not None
    async with tenant_session(str(org), str(user)) as s:
        body = await notes_svc.get_body(s, note_id=first.target_id)
    assert "Summary v2" in body
    assert "Summary v1" not in body


async def test_a_redelivery_never_overwrites_a_persons_edit() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    first = await _deliver(raw, _note("rec-1", "Summary v1"))
    assert first.target_id is not None
    async with tenant_session(str(org), str(user)) as s:
        note = (await s.execute(select(Note).where(Note.id == first.target_id))).scalar_one()
        await notes_svc.update_note(
            s,
            org_id=org,
            actor_id=user,
            note_id=note.id,
            expected_version=int(note.version),
            text="Summary v1, with my correction",
        )
    second = await _deliver(raw, _note("rec-1", "Summary v2"))
    third = await _deliver(raw, _note("rec-1", "Summary v3"))
    assert second.outcome is Out.kept_local_edits
    assert third.outcome is Out.kept_local_edits
    async with tenant_session(str(org), str(user)) as s:
        body = await notes_svc.get_body(s, note_id=first.target_id)
    assert "with my correction" in body
    assert "Summary v2" in body and "Summary v3" in body


async def test_a_deleted_note_is_not_brought_back() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    first = await _deliver(raw, _note("rec-1", "Summary v1"))
    assert first.target_id is not None
    async with tenant_session(str(org), str(user)) as s:
        note = (await s.execute(select(Note).where(Note.id == first.target_id))).scalar_one()
        await notes_svc.soft_delete_note(
            s, org_id=org, actor_id=user, note_id=note.id, expected_version=int(note.version)
        )
    again = await _deliver(raw, _note("rec-1", "Summary v2"))
    assert again.outcome is Out.target_deleted
    assert again.target_id is None
    async with tenant_session(str(org), str(user)) as s:
        live = (
            await s.execute(select(func.count()).select_from(Note).where(Note.deleted_at.is_(None)))
        ).scalar_one()
    assert live == 0


async def test_concurrent_deliveries_of_one_reference_make_one_note() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    results = await asyncio.gather(
        *(_deliver(raw, _note("rec-race", "Same content")) for _ in range(4))
    )
    assert {r.target_id for r in results} == {results[0].target_id}
    assert sorted(r.outcome.value for r in results) == [
        "created",
        "unchanged",
        "unchanged",
        "unchanged",
    ]
    async with tenant_session(str(org), str(user)) as s:
        n = (await s.execute(select(func.count()).select_from(Note))).scalar_one()
    assert n == 1


async def test_the_connector_writes_as_its_person_under_its_own_actor_kind() -> None:
    org, user = await _workspace()
    cid, raw = await _connector(org, user)
    first = await _deliver(raw, _note("rec-1", "Summary"))
    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(
                select(ActivityLog).where(
                    ActivityLog.entity == "note",
                    ActivityLog.entity_id == first.target_id,
                    ActivityLog.action == "create",
                )
            )
        ).scalar_one()
    assert row.actor_id == user
    assert row.actor_kind == "ingest_connector"
    assert row.actor_subject_id == cid


# --- delivery: tasks and refusals ----------------------------------------------------


async def test_a_task_is_created_then_updated() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    due = datetime.date(2026, 12, 31)
    first = await _deliver(
        raw,
        svc.Delivery(
            kind=IngestKind.task,
            external_ref="ticket-7",
            title="Call the plumber",
            text="Leak in the kitchen",
            task=svc.TaskFields(due_date=due, importance=2, urgency=2),
        ),
    )
    assert first.outcome is Out.created and first.target_id is not None
    second = await _deliver(
        raw,
        svc.Delivery(
            kind=IngestKind.task,
            external_ref="ticket-7",
            title="Call the plumber today",
            text="Leak in the kitchen",
            task=svc.TaskFields(due_date=due, importance=1, urgency=1),
        ),
    )
    assert second.outcome is Out.updated
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=first.target_id)
    assert task.title == "Call the plumber today"
    assert (task.importance, task.urgency) == (1, 1)


async def test_a_task_edited_in_mycelium_is_left_alone() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    first = await _deliver(
        raw, svc.Delivery(kind=IngestKind.task, external_ref="t-1", title="A", text="x")
    )
    assert first.target_id is not None
    async with tenant_session(str(org), str(user)) as s:
        task = (await s.execute(select(Task).where(Task.id == first.target_id))).scalar_one()
        await tasks_svc.update_task(
            s,
            org_id=org,
            actor_id=user,
            task_id=task.id,
            expected_version=int(task.version),
            values={"title": "A, renamed by me"},
        )
    second = await _deliver(
        raw, svc.Delivery(kind=IngestKind.task, external_ref="t-1", title="B", text="y")
    )
    assert second.outcome is Out.kept_local_edits
    async with tenant_session(str(org), str(user)) as s:
        task = await tasks_svc.get_task(s, org_id=org, task_id=first.target_id)
    assert task.title == "A, renamed by me"


async def test_a_kind_the_connector_does_not_accept_is_refused() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user, kinds=("note",))
    with pytest.raises(UnprocessableError):
        await _deliver(
            raw, svc.Delivery(kind=IngestKind.task, external_ref="t-1", title="T", text=None)
        )


async def test_a_reference_cannot_change_kind() -> None:
    org, user = await _workspace()
    _, raw = await _connector(org, user)
    await _deliver(raw, _note("ref-1", "a note"))
    with pytest.raises(UnprocessableError):
        await _deliver(
            raw, svc.Delivery(kind=IngestKind.task, external_ref="ref-1", title="T", text=None)
        )


async def test_the_default_project_is_used_and_must_be_a_project() -> None:
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        project = await taxonomy.create_project(s, org_id=org, actor_id=user, name="Registrazioni")
        project_id = project.id
        with pytest.raises(DomainError):
            await svc.create(
                s,
                org_id=org,
                actor_id=user,
                name="x",
                source="zapier",
                default_project_tag_id=uuid.uuid4(),
            )
    async with tenant_session(str(org), str(user)) as s:
        res = await svc.create(
            s,
            org_id=org,
            actor_id=user,
            name="Plaud",
            source="zapier",
            default_project_tag_id=project_id,
        )
        raw = res.raw
    first = await _deliver(raw, _note("rec-1", "Summary"))
    assert first.project_tag_id == project_id
    assert first.target_id is not None
    async with tenant_session(str(org), str(user)) as s:
        assert await notes_svc.project_tag_for_note(s, note_id=first.target_id) == project_id


async def test_a_deleted_tag_leaves_the_connectors_lists() -> None:
    # The lists are rows with a cascading foreign key (migration 0049), so a
    # tag that stops existing cannot linger as an id nobody can resolve.
    org, user = await _workspace()
    async with tenant_session(str(org), str(user)) as s:
        inbox = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="inbox"
        )
        plaud = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name="plaud"
        )
        made = await svc.create(
            s,
            org_id=org,
            actor_id=user,
            name="Plaud",
            source="zapier",
            default_tag_ids=[plaud.id],
            unplaced_tag_ids=[inbox.id],
        )
        connector_id, inbox_id, plaud_id = made.connector.id, inbox.id, plaud.id
    async with tenant_session(str(org), str(user)) as s:
        gone = await s.execute(delete(Tag).where(Tag.id == inbox_id))
        assert gone.rowcount == 1
    async with tenant_session(str(org), str(user)) as s:
        lists = (await svc.tags_of(s, [connector_id]))[connector_id]
    assert lists == svc.ConnectorTags(default=(plaud_id,), unplaced=())
