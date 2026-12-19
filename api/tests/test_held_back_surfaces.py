"""A held-back task says so on every read and take, and an agent proposes
ending the hold to the person (task c0010da1, amendment of docs/adr/0113).

Found in use: a person handed an agent task c0010da1, whose finish-to-start
predecessor was in ``verify``. ``get_task`` answered ``todo`` and nothing
else, ``task_lease_acquire`` granted the lease and said nothing, the move
into work was then refused with ``task.held_back``, and removing the
dependency was refused with ``task.hold.release`` with no act on MCP to put
that decision in front of the person.

Measured here against the real app, at the doors an agent and a person use:

* ``held_back_by`` names the predecessor on ``GET /tasks/{id}``, ``GET
  /tasks``, ``POST /tasks/{id}/leases``, MCP ``get_task`` and MCP
  ``task_lease_acquire`` while the predecessor is open (``todo``) or in a
  checking station (``verify``), and is empty (absent on MCP) once the
  predecessor is done or once the successor is already in work;
* the refusal of the start agrees with the read;
* ``release_dependency_hold`` over MCP proposes the act, the person reads
  the edge by name and confirms it, the edge is gone and the agent starts
  the task; an unknown dependency is refused at the proposal.

Mutants run against these tests on 2026-12-18 and reverted, each failing the
test named:

* the successor's ``awaits_start`` filter dropped from
  ``readiness.holding_back_by_task``:
  ``test_a_task_already_in_work_is_not_held_back``;
* ``admit`` removed from ``tasks.release_dependency_hold``, the label of
  ``task_dependencies`` removed from ``person_acts``:
  ``test_an_agent_proposes_ending_the_hold_and_the_person_confirms``;
* ``GET /tasks`` passing an empty ``held_back_by``, MCP
  ``task_lease_acquire`` not passing it:
  ``test_every_door_says_what_holds_a_task_back`` (both cases).
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from tests_helpers import as_agent, mcp_handoff, stdio_agent

from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_mcp.server import (
    get_task,
    list_dependencies,
    remove_dependency,
    set_task_state,
    task_lease_acquire,
    task_lease_release,
    worker_open,
)
from mycelium_mcp.tools_person_acts import TOOLS


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Ws:
    """A person's workspace with the station workflow in use on c0010da1."""

    def __init__(self, c: AsyncClient, su: dict[str, Any]) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.h = {"Authorization": f"Bearer {self.token}", "X-Workspace-Id": self.org}
        self.states: dict[str, str] = {}
        self.agent = ""

    async def task(self, title: str) -> str:
        r = await self.c.post("/tasks", headers=self.h, json={"title": title})
        assert r.status_code == 200, r.text
        return str(r.json()["id"])

    async def move(self, tid: str, *names: str) -> None:
        """The person moves the task: a person is not stopped by the hold."""
        for name in names:
            version = (await self.c.get(f"/tasks/{tid}", headers=self.h)).json()["version"]
            r = await self.c.post(
                f"/tasks/{tid}/state",
                headers=self.h,
                json={"state_id": self.states[name], "expected_version": version},
            )
            assert r.status_code == 200, r.text

    async def fs(self, pred: str, succ: str) -> str:
        r = await self.c.post(
            "/dependencies",
            headers=self.h,
            json={"predecessor_id": pred, "successor_id": succ, "type": "FS"},
        )
        assert r.status_code == 200, r.text
        return str(r.json()["id"])


