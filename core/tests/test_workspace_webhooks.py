"""Workspace webhooks: task and note events to an automation tool (ADR-0090).

The sender is a recording fake, as in ``test_webhooks.py``; what is under test
is what the domain writes into the outbox, when, for whom, and that nothing in
this path can fail the write that caused the event.
"""

from __future__ import annotations

import datetime
import json
import uuid

import pytest
from sqlalchemy import select, text

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError, ForbiddenError, UnprocessableError
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.note import NoteKind
from mycelium_core.models.webhook import WebhookDelivery, WebhookEndpoint
from mycelium_core.services import notes, outbound_events, tasks, taxonomy
from mycelium_core.services import webhooks as svc
from mycelium_core.services import workflow as wf
from mycelium_core.services.auth import signup


@pytest.fixture(autouse=True)
def _enable_webhooks(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(get_settings(), "webhooks_enabled", True)


async def _workspace() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s, email=f"{uuid.uuid4().hex[:10]}@example.test", password="pw-strong-123", org_name="W"
        )
    return r.org_id, r.user_id


async def _project(org: uuid.UUID, user: uuid.UUID, name: str) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        return (await taxonomy.create_project(s, org_id=org, actor_id=user, name=name)).id


async def _endpoint(
    org: uuid.UUID,
    user: uuid.UUID,
    *,
    url: str = "https://1.1.1.1/hook",
    events: list[str] | None = None,
    projects: list[uuid.UUID] | None = None,
) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        res = await svc.create_endpoint(
            s,
            org_id=org,
            actor_id=user,
            issuer_profile_id=None,
            scope=svc.SCOPE_WORKSPACE,
            name="automation",
            url=url,
            event_types=events,
            project_tag_ids=projects,
        )
        return res.endpoint.id


async def _deliveries(
    org: uuid.UUID, user: uuid.UUID, endpoint: uuid.UUID
) -> list[WebhookDelivery]:
    async with tenant_session(str(org), str(user)) as s:
        rows = (
            (
                await s.execute(
                    select(WebhookDelivery)
                    .where(WebhookDelivery.endpoint_id == endpoint)
                    .order_by(WebhookDelivery.created_at, WebhookDelivery.event_type)
                )
            )
            .scalars()
            .all()
        )
        return list(rows)


async def _task(org: uuid.UUID, user: uuid.UUID, *, project: uuid.UUID, title: str = "Call back"):
    async with tenant_session(str(org), str(user)) as s:
        return await tasks.create_task(
            s,
            org_id=org,
            actor_id=user,
            title=title,
            description="private details that must not leave",
            tag_ids=[project],
        )


async def _states(org: uuid.UUID, user: uuid.UUID) -> dict[str, uuid.UUID]:
    async with tenant_session(str(org), str(user)) as s:
        d = await wf.get_default_workflow(s, org)
        return {x.name: x.id for x in await wf.get_states(s, d.id)}


# --- configuring -------------------------------------------------------------


async def test_only_an_owner_configures_a_workspace_endpoint() -> None:
    org, owner = await _workspace()
    _, member = await _workspace()
    async with tenant_session(str(org), str(owner)) as s:
        s.add(Membership(org_id=org, user_id=member, role=Role.member))
    with pytest.raises(ForbiddenError):
        await _endpoint(org, member)


async def test_scope_events_and_projects_are_validated() -> None:
    org, owner = await _workspace()
    async with tenant_session(str(org), str(owner)) as s:
        # An invoice event on a workspace endpoint, a workspace endpoint with
        # an issuer profile, a project that is not one: all refused.
        with pytest.raises(UnprocessableError):
            await svc.create_endpoint(
                s,
                org_id=org,
                actor_id=owner,
                issuer_profile_id=None,
                scope=svc.SCOPE_WORKSPACE,
                name="x",
                url="https://1.1.1.1/a",
                event_types=["invoice.transmitted"],
            )
        with pytest.raises(UnprocessableError):
            await svc.create_endpoint(
                s,
                org_id=org,
                actor_id=owner,
                issuer_profile_id=uuid.uuid4(),
                scope=svc.SCOPE_WORKSPACE,
                name="x",
                url="https://1.1.1.1/b",
            )
        with pytest.raises(UnprocessableError):
            await svc.create_endpoint(
                s,
                org_id=org,
                actor_id=owner,
                issuer_profile_id=None,
                scope=svc.SCOPE_WORKSPACE,
                name="x",
                url="https://1.1.1.1/c",
                project_tag_ids=[uuid.uuid4()],
            )


async def test_the_same_url_twice_is_a_conflict_not_a_second_stream() -> None:
    org, owner = await _workspace()
    await _endpoint(org, owner, url="https://1.1.1.1/same")
    with pytest.raises(ConflictError):
        await _endpoint(org, owner, url="https://1.1.1.1/same")


