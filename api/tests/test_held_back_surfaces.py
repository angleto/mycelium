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
  ``waits.holds``:
  ``test_a_task_already_in_work_is_not_held_back``;
* ``admit`` removed from ``tasks.release_dependency_hold``, the label of
  ``task_dependencies`` removed from ``person_acts``:
  ``test_an_agent_proposes_ending_the_hold_and_the_person_confirms``;
* ``GET /tasks`` passing an empty ``held_back_by``, MCP
  ``task_lease_acquire`` not passing it:
  ``test_every_door_says_what_holds_a_task_back`` (both cases).
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Awaitable, Callable, Iterator
from typing import Any

import httpx
import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_verification_record_surfaces import _Bridge  # type: ignore[import-not-found]
from tests_helpers import as_agent, mcp_handoff, stdio_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode, render
from mycelium_core.models.dependency import DependencyType
from mycelium_core.security import decode_token
from mycelium_core.services import decision_requests as requests_svc
from mycelium_mcp.server import (
    add_dependency,
    get_task,
    list_dependencies,
    remove_dependency,
    set_task_state,
    task_lease_acquire,
    task_lease_release,
    worker_open,
)
from mycelium_mcp.tools_notes import TOOLS as NOTE_TOOLS
from mycelium_mcp.tools_person_acts import TOOLS
from mycelium_mcp.worker_arg import _WORKER


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


#: Why the waits of these tests were set.
WHY = "the second reads what the first writes"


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
            json={"predecessor_id": pred, "successor_id": succ, "type": "FS", "reason": WHY},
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