async def _ws(c: AsyncClient) -> _Ws:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "HELD BACK",
        },
    )
    assert r.status_code == 200, r.text
    ws = _Ws(c, r.json())
    owner = {**ws.h, "X-Workspace-Role": "owner"}
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    edits: list[dict[str, Any]] = [
        {k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")} for s in states
    ]
    edits.append({"name": "verify", "ord": 10, "checks_work": True})
    pairs = [
        ("todo", "in_progress"),
        ("in_progress", "verify"),
        ("verify", "done"),
        ("verify", "todo"),
    ]
    r = await c.patch(
        f"/workflows/{wf['id']}",
        headers=owner,
        json={
            "name": wf["name"],
            "states": edits,
            "transitions": [{"from_state": a, "to_state": b} for a, b in pairs],
        },
    )
    assert r.status_code == 204, r.text
    got = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    ws.states = {s["name"]: s["id"] for s in got}
    ws.agent = await stdio_agent(ws.token, ws.org)
    return ws


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _code(fn: Any, **kwargs: Any) -> str:
    """A tool's refusal code, raised or in the ``{"error": ...}`` envelope."""
    try:
        got = await fn(**kwargs)
    except DomainError as exc:
        return exc.code.value
    error = got.get("error") if isinstance(got, dict) else None
    assert error is not None, got
    return str(error["code"])


async def _surfaces(ws: _Ws, succ: str, pred: str, *, release: bool = True) -> dict[str, Any]:
    """What every door says about ``succ``: REST one task, REST the list,
    REST the take, MCP the read and MCP the take."""
    one = (await ws.c.get(f"/tasks/{succ}", headers=ws.h)).json()
    listed = (await ws.c.get("/tasks", headers=ws.h, params=[("ids", succ), ("ids", pred)])).json()
    by_id = {t["id"]: t for t in listed}
    worker = (await ws.c.post("/tasks/workers", headers=ws.h, json={"label": "p"})).json()["id"]
    took = await ws.c.post(f"/tasks/{succ}/leases", headers=ws.h, json={"worker_id": worker})
    assert took.status_code == 200, took.text
    released = await ws.c.post(
        f"/tasks/{succ}/leases/release", headers=ws.h, json={"worker_id": worker}
    )
    assert released.status_code == 200, released.text
    async with as_agent(ws.agent):
        read = await get_task(token="", org_id="", task_id=succ)
        aw = (await worker_open(token="", org_id=""))["worker_id"]
        lease = await task_lease_acquire(token="", org_id="", task_id=succ, worker_id=aw)
        if release:
            await mcp_handoff(succ, aw)
            await task_lease_release(token="", org_id="", task_id=succ, worker_id=aw)
    return {
        "rest_get": one["held_back_by"],
        "rest_list": by_id[succ]["held_back_by"],
        "rest_list_pred": by_id[pred]["held_back_by"],
        "rest_lease": took.json()["held_back_by"],
        "mcp_get": read,
        "mcp_lease": lease,
        "agent_worker": aw,
        "version": one["version"],
    }


@pytest.mark.parametrize("pred_state", ["todo", "verify"])
async def test_every_door_says_what_holds_a_task_back(pred_state: str) -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred = await ws.task("the predecessor")
        succ = await ws.task("the successor")
        await ws.fs(pred, succ)
        if pred_state == "verify":
            await ws.move(pred, "in_progress", "verify")

        got = await _surfaces(ws, succ, pred, release=False)
        assert got["rest_get"] == [pred]
        assert got["rest_list"] == [pred]
        assert got["rest_list_pred"] == []
        assert got["rest_lease"] == [pred]
        assert got["mcp_get"]["state"] == "todo"
        assert got["mcp_get"]["held_back_by"] == [pred]
        assert got["mcp_lease"]["held_back_by"] == [pred]
        # The read agrees with the refusal of the start it announces.
        async with as_agent(ws.agent):
            refused = await _code(
                set_task_state,
                token="",
                org_id="",
                task_id=succ,
                expected_version=got["version"],
                state_id=ws.states["in_progress"],
                worker_id=got["agent_worker"],
            )
            await mcp_handoff(succ, got["agent_worker"])
            await task_lease_release(
                token="", org_id="", task_id=succ, worker_id=got["agent_worker"]
            )
        assert refused == MessageCode.TASK_HELD_BACK.value

        # Finished: nothing holds it back, and MCP leaves the key out.
        if pred_state == "todo":
            await ws.move(pred, "in_progress", "verify")
        await ws.move(pred, "done")
        got = await _surfaces(ws, succ, pred)
        assert got["rest_get"] == []
        assert got["rest_list"] == []
        assert got["rest_lease"] == []
        assert "held_back_by" not in got["mcp_get"]
        assert "held_back_by" not in got["mcp_lease"]


async def test_a_task_already_in_work_is_not_held_back() -> None:
    """Held back from STARTING: a successor a person already started reads
    empty while its predecessor is still open."""
    async with _client() as c:
        ws = await _ws(c)
        pred = await ws.task("the predecessor")
        succ = await ws.task("the successor")
        await ws.fs(pred, succ)
        await ws.move(pred, "in_progress", "verify")
        await ws.move(succ, "in_progress")
        got = await _surfaces(ws, succ, pred)
        assert got["rest_get"] == []
        assert got["rest_list"] == []
        assert got["rest_lease"] == []
        assert got["mcp_get"]["state"] == "in_progress"
        assert "held_back_by" not in got["mcp_get"]
        assert "held_back_by" not in got["mcp_lease"]


async def test_an_agent_proposes_ending_the_hold_and_the_person_confirms() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred = await ws.task("e27cdce3 the predecessor")
        succ = await ws.task("c0010da1 the successor")
        dep = await ws.fs(pred, succ)
        await ws.move(pred, "in_progress", "verify")

        async with as_agent(ws.agent):
            listed = await list_dependencies(token="", org_id="", task_id=succ)
            assert [d["id"] for d in listed["items"]] == [dep]
            # The dead end of c0010da1: a model does not end the hold itself.
            refused = await _code(remove_dependency, token="", org_id="", dependency_id=dep)
            assert refused == MessageCode.TASK_HOLD_RELEASE.value
            # A dependency that does not exist is refused at the proposal.
            unknown = await _code(
                TOOLS["release_dependency_hold"],
                token="",
                org_id="",
                dependency_id=str(uuid.uuid4()),
            )
            assert unknown == MessageCode.DOMAIN_ERROR.value
            prop = await TOOLS["release_dependency_hold"](token="", org_id="", dependency_id=dep)
        assert prop["status"] == "pending", prop
        assert prop["operation"] == "tasks.release_dependency_hold"
        assert prop["decision_url"].endswith(f"/decisions/{prop['decision_id']}?workspace={ws.org}")
        # Proposing changed nothing.
        assert [
            d["id"] for d in (await c.get(f"/dependencies?task_id={succ}", headers=ws.h)).json()
        ] == [dep]

        shown = (await c.get(f"/decisions/{prop['decision_id']}", headers=ws.h)).json()
        assert shown["status"] == "open"
        act = next(o for o in shown["options"] if o["kind"] == "act")
        assert act["act"]["operation"] == "tasks.release_dependency_hold"
        fields = {f["name"]: f for f in act["act"]["fields"]}
        assert fields["dependency_id"]["objects"] == [
            {"id": dep, "label": "e27cdce3 the predecessor (FS) -> c0010da1 the successor"}
        ]

        r = await c.post(
            "/decisions/answer",
            headers=ws.h,
            json={"decision_id": prop["decision_id"], "digest": shown["digest"], "key": act["key"]},
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "answered"
        assert r.json()["answer"]["result"] == {"dependency_id": dep, "removed": True}
        assert (await c.get(f"/dependencies?task_id={succ}", headers=ws.h)).json() == []

        async with as_agent(ws.agent):
            read = await get_task(token="", org_id="", task_id=succ)
            assert "held_back_by" not in read
            aw = (await worker_open(token="", org_id=""))["worker_id"]
            await task_lease_acquire(token="", org_id="", task_id=succ, worker_id=aw)
            moved = await set_task_state(
                token="",
                org_id="",
                task_id=succ,
                expected_version=read["version"],
                state_id=ws.states["in_progress"],
                worker_id=aw,
            )
        assert moved["task_id"] == succ
        now = (await c.get(f"/tasks/{succ}", headers=ws.h)).json()
        assert now["state"] == "in_progress"