async def test_a_url_carrying_a_key_is_never_stored_or_shown_in_clear() -> None:
    org, owner = await _workspace()
    url = "https://1.1.1.1/trigger/task_closed/with/key/SECRETKEY123"
    eid = await _endpoint(org, owner, url=url)
    async with tenant_session(str(org), str(owner)) as s:
        row = (
            await s.execute(select(WebhookEndpoint).where(WebhookEndpoint.id == eid))
        ).scalar_one()
        audit_diff = (
            await s.execute(
                text("SELECT diff::text FROM activity_log WHERE entity_id = :e"), {"e": str(eid)}
            )
        ).scalar_one()
    assert row.url is None
    assert "SECRETKEY123" not in (row.url_ciphertext or "")
    assert "SECRETKEY123" not in row.url_hint
    assert "SECRETKEY123" not in audit_diff
    assert svc.endpoint_url(row) == url


# --- what is emitted ---------------------------------------------------------


async def test_a_new_task_is_announced_with_title_and_project_and_no_description() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "Clienti")
    eid = await _endpoint(org, owner)
    task = await _task(org, owner, project=project)
    rows = await _deliveries(org, owner, eid)
    assert [r.event_type for r in rows] == ["task.created"]
    body = rows[0].payload_snapshot
    assert body["id"] == str(rows[0].id)  # = X-Webhook-Id, for receivers without headers
    assert body["workspace_id"] == str(org)
    t = body["task"]
    assert t["id"] == str(task.id) and t["title"] == "Call back"
    assert t["project"] == {"id": str(project), "name": "Clienti"}
    assert t["url"].endswith(f"/tasks/{task.id}")
    assert "private details" not in json.dumps(body)
    assert (rows[0].entity, rows[0].entity_id) == ("task", task.id)