def _waited(holds: list[dict[str, Any]]) -> list[str]:
    """The tasks waited for, as ``held_back_by`` names them."""
    return [h["task_id"] for h in holds]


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
        assert _waited(got["rest_get"]) == [pred]
        assert _waited(got["rest_list"]) == [pred]
        assert got["rest_list_pred"] == []
        assert _waited(got["rest_lease"]) == [pred]
        assert got["mcp_get"]["state"] == "todo"
        assert _waited(got["mcp_get"]["held_back_by"]) == [pred]
        assert _waited(got["mcp_lease"]["held_back_by"]) == [pred]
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
        (waiting,) = await _waits(ws, succ)
        act = next(o for o in shown["options"] if o["kind"] == "act")
        assert act["act"]["operation"] == "tasks.release_dependency_hold"
        fields = {f["name"]: f for f in act["act"]["fields"]}
        assert fields["dependency_id"]["objects"] == [
            {
                "id": dep,
                "label": '"c0010da1 the successor" waits for "e27cdce3 the predecessor" to finish',
                "said": [
                    {"text": "\u201c", "theirs": False},
                    {"text": "e27cdce3 the predecessor", "theirs": True},
                    {"text": "\u201d \u2192 \u201c", "theirs": False},
                    {"text": "c0010da1 the successor", "theirs": True},
                    {"text": "\u201d", "theirs": False},
                ],
                "wait": waiting,
            }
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


# ----- a wait says why and who, and can be put back (task fe7fa7e7, ADR-0129) ----


async def _waits(ws: _Ws, task: str) -> list[dict[str, Any]]:
    r = await ws.c.get("/dependencies", headers=ws.h, params={"task_id": task})
    assert r.status_code == 200, r.text
    return list(r.json())


async def _forget_reason(ws: _Ws, dep: str) -> None:
    """Leave ``dep`` as migration 0108 found every dependency: no reason."""
    user = str(decode_token(ws.token)["sub"])
    async with tenant_session(ws.org, user) as s:
        await s.execute(
            text("UPDATE task_dependencies SET reason = NULL WHERE id = :d"), {"d": uuid.UUID(dep)}
        )


async def test_a_wait_says_what_it_waits_for_why_and_who_set_it() -> None:
    async with _client() as c:
        ws = await _ws(c)
        actors = (await c.get("/actors", headers=ws.h)).json()
        pred, other, succ = [await ws.task(t) for t in ("write it", "review it", "read it")]
        first = await ws.fs(pred, succ)
        async with as_agent(ws.agent):
            second = (
                await add_dependency(
                    token="",
                    org_id="",
                    predecessor_id=other,
                    successor_id=succ,
                    type=DependencyType.FS,
                    reason="nobody reads a draft",
                )
            )["id"]
            seen = (await get_task(token="", org_id="", task_id=succ))["held_back_by"]
        held = (await c.get(f"/tasks/{succ}", headers=ws.h)).json()["held_back_by"]
        assert [(h["dependency_id"], h["title"], h["state"], h["reason"]) for h in held] == [
            (first, "write it", "todo", WHY),
            (second, "review it", "todo", "nobody reads a draft"),
        ]
        # The agent acts for the same user: the kind of caller tells them apart.
        assert [h["set_by_agent"] for h in held] == [False, True]
        assert held[0]["set_by"] in {a["handle"] for a in actors if a["kind"] == "user"}
        assert [h["dependency_id"] for h in seen] == [first, second]
        assert [h["reason"] for h in seen] == [WHY, "nobody reads a draft"]

        # Each says how many others hold the task: ending one is not enough.
        assert {w["id"]: (w["holding"], w["other_holds"]) for w in await _waits(ws, succ)} == {
            first: (True, 1),
            second: (True, 1),
        }
        await ws.move(other, "in_progress", "verify", "done")
        assert {w["id"]: (w["holding"], w["other_holds"]) for w in await _waits(ws, succ)} == {
            first: (True, 0),
            second: (False, 1),
        }

        # One set before reasons were recorded says so, and invents none.
        await _forget_reason(ws, first)
        (held,) = (await c.get(f"/tasks/{succ}", headers=ws.h)).json()["held_back_by"]
        assert held["reason"] is None
        # The same wait, on the panel both tasks show.
        for this, direction in ((succ, "out"), (pred, "in")):
            items = (
                await c.get(
                    "/connections", headers=ws.h, params={"this_kind": "task", "this_id": this}
                )
            ).json()["items"]
            mine = next(i for i in items if i["handle"] == f"dep:{first}")
            assert mine["direction"] == direction
            assert (mine["wait"]["successor_title"], mine["wait"]["reason"]) == ("read it", None)


async def test_a_wait_without_a_reason_is_refused_at_every_door() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        edge = {"predecessor_id": pred, "successor_id": succ, "type": "FS"}
        assert (await c.post("/dependencies", headers=ws.h, json=edge)).status_code == 422
        # White space, and characters that draw nothing, alone or together.
        for blank in ("  ", "\u200b", " \u200b\ufeff\u2060 ", "\u3164", "\u2800", "\u0301"):
            r = await c.post("/dependencies", headers=ws.h, json={**edge, "reason": blank})
            assert (r.status_code, r.json()["code"]) == (400, "dependency.reason"), ascii(blank)
        r = await c.post(
            "/connections/connect",
            headers=ws.h,
            json={
                "this_kind": "task",
                "this_id": succ,
                "relation": "depends_on",
                "direction": "out",
                "that_kind": "task",
                "that_id": pred,
            },
        )
        assert (r.status_code, r.json()["code"]) == (400, "dependency.reason")
        async with as_agent(ws.agent):
            got = await _code(add_dependency, token="", org_id="", **edge, reason="")
        assert got == "dependency.reason"
        assert await _waits(ws, succ) == []


@pytest.mark.parametrize("door", ["delete", "disconnect", "release"])
@pytest.mark.parametrize("recorded", [True, False])
async def test_a_removed_wait_is_put_back_as_it_was(door: str, recorded: bool) -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        if not recorded:
            await _forget_reason(ws, dep)
        (before,) = await _waits(ws, succ)
        if door == "delete":
            r = await c.delete(f"/dependencies/{dep}", headers=ws.h)
        elif door == "disconnect":
            r = await c.post(
                "/connections/disconnect",
                headers=ws.h,
                json={
                    "this_kind": "task",
                    "this_id": succ,
                    "handle": f"dep:{dep}",
                    "that_kind": "task",
                },
            )
        else:
            r = await c.post(
                "/dependencies/release-hold", headers=ws.h, json={"dependency_id": dep}
            )
        assert r.status_code in (200, 204), r.text
        assert await _waits(ws, succ) == []

        # Another workspace does not see it, let alone put it back.
        stranger = await _ws(c)
        back = {"dependency_id": dep}
        r = await c.post("/dependencies/restore", headers=stranger.h, json=back)
        assert (r.status_code, r.json()["code"]) == (404, "dependency.not_removed")

        r = await c.post("/dependencies/restore", headers=ws.h, json=back)
        assert r.status_code == 200, r.text
        assert r.json()["put_back"]["by_agent"] is False
        assert {**r.json(), "put_back": None} == before
        assert await _waits(ws, succ) == [r.json()]
        # Once: what is back is not removed any more.
        r = await c.post("/dependencies/restore", headers=ws.h, json=back)
        assert (r.status_code, r.json()["code"]) == (404, "dependency.not_removed")


async def test_putting_a_wait_back_meets_the_graph_as_it_is_now() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        back = {"dependency_id": dep}
        await c.delete(f"/dependencies/{dep}", headers=ws.h)
        twin = await ws.fs(pred, succ)
        r = await c.post("/dependencies/restore", headers=ws.h, json=back)
        assert (r.status_code, r.json()["code"]) == (409, "dependency.exists")
        await c.delete(f"/dependencies/{twin}", headers=ws.h)
        opposite = await ws.fs(succ, pred)
        r = await c.post("/dependencies/restore", headers=ws.h, json=back)
        assert (r.status_code, r.json()["code"]) == (400, "dependency.cycle")
        # A refusal consumed nothing: with the way clear it goes back.
        await c.delete(f"/dependencies/{opposite}", headers=ws.h)
        r = await c.post("/dependencies/restore", headers=ws.h, json=back)
        assert r.status_code == 200, r.text


async def test_the_persons_answer_ends_the_wait_it_was_asked_about() -> None:
    """Measured in production on 2026-12-19: an escalation asked whether to
    remove a dependency, the person answered yes, and the dependency stayed,
    because the option carried no act. Carrying it, one answer is enough;
    without it, the message says the answer changes nothing by itself."""
    from mycelium_mcp import tools_tasks

    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("the long one"), await ws.task("the ready one")
        dep = await ws.fs(pred, succ)
        options: list[dict[str, Any]] = [
            {
                "label": "Stop waiting",
                "consequence": "It can start now.",
                "act": {
                    "operation": "tasks.release_dependency_hold",
                    "params": {"dependency_id": dep},
                },
            },
            {"label": "Keep waiting", "consequence": "It starts when the long one ends."},
        ]
        async with as_agent(ws.agent):
            aw = str(_WORKER.get())
            await task_lease_acquire(token="", org_id="", task_id=succ, worker_id=aw)
            raised = await tools_tasks.TOOLS["escalate_task"](
                token="",
                org_id="",
                task_id=succ,
                reason="scope",
                worker_id=aw,
                request={
                    "context": "The ready one needs nothing the long one makes.",
                    "question": "Should it go on waiting?",
                    "options": options,
                    "recommended": "Stop waiting",
                    "recommendation": "Nothing is gained by waiting.",
                },
            )
            assert "error" not in raised, raised
            st = await tools_tasks.TOOLS["task_escalations"](token="", org_id="", task_id=succ)
        asked = st["escalations"][0]["question"]
        user = str(decode_token(ws.token)["sub"])
        async with tenant_session(ws.org, user) as s:
            row = await requests_svc.get(
                s,
                org_id=uuid.UUID(ws.org),
                person_id=uuid.UUID(user),
                request_id=uuid.UUID(asked["decision_id"]),
            )
            lines = requests_svc.as_message(row, "en")
        said = render(MessageCode.DECISION_OPT_RECORDS, "en")
        assert [line.endswith(said) for line in lines if line.startswith("- ")] == [False, True]
        # Asking ended nothing.
        assert [w["id"] for w in await _waits(ws, succ)] == [dep]

        r = await c.post(
            "/decisions/answer",
            headers=ws.h,
            json={
                "decision_id": asked["decision_id"],
                "digest": asked["digest"],
                "label": "Stop waiting",
            },
        )
        assert r.status_code == 200, r.text
        assert await _waits(ws, succ) == []
        read = (await c.get(f"/tasks/{succ}", headers=ws.h)).json()
        assert read["held_back_by"] == []
        async with as_agent(ws.agent):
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
        assert moved["task_id"] == succ, moved


async def test_two_waits_for_one_task_are_told_apart_by_name() -> None:
    """The wrong wait was removed in production on 2026-12-19: two rows began
    with the predecessor they shared. Named, the task that waits comes first,
    so two waits for one task differ from their first words."""
    async with _client() as c:
        ws = await _ws(c)
        pred = await ws.task("the shared one")
        succs = [await ws.task("the first reader"), await ws.task("the second reader")]
        deps = [await ws.fs(pred, s) for s in succs]
        names = []
        for dep in deps:
            async with as_agent(ws.agent):
                prop = await TOOLS["release_dependency_hold"](
                    token="", org_id="", dependency_id=dep
                )
            shown = (await c.get(f"/decisions/{prop['decision_id']}", headers=ws.h)).json()
            act = next(o for o in shown["options"] if o["kind"] == "act")["act"]
            names.append(act["fields"][0]["objects"][0]["label"])
        assert names == [
            '"the first reader" waits for "the shared one" to finish',
            '"the second reader" waits for "the shared one" to finish',
        ]


def _terminal(
    c: AsyncClient, ws: _Ws, monkeypatch: pytest.MonkeyPatch
) -> Callable[..., Awaitable[str]]:
    """``mycelium task ...`` as the workspace's person, answering its output."""
    loop = asyncio.get_running_loop()

    @contextlib.contextmanager
    def _cli_client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
        with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=ws.h) as sync:
            yield sync

    monkeypatch.setattr(tasks_cmd, "client", _cli_client)

    async def run(*args: str, stdin: str = "") -> str:
        got = await asyncio.to_thread(
            CliRunner().invoke, tasks_cmd.app, list(args), input=stdin, catch_exceptions=False
        )
        assert got.exit_code == 0, got.output
        return " ".join(got.output.split())

    return run


