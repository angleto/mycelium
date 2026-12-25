"""A move made on a stale version is told that the task changed, whoever
arrives first (task cb21b16d).

``set_state`` checked the move against the state the task is in now and
compared the version only in the write. The same request, a page opened
before somebody else's move, had two answers by who arrived first: 409 when
it read before the other's commit, 400 "not from here" when it read after, and
a race in CI failed now and then. Two more answers were possible for a model:
``task.lease.required``, because the other's move ended its hold, and
``task.check_report_invalid``, because the hold it reported a cost on was gone.

Every test here is in a fixed order. Seen on 983e654b, the base without the
fix: REST answers 400 ``task.close_evidence_invalid`` (the close repeated) and
``workflow.transition_not_allowed``, the two moves at once
``task.check_report_invalid`` (``cost_without_possession``), MCP and the CLI
``task.lease.required``. The two moves in one session passed there: that test
guards the fix, and fails when the version is compared on the instance the
session holds (``populate_existing`` taken off ``_hold_at_version``).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_transition_refusal_payload import (  # type: ignore[import-not-found]
    _closing_workflow,
    _into_verify,
)
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _cli_token,
    _owner,
    _task,
    _to,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.http import CLIError
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import ConflictError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import agent_tokens as tokens_svc
from mycelium_core.services import agent_workers as workers_svc
from mycelium_core.services import task_leases as leases_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_core.services.verifications import CheckReport, PossessionCost


async def _version(c: AsyncClient, h: dict[str, str], tid: str) -> int:
    return int((await c.get(f"/tasks/{tid}", headers=h)).json()["version"])


async def test_rest_says_the_task_changed_not_that_the_move_is_not_allowed() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        seen = await _version(c, owner, tid)
        close = {"task_id": tid, "expected_version": seen, "state_id": states["wontfix"]["id"]}
        body = {"kind": "wontfix", "closes": [close], "reason": "no"}
        assert (await c.post("/tasks/decisions/close", headers=owner, json=body)).status_code == 200

        # The two requests of the race that found it, one after the other:
        # wontfix has no arc to itself nor to done.
        again = await c.post("/tasks/decisions/close", headers=owner, json=body)
        moved = await c.post(
            f"/tasks/{tid}/state",
            headers={**owner, "Accept-Language": "it"},
            json={"state_id": states["done"]["id"], "expected_version": seen},
        )
        now = await _version(c, owner, tid)

        for r in (again, moved):
            assert r.status_code == 409, r.text
            assert r.json()["code"] == "concurrency.stale_version"
            assert r.json()["params"]["current_version"] == now
        assert again.json()["detail"].startswith("It has changed since you read it")
        assert moved.json()["detail"].startswith("È cambiato da quando")
        # On the version it has, the same move is refused for what it is.
        assert (await _to(c, owner, tid, states["done"]["id"])).status_code == 400


async def _signed_up() -> tuple[uuid.UUID, uuid.UUID, dict[str, str]]:
    async with admin_session() as s:
        su = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="STALE MOVE",
        )
    assert su.token is not None
    owner = {
        "Authorization": f"Bearer {su.token}",
        "X-Workspace-Id": str(su.org_id),
        "X-Workspace-Role": "owner",
    }
    return su.org_id, su.user_id, owner


async def test_two_moves_in_a_row_in_one_session_pass() -> None:
    """Each with the version it was given, with the task held by the session
    since before somebody else's change: the row is compared, not the
    instance, which that change left behind."""
    org, user, owner = await _signed_up()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        async with tenant_session(str(org), str(user)) as s:
            held = await tasks_svc.get_task(s, org_id=org, task_id=uuid.UUID(tid))
            before = held.version
            r = await c.patch(
                f"/tasks/{tid}",
                headers=owner,
                json={"expected_version": before, "title": "changed by somebody else"},
            )
            assert r.status_code == 200, r.text
            assert held.version == before

            with pytest.raises(ConflictError) as stale:
                await tasks_svc.set_state(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=held.id,
                    expected_version=before,
                    state_id=uuid.UUID(states["in_progress"]["id"]),
                )
            assert stale.value.code is MessageCode.CONFLICT_STALE_VERSION
            assert stale.value.params == {"current_version": before + 1}

            version = int(r.json()["version"])
            for name in ("in_progress", "verify"):
                version = await tasks_svc.set_state(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=held.id,
                    expected_version=version,
                    state_id=uuid.UUID(states[name]["id"]),
                )
            assert (held.version, held.state_id) == (version, uuid.UUID(states["verify"]["id"]))


async def test_two_moves_at_once_are_both_told_apart_by_the_version(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A checker sends the task back twice at once, telling its cost. One is
    held right after it has read the task, while the other runs: whichever is
    recorded, the other is told the task changed, never that the hold its
    cost was of is gone, which is what the first one's move did."""
    org, user, owner = await _signed_up()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        seen = await _version(c, owner, tid)
        task_id = uuid.UUID(tid)
        async with tenant_session(str(org), str(user)) as s:
            worker = (await workers_svc.open_worker(s, org_id=org, actor_id=user, label="w")).id
            await leases_svc.acquire(
                s, org_id=org, actor_id=user, task_id=task_id, worker_id=worker, ttl_seconds=600
            )

        read, go = asyncio.Event(), asyncio.Event()
        workflow_of = tasks_svc.wf.effective_workflow_for_task

        async def gated(*args: Any, **kwargs: Any) -> Any:
            if not read.is_set():
                read.set()
                await go.wait()
            return await workflow_of(*args, **kwargs)

        monkeypatch.setattr(tasks_svc.wf, "effective_workflow_for_task", gated)

        async def send_back() -> int:
            async with tenant_session(str(org), str(user)) as s:
                return await tasks_svc.set_state(
                    s,
                    org_id=org,
                    actor_id=user,
                    task_id=task_id,
                    expected_version=seen,
                    state_id=uuid.UUID(states["todo"]["id"]),
                    worker_id=worker,
                    report=CheckReport(cause="implementation"),
                    cost=PossessionCost(tokens=10, credits=0),
                )

        held = asyncio.create_task(send_back())
        await asyncio.wait_for(read.wait(), 60)
        other = asyncio.create_task(send_back())
        for _ in range(3000):
            if other.done() or await _a_lock_is_awaited():
                break
            await asyncio.sleep(0.02)
        go.set()
        ended = await asyncio.gather(held, other, return_exceptions=True)

        recorded = [e for e in ended if isinstance(e, int)]
        refused = [e for e in ended if not isinstance(e, int)]
        assert len(recorded) == 1, ended
        assert isinstance(refused[0], ConflictError), ended
        assert refused[0].code is MessageCode.CONFLICT_STALE_VERSION
        assert refused[0].params == {"current_version": recorded[0]}


