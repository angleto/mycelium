"""A person's decision and the close citing it are one act (task 774fed68).

The web's "decide and close" made two requests, the decision and then the
move: a move the server refused left the decision recorded, about a task the
person had meant to close and had not, and an agent checking that task could
later close it citing words the person never meant to stand alone. The act
is now one operation, ``tasks.decide_and_close`` (REST ``POST
/tasks/decisions/close``, the MCP tool ``task_decide_and_close``, the CLI
``mycelium task decide ... --close-into STATE``): the decision and every
move are written in one transaction, and a refused move rolls back all of
it.

Observed failing against the base without the operation: the route did not
exist (404 on every REST test) and the CLI had no ``--close-into``.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from test_transition_refusal_payload import (  # type: ignore[import-not-found]
    _closing_workflow,
    _into_verify,
)
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _owner,
    _task,
)
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_core.db import tenant_session
from mycelium_core.models.person_decision import PersonDecision, PersonDecisionTask


async def _decisions_about(c: AsyncClient, h: dict[str, str], *task_ids: str) -> int:
    """What the database holds, read in the workspace's own session rather
    than through a read route that chooses what to show. Not an admin
    session: row security shows a session with no workspace no rows, and a
    count of zero would then prove nothing."""
    me = (await c.get("/auth/me", headers=h)).json()["user_id"]
    async with tenant_session(h["X-Workspace-Id"], me) as s:
        return int(
            (
                await s.execute(
                    select(func.count(func.distinct(PersonDecision.id)))
                    .join(PersonDecisionTask, PersonDecisionTask.decision_id == PersonDecision.id)
                    .where(PersonDecisionTask.task_id.in_(task_ids))
                )
            ).scalar_one()
        )


async def _close(c: AsyncClient, h: dict[str, str], tid: str, state_id: str) -> dict[str, Any]:
    version = (await c.get(f"/tasks/{tid}", headers=h)).json()["version"]
    return {"task_id": tid, "expected_version": version, "state_id": state_id}


async def test_a_refused_close_records_no_decision() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)  # in todo: wontfix is reached only from verify

        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={
                "kind": "wontfix",
                "closes": [await _close(c, owner, tid, states["wontfix"]["id"])],
                "reason": "superseded",
            },
        )

        assert r.status_code == 400, r.text
        assert r.json()["code"] == "workflow.transition_not_allowed"
        assert r.json()["params"]["to_state"] == "wontfix"
        assert await _decisions_about(c, owner, tid) == 0
        got = (await c.get("/tasks/decisions", headers=owner, params={"task_id": tid})).json()
        assert got["decisions"] == []
        assert (await c.get(f"/tasks/{tid}", headers=owner)).json()["state_id"] == states["todo"][
            "id"
        ]


async def test_a_close_on_a_stale_version_records_no_decision() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        close = await _close(c, owner, tid, states["wontfix"]["id"])
        close["expected_version"] -= 1

        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={"kind": "wontfix", "closes": [close], "reason": "superseded"},
        )

        assert r.status_code == 409, r.text
        assert await _decisions_about(c, owner, tid) == 0


async def test_one_refused_close_of_several_records_nothing_and_names_the_task() -> None:
    """The first task closes, the second is refused: the first's move is
    rolled back with the decision, and the refusal says which task."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        ok, refused = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, ok)

        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={
                "kind": "wontfix",
                "closes": [
                    await _close(c, owner, ok, states["wontfix"]["id"]),
                    await _close(c, owner, refused, states["wontfix"]["id"]),
                ],
                "reason": "superseded",
            },
        )

        assert r.status_code == 400, r.text
        assert r.json()["params"]["task_id"] == refused
        assert await _decisions_about(c, owner, ok, refused) == 0
        assert (await c.get(f"/tasks/{ok}", headers=owner)).json()["state_id"] == states["verify"][
            "id"
        ]


async def test_an_accepted_act_records_the_decision_and_closes_citing_it() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)

        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={
                "kind": "wontfix",
                "closes": [await _close(c, owner, tid, states["wontfix"]["id"])],
                "reason": "superseded",
            },
        )

        assert r.status_code == 200, r.text
        body = r.json()
        task = (await c.get(f"/tasks/{tid}", headers=owner)).json()
        assert task["state_id"] == states["wontfix"]["id"]
        assert body["tasks"] == [{"id": tid, "version": task["version"]}]
        assert body["decision"]["task_ids"] == [tid]
        assert body["decision"]["reason"] == "superseded"
        got = (await c.get("/tasks/decisions", headers=owner, params={"task_id": tid})).json()
        assert [d["id"] for d in got["decisions"]] == [body["decision"]["id"]]
        # The count the refusal tests read as zero reads one here.
        assert await _decisions_about(c, owner, tid) == 1


async def test_a_task_named_twice_is_refused() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        close = await _close(c, owner, tid, states["wontfix"]["id"])

        r = await c.post(
            "/tasks/decisions/close",
            headers=owner,
            json={"kind": "wontfix", "closes": [close, close], "reason": "superseded"},
        )

        assert r.status_code == 400, r.text
        assert r.json()["params"] == {"reason": "task_repeated"}
        assert await _decisions_about(c, owner, tid) == 0


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_the_cli_decides_and_closes_in_one_act(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        loop = asyncio.get_running_loop()

        # A person's act: the CLI speaks with the person's own session.
        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=owner) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        done = await asyncio.to_thread(
            _runner.invoke,
            tasks_cmd.app,
            ["decide", "wontfix", tid, "-m", "superseded", "--close-into", "wontfix"],
            catch_exceptions=False,
        )

        assert done.exit_code == 0, done.output
        assert "closed into 'wontfix'" in " ".join(done.output.split())
        task = (await c.get(f"/tasks/{tid}", headers=owner)).json()
        assert task["state_id"] == states["wontfix"]["id"]
        assert await _decisions_about(c, owner, tid) == 1