async def test_closing_a_task_sends_state_changed_and_closed_and_a_move_sends_one() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    task = await _task(org, owner, project=project)
    states = await _states(org, owner)
    eid = await _endpoint(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        v = await tasks.set_state(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=task.version,
            state_id=states["in_progress"],
        )
        await tasks.set_state(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=v,
            state_id=states["done"],
        )
    rows = await _deliveries(org, owner, eid)
    kinds = [r.event_type for r in rows]
    assert kinds.count("task.state_changed") == 2
    assert kinds.count("task.closed") == 1
    closed = next(r for r in rows if r.event_type == "task.closed").payload_snapshot
    assert closed["task"]["state"]["terminal"] is True
    assert closed["change"]["from_state"]["id"] == str(states["in_progress"])


async def test_an_assignment_is_announced_and_clearing_one_is_not() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    task = await _task(org, owner, project=project)
    me = task.assignee_id
    assert me is not None  # a task with no assignee is the creator's
    eid = await _endpoint(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        v = await tasks.update_task(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=task.version,
            values={"assignee_id": None},
        )
        await tasks.update_task(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=v,
            values={"assignee_id": me, "title": "Renamed"},
        )
    rows = await _deliveries(org, owner, eid)
    assert [r.event_type for r in rows] == ["task.assigned"]
    body = rows[0].payload_snapshot
    assert body["task"]["assignee_id"] == str(me)
    assert body["change"] == {"previous_assignee_id": None}


async def test_a_new_note_is_announced_without_its_body() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "Registrazioni")
    eid = await _endpoint(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        note = await notes.create_note(
            s,
            org_id=org,
            actor_id=owner,
            kind=NoteKind.text,
            project_id=project,
            title="Call with Rossi",
            text="the transcript stays home",
        )
    rows = await _deliveries(org, owner, eid)
    assert [r.event_type for r in rows] == ["note.created"]
    body = rows[0].payload_snapshot
    assert body["note"]["title"] == "Call with Rossi"
    assert body["note"]["project"]["name"] == "Registrazioni"
    assert body["note"]["url"].endswith(f"/notes/{note.id}")
    assert "transcript" not in json.dumps(body)


async def test_the_next_occurrence_of_a_recurring_task_is_announced_as_created() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    states = await _states(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        task = await tasks.create_task(
            s,
            org_id=org,
            actor_id=owner,
            title="Weekly report",
            tag_ids=[project],
            due_date=datetime.date(2026, 12, 7),
            recurrence={"kind": "weekly"},
        )
    eid = await _endpoint(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        v = await tasks.set_state(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=task.version,
            state_id=states["in_progress"],
        )
        await tasks.set_state(
            s,
            org_id=org,
            actor_id=owner,
            task_id=task.id,
            expected_version=v,
            state_id=states["done"],
        )
    created = [r for r in await _deliveries(org, owner, eid) if r.event_type == "task.created"]
    assert len(created) == 1
    spawned = created[0].payload_snapshot["task"]
    assert spawned["id"] != str(task.id) and spawned["title"] == "Weekly report"
    assert spawned["project"]["id"] == str(project)


# --- who receives it ---------------------------------------------------------


async def test_a_project_filter_and_an_event_filter_narrow_what_an_endpoint_gets() -> None:
    org, owner = await _workspace()
    a = await _project(org, owner, "A")
    b = await _project(org, owner, "B")
    only_a = await _endpoint(org, owner, url="https://1.1.1.1/a", projects=[a])
    only_notes = await _endpoint(org, owner, url="https://1.1.1.1/n", events=["note.created"])
    await _task(org, owner, project=a)
    await _task(org, owner, project=b)
    got_a = await _deliveries(org, owner, only_a)
    assert len(got_a) == 1 and got_a[0].payload_snapshot["task"]["project"]["id"] == str(a)
    assert await _deliveries(org, owner, only_notes) == []


async def test_nothing_is_sent_to_a_revoked_endpoint_or_when_webhooks_are_off(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    eid = await _endpoint(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        await svc.revoke_endpoint(s, org_id=org, actor_id=owner, endpoint_id=eid)
    await _task(org, owner, project=project)
    assert await _deliveries(org, owner, eid) == []
    live = await _endpoint(org, owner, url="https://1.1.1.1/live")
    monkeypatch.setattr(get_settings(), "webhooks_enabled", False)
    await _task(org, owner, project=project)
    assert await _deliveries(org, owner, live) == []


async def test_a_fault_while_building_an_event_never_fails_the_write(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    eid = await _endpoint(org, owner)

    async def boom(*_a: object, **_k: object) -> object:
        raise RuntimeError("payload builder broke")

    monkeypatch.setattr(outbound_events, "_task_body", boom)
    task = await _task(org, owner, project=project)
    async with tenant_session(str(org), str(owner)) as s:
        assert (await tasks.get_task(s, org_id=org, task_id=task.id)).title == "Call back"
    assert await _deliveries(org, owner, eid) == []


# --- delivery ----------------------------------------------------------------


class _Recorder:
    def __init__(self) -> None:
        self.calls: list[dict[str, object]] = []

    async def send(
        self, *, url: str, headers: dict[str, str], body: bytes, timeout_s: float
    ) -> svc.SendResult:
        self.calls.append({"url": url, "headers": headers, "body": body})
        return svc.SendResult(ok=True, status_code=200)


async def test_a_workspace_event_is_delivered_signed_to_the_sealed_url() -> None:
    org, owner = await _workspace()
    project = await _project(org, owner, "P")
    url = "https://1.1.1.1/trigger/x/with/key/K"
    eid = await _endpoint(org, owner, url=url)
    await _task(org, owner, project=project)
    sender = _Recorder()
    svc.set_webhook_sender_override(lambda: sender)
    try:
        async with tenant_session(str(org), str(owner), actor_kind="system") as s:
            delivered, failed = await svc.deliver_due(s, org_id=org)
    finally:
        svc.set_webhook_sender_override(None)
    assert (delivered, failed) == (1, 0)
    call = sender.calls[0]
    assert call["url"] == url
    headers = call["headers"]
    assert isinstance(headers, dict)
    body = json.loads(call["body"])  # type: ignore[arg-type]
    assert headers["x-webhook-event"] == "task.created"
    assert headers["x-webhook-id"] == body["id"]
    rows = await _deliveries(org, owner, eid)
    assert rows[0].status == "delivered"


async def test_an_endpoint_written_before_0047_is_sealed_by_the_worker_step() -> None:
    org, owner = await _workspace()
    eid = uuid.uuid4()
    legacy = "https://1.1.1.1/legacy/with/key/OLDKEY"
    async with tenant_session(str(org), str(owner)) as s:
        # The shape 0047 leaves an existing row in: the URL in clear, digest
        # and hint filled by the migration, no ciphertext yet.
        await s.execute(
            text(
                "INSERT INTO webhook_endpoints (id, org_id, scope, name, url, url_sha256, "
                "url_hint, secret_ciphertext) VALUES (:id, :org, 'workspace', 'old', :url, "
                "'x', 'https://1.1.1.1/…', 'c')"
            ),
            {"id": str(eid), "org": str(org), "url": legacy},
        )
    async with tenant_session(str(org), str(owner), actor_kind="system") as s:
        assert await svc.seal_legacy_urls(s) == 1
        assert await svc.seal_legacy_urls(s) == 0
    async with tenant_session(str(org), str(owner)) as s:
        row = (
            await s.execute(select(WebhookEndpoint).where(WebhookEndpoint.id == eid))
        ).scalar_one()
    assert row.url is None
    assert svc.endpoint_url(row) == legacy