async def _a_lock_is_awaited() -> bool:
    async with admin_session() as s:
        n = await s.scalar(
            text(
                "SELECT count(*) FROM pg_stat_activity WHERE cardinality(pg_blocking_pids(pid)) > 0"
            )
        )
    return bool(n)


async def test_mcp_says_the_task_changed() -> None:
    from mycelium_mcp.gateway import execute_tool

    org, user, owner = await _signed_up()
    async with tenant_session(str(org), str(user)) as s:
        raw = (await tokens_svc.mint(s, org_id=org, actor_id=user, name="a")).raw
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        seen = await _version(c, owner, tid)
        async with as_agent(raw):
            worker = (await execute_tool("worker_open", {"label": "stale"}))["worker_id"]
            taken = await execute_tool("task_lease_acquire", {"task_id": tid, "worker_id": worker})
            assert "error" not in taken, taken
        # The person moves it on, which ends the agent's hold.
        await _into_verify(c, owner, states, tid)
        async with as_agent(raw):
            out = await execute_tool(
                "set_task_state",
                {
                    "task_id": tid,
                    "expected_version": seen,
                    "state_id": states["in_progress"]["id"],
                    "worker_id": worker,
                },
            )
        err = out["error"]
        assert err["code"] == "concurrency.stale_version", err
        assert err["params"]["current_version"] == await _version(c, owner, tid)
        assert err["detail"].startswith("It has changed since you read it"), err


async def test_the_cli_says_the_task_changed(monkeypatch: pytest.MonkeyPatch) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        loop = asyncio.get_running_loop()

        class _MovedMeanwhile(_Bridge):  # type: ignore[misc]
            """The person moves the task between the command's read and its
            write."""

            def handle_request(self, request: httpx.Request) -> httpx.Response:
                if request.method == "POST" and request.url.path == f"/tasks/{tid}/state":
                    asyncio.run_coroutine_threadsafe(
                        _into_verify(c, owner, states, tid), self.loop
                    ).result()
                return super().handle_request(request)

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(
                transport=_MovedMeanwhile(loop, c), base_url="http://t", headers=cli
            ) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        monkeypatch.setattr(worker_cmd, "client", _client)
        monkeypatch.delenv(worker_cmd.ENV_VAR, raising=False)
        runner = CliRunner()

        def run(app: Any, *args: str) -> Any:
            return runner.invoke(app, list(args), catch_exceptions=False)

        opened = await asyncio.to_thread(run, worker_cmd.app, "open")
        assert opened.exit_code == 0, opened.output
        worker = opened.stdout.strip().split("=", 1)[1].strip("'\"")
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.status_code == 200, r.text

        with pytest.raises(CLIError) as refused:
            await asyncio.to_thread(
                run, tasks_cmd.app, "to", tid, "in_progress", "--worker", worker
            )

    shown = str(refused.value)
    assert shown.startswith("409 concurrency.stale_version: It has changed since you read it"), (
        shown
    )