async def test_the_terminal_says_the_wait_ends_it_and_puts_it_back(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("write [it]"), await ws.task("read it")
        run = _terminal(c, ws, monkeypatch)

        assert "waits for" in await run("wait", succ, pred, "--why", "nothing [yet] to read")
        (before,) = await _waits(ws, succ)
        shown = await run("show", succ)
        assert "Cannot start: it waits for write [it] (todo) to finish" in shown
        assert "why: nothing [yet] to read" in shown
        assert "[FS]" not in await run("graph", succ)

        # Not confirmed, nothing ends.
        no = await asyncio.to_thread(
            CliRunner().invoke, tasks_cmd.app, ["unwait", succ, pred], input="n\n"
        )
        assert no.exit_code == 1
        assert "'read it' waits for 'write [it]' to finish" in no.output
        assert "'read it' will be able to start immediately." in no.output
        assert await _waits(ws, succ) == [before]
        ended = await run("unwait", succ, pred, stdin="y\n")
        assert f"mycelium task rewait {before['id']}" in ended
        assert await _waits(ws, succ) == []
        await run("rewait", before["id"])
        (after,) = await _waits(ws, succ)
        assert {**after, "put_back": None} == before


async def test_a_reason_is_kept_in_any_script() -> None:
    """Refusing what draws nothing refuses no words: a joiner inside an emoji
    or a Persian word stays where it was written."""
    async with _client() as c:
        ws = await _ws(c)
        for said in (
            "\u5148\u306b\u66f8\u304f",
            "\u0645\u06cc\u200c\u062e\u0648\u0627\u0647\u0645",
            "\U0001f469\u200d\U0001f4bb",
            "3",
            "?",
        ):
            pred, succ = await ws.task("a"), await ws.task("b")
            r = await c.post(
                "/dependencies",
                headers=ws.h,
                json={"predecessor_id": pred, "successor_id": succ, "type": "FS", "reason": said},
            )
            assert (r.status_code, r.json()["reason"]) == (200, said)


async def _ends_as_proposed(ws: _Ws, dep: str) -> None:
    """The agent proposes ending ``dep`` and the person confirms it."""
    async with as_agent(ws.agent):
        prop = await TOOLS["release_dependency_hold"](token="", org_id="", dependency_id=dep)
    r = await _confirm(ws, prop["decision_id"])
    assert r.status_code == 200, r.text


async def _confirm(ws: _Ws, decision_id: str) -> httpx.Response:
    shown = (await ws.c.get(f"/decisions/{decision_id}", headers=ws.h)).json()
    act = next(o for o in shown["options"] if o["kind"] == "act")
    return await ws.c.post(
        "/decisions/answer",
        headers=ws.h,
        json={"decision_id": decision_id, "digest": shown["digest"], "key": act["key"]},
    )


async def test_every_surface_says_who_put_a_wait_back(monkeypatch: pytest.MonkeyPatch) -> None:
    """Measured by a check of task fe7fa7e7 on 2026-12-20: a person ended a
    wait, an agent put it back, and every surface said the person had set it
    and nothing else. The agent may (it could set the same one anew); who set
    it, when and why stay, and the agent is named beside."""
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        (first,) = await _waits(ws, succ)
        assert first["put_back"] is None
        await _ends_as_proposed(ws, dep)
        async with as_agent(ws.agent):
            got = await NOTE_TOOLS["restore_dependency"](token="", org_id="", dependency_id=dep)
            assert got["put_back"]["by_agent"] is True
            read = await get_task(token="", org_id="", task_id=succ)
            listed = await list_dependencies(token="", org_id="", task_id=succ)
            prop = await TOOLS["release_dependency_hold"](token="", org_id="", dependency_id=dep)
        (now,) = await _waits(ws, succ)
        back = now["put_back"]
        assert back["by_agent"] is True and back["by"] == first["set_by"]
        # Nothing of the setter's is touched.
        assert {**now, "put_back": None} == first

        held = (await c.get(f"/tasks/{succ}", headers=ws.h)).json()["held_back_by"]
        panel = (
            await c.get("/connections", headers=ws.h, params={"this_kind": "task", "this_id": succ})
        ).json()["items"]
        shown = (await c.get(f"/decisions/{prop['decision_id']}", headers=ws.h)).json()
        act = next(o for o in shown["options"] if o["kind"] == "act")["act"]
        said = [
            held[0]["put_back"],
            next(i for i in panel if i["handle"] == f"dep:{dep}")["wait"]["put_back"],
            act["fields"][0]["objects"][0]["wait"]["put_back"],
            read["held_back_by"][0]["put_back"],
            listed["items"][0]["put_back"],
        ]
        assert said == [back] * len(said)
        run = _terminal(c, ws, monkeypatch)
        assert f"put back by an agent ({back['by']}) on" in await run("show", succ)
        assert f"put back by an agent ({back['by']}) on" in await run("graph", succ)

        # The latest one is the one that counts: the person ends it and puts
        # it back, and the agent is named no more.
        assert (await c.delete(f"/dependencies/{dep}", headers=ws.h)).status_code == 204
        r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": dep})
        assert r.json()["put_back"]["by_agent"] is False


async def test_an_agent_that_puts_a_wait_back_does_what_setting_it_anew_does() -> None:
    """Why it is not refused: after a person ends a wait, the same agent sets
    the same one with ``add_dependency``, and a refusal of the one would only
    move the act to the other."""
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        await _ends_as_proposed(ws, await ws.fs(pred, succ))
        async with as_agent(ws.agent):
            made = await add_dependency(
                token="",
                org_id="",
                predecessor_id=pred,
                successor_id=succ,
                type=DependencyType.FS,
                reason="r",
            )
        (now,) = await _waits(ws, succ)
        assert (now["id"], now["holding"], now["set_by_agent"]) == (made["id"], True, True)


async def test_the_page_a_person_decides_from_names_the_wait_in_their_language() -> None:
    async with _client() as c:
        ws = await _ws(c)
        dep = await ws.fs(await ws.task("scrivere"), await ws.task("leggere"))
        user = str(decode_token(ws.token)["sub"])
        async with tenant_session(ws.org, user) as s:
            await s.execute(
                text("UPDATE users SET language = 'it' WHERE id = :u"), {"u": uuid.UUID(user)}
            )
        async with as_agent(ws.agent):
            prop = await TOOLS["release_dependency_hold"](token="", org_id="", dependency_id=dep)
        shown = (await c.get(f"/decisions/{prop['decision_id']}", headers=ws.h)).json()
        act = next(o for o in shown["options"] if o["kind"] == "act")["act"]
        assert act["fields"][0]["objects"][0]["label"] == (
            "\u00ableggere\u00bb aspetta che finisca \u00abscrivere\u00bb"
        )
