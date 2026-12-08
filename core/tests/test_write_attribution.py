"""Every write by a model names its worker (task 06283377, docs/adr/0115).

Several sessions share one credential. Before migration 0079 a revision
and an activity row carried the credential (``actor_kind`` and the token as
``actor_subject_id``) and nothing else, so two sessions editing the same
task, or writing memory, could not be told apart afterwards: the sessions
row could not say what a session touched.

Observed failing on the code before this change (integrate-2.6-b at
324e11ad, database at 0077), each test of this file run against it on
2026-12-09:

- the two-worker test: ``update_task`` refused the argument
  (``invalid_arguments``: unexpected keyword ``worker_id``), so no write
  could name a session;
- the closed-worker and other-credential tests: the same
  ``invalid_arguments`` where ``worker.not_found`` is expected;
- the no-worker test: the write passed, answering the task, where it is
  now refused with ``task.write.needs_worker``;
- the raw-UPDATE test: the database refused nothing (``DID NOT RAISE``);
- the forged-insert test: ``activity_log`` had no ``worker_id`` column
  (``UndefinedColumnError``);
- ``tenant_session`` took no ``worker_id`` (``TypeError``).

The person and the setting-off tests pass on both, and are there so the
refusal cannot widen: they are the boundary, not the defect.
"""

from __future__ import annotations

import datetime as dt
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text
from tests_helpers import as_agent

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.attribution import WrittenKind, writes_by_workers
from mycelium_core.services.auth import signup
from mycelium_mcp.gateway import execute_tool


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


@pytest.fixture
def _lease_rule() -> Iterator[None]:
    """The setting under test, restored whatever the test does to it."""
    settings = get_settings()
    before = settings.task_lease_required_for_agents
    try:
        yield
    finally:
        settings.task_lease_required_for_agents = before


class _Ws:
    def __init__(self, org: uuid.UUID, user: uuid.UUID) -> None:
        self.org = org
        self.user = user


async def _workspace() -> _Ws:
    async with admin_session() as s:
        a = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ATTRIB",
        )
    return _Ws(a.org_id, a.user_id)


async def _token(ws: _Ws, name: str = "agent") -> tuple[str, uuid.UUID]:
    async with tenant_session(str(ws.org), str(ws.user)) as s:
        m = await at_svc.mint(s, org_id=ws.org, actor_id=ws.user, name=name)
    return m.raw, m.token.id


async def _worker(ws: _Ws, token_id: uuid.UUID, label: str) -> uuid.UUID:
    async with tenant_session(
        str(ws.org), str(ws.user), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        return (await workers_svc.open_worker(s, org_id=ws.org, actor_id=ws.user, label=label)).id


async def _task(ws: _Ws) -> uuid.UUID:
    async with tenant_session(str(ws.org), str(ws.user), actor_kind="human_api") as s:
        t = await tasks_svc.create_task(s, org_id=ws.org, actor_id=ws.user, title="shared")
    return t.id


async def _version(ws: _Ws, task_id: uuid.UUID) -> int:
    async with tenant_session(str(ws.org), str(ws.user)) as s:
        return (await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)).version


def _ok(out: object) -> dict[str, object]:
    assert isinstance(out, dict), out
    assert "error" not in out, out
    return out


