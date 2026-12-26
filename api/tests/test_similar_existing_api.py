"""Over REST the answer of a creation depends on who created: a person is told
only of what is near, an agent of the nearest whatever they are
(task afcfc1b2, docs/adr/0136).

Seen failing on 97643a41: no answer had ``similar_existing``."""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override
from mycelium_mcp.worker_arg import _WORKER


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _person(c: AsyncClient) -> dict[str, str]:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "SIMILAR",
        },
    )
    assert r.status_code == 200, r.text
    su = r.json()
    return {"Authorization": f"Bearer {su['token']}", "X-Workspace-Id": su["workspace_id"]}


async def _agent(h: dict[str, str], scope: list[str] | None = None) -> dict[str, str]:
    """The headers of an agent of that person, with the worker it opened."""
    token = await stdio_agent(
        h["Authorization"].removeprefix("Bearer "), h["X-Workspace-Id"], scope=scope
    )
    return {**h, "Authorization": f"Bearer {token}", "X-Mycelium-Worker": str(_WORKER.get())}


async def _made(c: AsyncClient, h: dict[str, str], path: str, **body: Any) -> dict[str, Any]:
    r = await c.post(path, headers=h, json=body)
    assert r.status_code == 200, r.text
    made: dict[str, Any] = r.json()
    return made


def _titles(made: dict[str, Any]) -> list[str]:
    return [x["title"] for x in made["similar_existing"]]


async def test_a_person_is_told_of_the_near_one_and_not_of_the_far_one() -> None:
    async with _client() as c:
        h = await _person(c)
        first = await _made(c, h, "/tasks", title="heron count drops twice weekly")
        near = await _made(c, h, "/tasks", title="heron count drops twice monthly")
        assert near["similar_existing"] == [
            {"id": first["id"], "title": first["title"], "state": "todo"}
        ]
        assert (await _made(c, h, "/tasks", title="buy bread"))["similar_existing"] == []

        title = "heron count drops twice weekly in the north marsh since may"
        await _made(c, h, "/notes", kind="text", title=title)
        note = await _made(c, h, "/notes", kind="text", title=title + " again")
        assert _titles(note) == [title]
        assert note["similar_existing"][0]["state"] is None
        far = await _made(c, h, "/notes", kind="text", title="buy bread")
        assert far["similar_existing"] == []


async def test_an_agent_is_told_of_the_nearest_on_every_route_that_creates() -> None:
    async with _client() as c:
        person = await _person(c)
        h = await _agent(person)
        task = await _made(c, h, "/tasks", title="heron count drops")
        assert "heron count drops" in _titles(await _made(c, h, "/tasks", title="buy bread"))
        note = await _made(c, h, "/notes", kind="text", title="heron ledger", text="one")
        assert _titles(await _made(c, h, "/notes", kind="text", title="bread", text="x")) == [
            "heron ledger"
        ]
        work = await _made(c, h, f"/tasks/{task['id']}/notes", title="heron ledger", text="x")
        assert "heron ledger" in _titles(work)
        derived = await _made(c, h, f"/notes/{note['id']}/derive-task", title="heron count")
        assert "heron count drops" in _titles(derived)
        promoted = await _made(c, h, f"/notes/{note['id']}/promote", title="heron count")
        assert "heron count drops" in _titles(promoted)


async def test_naming_a_project_does_not_hide_the_near_one() -> None:
    """``X-Project-Id`` narrows what a search reads, not what already exists:
    on 47796f8a a task made with it was answered an empty list."""
    async with _client() as c:
        person = await _person(c)
        for h in (person, await _agent(person)):
            task = await _made(c, h, "/tasks", title="heron count drops")
            note = await _made(c, h, "/notes", kind="text", title="heron ledger", text="one")
            r = await c.get("/projects", headers=person)
            assert r.status_code == 200, r.text
            named = {**h, "X-Project-Id": r.json()[0]["id"]}
            again = await _made(c, named, "/tasks", title="heron count drops")
            assert task["id"] in [x["id"] for x in again["similar_existing"]]
            again = await _made(c, named, "/notes", kind="text", title="heron ledger", text="two")
            assert note["id"] in [x["id"] for x in again["similar_existing"]]


@pytest.mark.parametrize("reads", [None, "the other kind"])
async def test_an_agent_that_may_not_read_a_kind_is_shown_no_title(reads: str | None) -> None:
    async with _client() as c:
        person = await _person(c)
        await _made(c, person, "/tasks", title="heron count drops")
        await _made(c, person, "/notes", kind="text", title="heron ledger")
        h = await _agent(person, ["tasks:write", *(["notes:read"] if reads else [])])
        assert (await _made(c, h, "/tasks", title="heron count drops"))["similar_existing"] is None
        h = await _agent(person, ["notes:write", *(["tasks:read"] if reads else [])])
        n = await _made(c, h, "/notes", kind="text", title="heron ledger")
        assert n["similar_existing"] is None