async def test_two_workers_on_one_credential_are_told_apart(_lease_rule: None) -> None:
    ws = await _workspace()
    raw, token_id = await _token(ws)
    w1 = await _worker(ws, token_id, "one")
    w2 = await _worker(ws, token_id, "two")
    task_id = await _task(ws)
    since = dt.datetime.now(dt.UTC) - dt.timedelta(seconds=1)

    async with as_agent(raw):
        _ok(
            await execute_tool(
                "update_task",
                {
                    "task_id": str(task_id),
                    "expected_version": await _version(ws, task_id),
                    "description": "by one",
                    "worker_id": str(w1),
                },
            )
        )
        _ok(
            await execute_tool(
                "update_task",
                {
                    "task_id": str(task_id),
                    "expected_version": await _version(ws, task_id),
                    "description": "by two",
                    "worker_id": str(w2),
                },
            )
        )
        _ok(
            await execute_tool(
                "add_comment", {"task_id": str(task_id), "body": "two says", "worker_id": str(w2)}
            )
        )
        for w, body in ((w1, "one remembers"), (w2, "two remembers")):
            _ok(
                await execute_tool(
                    "memory_write",
                    {
                        "text": body,
                        "operation_id": f"op-{uuid.uuid4().hex}",
                        "namespace": "agent",
                        "worker_id": str(w),
                    },
                )
            )

    async with tenant_session(str(ws.org), str(ws.user)) as s:
        revisions = (
            await s.execute(
                select(EntityRevision.worker_id, EntityRevision.snapshot).where(
                    EntityRevision.entity_kind == "task", EntityRevision.entity_id == task_id
                )
            )
        ).all()
        by_worker = {r.worker_id: r.snapshot.get("description") for r in revisions}
        assert by_worker.get(w1) == "by one"
        assert by_worker.get(w2) == "by two"

        logged = (
            await s.execute(
                select(ActivityLog.worker_id, ActivityLog.entity).where(
                    ActivityLog.org_id == ws.org, ActivityLog.worker_id.in_([w1, w2])
                )
            )
        ).all()
        entities = {(r.worker_id, r.entity) for r in logged}
        assert (w1, "task") in entities and (w2, "task") in entities
        assert (w1, "memory_blob") in entities and (w2, "memory_blob") in entities
        assert (w2, "annotation") in entities and (w1, "annotation") not in entities
        # Both share the credential: what tells them apart is the worker only.
        subjects = (
            await s.execute(
                select(ActivityLog.actor_subject_id)
                .where(ActivityLog.worker_id.in_([w1, w2]))
                .distinct()
            )
        ).scalars()
        assert set(subjects) == {token_id}

        written = await writes_by_workers(s, [w1, w2], since)
        assert {(x.worker_id, x.kind, x.entity_id) for x in written} == {
            (w1, WrittenKind.task, task_id),
            (w2, WrittenKind.task, task_id),
        }
        assert await writes_by_workers(s, [w1], dt.datetime.now(dt.UTC)) == []


async def test_a_closed_worker_is_refused(_lease_rule: None) -> None:
    ws = await _workspace()
    raw, token_id = await _token(ws)
    w = await _worker(ws, token_id, "gone")
    async with tenant_session(
        str(ws.org), str(ws.user), actor_kind="mcp_token", actor_subject_id=str(token_id)
    ) as s:
        await workers_svc.close_worker(s, org_id=ws.org, actor_id=ws.user, worker_id=w)
    task_id = await _task(ws)
    async with as_agent(raw):
        out = await execute_tool(
            "update_task",
            {
                "task_id": str(task_id),
                "expected_version": await _version(ws, task_id),
                "title": "x",
                "worker_id": str(w),
            },
        )
    assert out["error"]["code"] == MessageCode.WORKER_NOT_FOUND.value


async def test_another_credentials_worker_is_refused(_lease_rule: None) -> None:
    ws = await _workspace()
    raw_a, _ = await _token(ws, "a")
    _, token_b = await _token(ws, "b")
    w_b = await _worker(ws, token_b, "b's")
    task_id = await _task(ws)
    async with as_agent(raw_a):
        out = await execute_tool(
            "update_task",
            {
                "task_id": str(task_id),
                "expected_version": await _version(ws, task_id),
                "title": "x",
                "worker_id": str(w_b),
            },
        )
        mem = await execute_tool(
            "memory_write",
            {"text": "t", "operation_id": f"op-{uuid.uuid4().hex}", "worker_id": str(w_b)},
        )
    assert out["error"]["code"] == MessageCode.WORKER_NOT_FOUND.value
    assert mem["error"]["code"] == MessageCode.WORKER_NOT_FOUND.value
    async with tenant_session(str(ws.org), str(ws.user)) as s:
        stamped = (
            await s.execute(select(ActivityLog.id).where(ActivityLog.worker_id == w_b))
        ).first()
    assert stamped is None, "another credential's worker became the author of a write"


async def test_a_model_without_a_worker_is_refused_on_a_task(_lease_rule: None) -> None:
    ws = await _workspace()
    raw, _ = await _token(ws)
    task_id = await _task(ws)
    get_settings().task_lease_required_for_agents = True
    async with as_agent(raw):
        edit = await execute_tool(
            "update_task",
            {
                "task_id": str(task_id),
                "expected_version": await _version(ws, task_id),
                "title": "x",
            },
        )
        created = await execute_tool("create_task", {"title": "new"})
        comment = await execute_tool("add_comment", {"task_id": str(task_id), "body": "b"})
        # Not a task: memory is attributed when it names a worker, and not
        # refused when it does not.
        memory = await execute_tool(
            "memory_write", {"text": "free", "operation_id": f"op-{uuid.uuid4().hex}"}
        )
    for out in (edit, created, comment):
        assert out["error"]["code"] == MessageCode.TASK_WRITE_NEEDS_WORKER.value, out
    _ok(memory)


async def test_the_refusal_follows_the_setting(_lease_rule: None) -> None:
    ws = await _workspace()
    raw, _ = await _token(ws)
    task_id = await _task(ws)
    get_settings().task_lease_required_for_agents = False
    async with as_agent(raw):
        _ok(
            await execute_tool(
                "update_task",
                {
                    "task_id": str(task_id),
                    "expected_version": await _version(ws, task_id),
                    "title": "allowed",
                },
            )
        )


async def test_a_person_from_the_web_is_not_asked_for_a_worker(_lease_rule: None) -> None:
    ws = await _workspace()
    task_id = await _task(ws)
    get_settings().task_lease_required_for_agents = True
    async with tenant_session(str(ws.org), str(ws.user), actor_kind="human_api") as s:
        await tasks_svc.update_task(
            s,
            org_id=ws.org,
            actor_id=ws.user,
            task_id=task_id,
            expected_version=await _version(ws, task_id),
            values={"title": "mine"},
        )
        await tasks_svc.add_comment(s, org_id=ws.org, actor_id=ws.user, task_id=task_id, body="b")
    async with tenant_session(str(ws.org), str(ws.user)) as s:
        assert (await tasks_svc.get_task(s, org_id=ws.org, task_id=task_id)).title == "mine"


async def test_tenant_session_refuses_a_worker_it_cannot_validate(_lease_rule: None) -> None:
    """The service-level door every surface passes through: an unknown id."""
    ws = await _workspace()
    _, token_id = await _token(ws)
    with pytest.raises(NotFoundError) as exc:
        async with tenant_session(
            str(ws.org),
            str(ws.user),
            actor_kind="mcp_token",
            actor_subject_id=str(token_id),
            worker_id=uuid.uuid4(),
        ):
            pass
    assert exc.value.code is MessageCode.WORKER_NOT_FOUND


async def test_the_database_refuses_whatever_door_skips_the_service(_lease_rule: None) -> None:
    """The refusal is the database's: a raw UPDATE by a model with no worker
    is refused as the service write is."""
    ws = await _workspace()
    _, token_id = await _token(ws)
    task_id = await _task(ws)
    get_settings().task_lease_required_for_agents = True
    with pytest.raises(ForbiddenError) as exc:
        async with tenant_session(
            str(ws.org), str(ws.user), actor_kind="mcp_token", actor_subject_id=str(token_id)
        ) as s:
            await s.execute(text("UPDATE tasks SET title = 'raw' WHERE id = :t"), {"t": task_id})
    assert exc.value.code is MessageCode.TASK_WRITE_NEEDS_WORKER


async def test_a_value_an_insert_carries_is_not_the_worker(_lease_rule: None) -> None:
    """One path: the database overwrites a worker a write passes by hand."""
    ws = await _workspace()
    async with tenant_session(str(ws.org), str(ws.user), actor_kind="human_api") as s:
        forged = uuid.uuid4()
        await s.execute(
            text(
                "INSERT INTO activity_log (org_id, actor_id, entity, action, worker_id) "
                "VALUES (:o, :u, 'task', 'forged', :w)"
            ),
            {"o": ws.org, "u": ws.user, "w": forged},
        )
        stamped = (
            await s.execute(
                select(ActivityLog.worker_id).where(
                    ActivityLog.org_id == ws.org, ActivityLog.action == "forged"
                )
            )
        ).scalar_one()
    assert stamped is None
