"""A task nobody can take says why, from its creation on (task 34b9f3e4).

Measured on 23 December 2026: 166 of a project's 402 open tasks had no
contract, so ``task_pull`` handed none of them out and ``task_lease_acquire``
refused each with ``task.contract_missing``; the create that made them, the
lists that showed them and the text a session starts with said nothing of it.

Seen failing on 21a98664 before the change: the create refused ``contract`` as
an argument it does not take, and no row had ``not_takeable``.

The last test is the one that keeps the reasons honest: a queue emptied by
``task_pull`` handed out exactly the tasks whose row gave no reason.
"""

from __future__ import annotations

import asyncio
import json
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import _Bridge  # type: ignore[import-not-found]
from tests_helpers import stdio_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli import ui
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_core.services.takeable import NotTakeable
from mycelium_mcp.gateway import execute_tool
from mycelium_mcp.worker_arg import _WORKER

DONE_MEANS = {
    "assertions": [{"number": 1, "kind": "judgment", "statement": "The note is in the index."}]
}


class _Agent:
    """A model in a person's workspace, on MCP and on REST."""

    def __init__(self, c: AsyncClient, person: dict[str, str], raw: str, states: dict[str, str]):
        self.c = c
        self.person = person
        self.raw = raw
        self.states = states
        self.worker = ""

    @property
    def h(self) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {self.raw}",
            "X-Workspace-Id": self.person["X-Workspace-Id"],
            "X-Mycelium-Worker": self.worker,
        }

    async def rest_create(self, **body: Any) -> dict[str, Any]:
        r = await self.c.post("/tasks", headers=self.h, json=body)
        assert r.status_code == 200, r.text
        made: dict[str, Any] = r.json()
        return made

    async def mcp(self, tool: str, **arguments: Any) -> dict[str, Any]:
        got: dict[str, Any] = await execute_tool(tool, arguments)
        assert "error" not in got, got
        return got

    async def pull(self) -> str | None:
        """The title of the task the queue hands out, or None when it is empty."""
        got = await execute_tool(
            "task_pull",
            {
                "state_id": self.states["todo"],
                "worker_id": str(_WORKER.get()),
                "include_context": False,
            },
        )
        if "error" in got:
            assert got["error"]["code"] == "task.lease.queue_empty", got
            return None
        return str(got["task"]["title"])


@asynccontextmanager
async def _an_agent() -> AsyncIterator[_Agent]:
    """Not a fixture: what ``stdio_agent`` publishes lasts for the task that
    called it, and a fixture's may be another."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "QUEUE",
            },
        )
        assert r.status_code == 200, r.text
        su = r.json()
        person = {"Authorization": f"Bearer {su['token']}", "X-Workspace-Id": su["workspace_id"]}
        owner = {**person, "X-Workspace-Role": "owner"}
        [wf] = [w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"]]
        states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
        raw = await stdio_agent(su["token"], su["workspace_id"])
        made = _Agent(c, person, raw, {s["name"]: s["id"] for s in states})
        r = await c.post(
            "/tasks/workers",
            headers={k: v for k, v in made.h.items() if k != "X-Mycelium-Worker"},
            json={"label": "rest"},
        )
        assert r.status_code == 200, r.text
        made.worker = r.json()["id"]
        yield made


async def test_a_create_with_a_contract_is_ready_and_one_without_says_what_is_missing() -> None:
    async with _an_agent() as agent:
        with_it = await agent.mcp("create_task", title="mcp, with", contract=DONE_MEANS)
        without = await agent.mcp("create_task", title="mcp, without")
        assert "not_takeable" not in with_it
        assert without["not_takeable"] == ["contract_missing"]

        with_it = await agent.rest_create(title="rest, with", contract=DONE_MEANS)
        without = await agent.rest_create(title="rest, without")
        assert with_it["not_takeable"] == []
        assert without["not_takeable"] == ["contract_missing"]

        # What the answers say is what the take does.
        refused = await execute_tool(
            "task_lease_acquire", {"task_id": without["id"], "worker_id": str(_WORKER.get())}
        )
        assert refused["error"]["code"] == "task.contract_missing", refused
        assert {await agent.pull(), await agent.pull()} == {"mcp, with", "rest, with"}
        assert await agent.pull() is None

        # The contract is the one written, by the agent that created the task.
        r = await agent.c.get("/tasks/contract", headers=agent.h, params={"task_id": with_it["id"]})
        assert [a["statement"] for a in r.json()["contract"]["assertions"]] == [
            "The note is in the index."
        ]


async def test_a_person_s_task_is_taken_on_its_prose() -> None:
    async with _an_agent() as agent:
        r = await agent.c.post("/tasks", headers=agent.person, json={"title": "from a person"})
        assert r.json()["not_takeable"] == []
        assert await agent.pull() == "from a person"


async def test_a_task_an_agent_makes_of_a_note_says_it_too() -> None:
    async with _an_agent() as agent:

        async def note(title: str) -> str:
            r = await agent.c.post(
                "/notes", headers=agent.h, json={"kind": "text", "title": title, "text": "t"}
            )
            assert r.status_code == 200, r.text
            return str(r.json()["id"])

        derived = await agent.c.post(
            f"/notes/{await note('a')}/derive-task", headers=agent.h, json={"title": "derived"}
        )
        promoted = await agent.c.post(
            f"/notes/{await note('b')}/promote", headers=agent.h, json={"title": "promoted"}
        )
        for r in (derived, promoted):
            assert r.status_code == 200, r.text
            assert r.json()["not_takeable"] == ["contract_missing"]
        by_mcp = await agent.mcp("derive_task_from_note", note_id=await note("c"), title="mcp")
        assert by_mcp["not_takeable"] == ["contract_missing"]
        by_mcp = await agent.mcp("promote_note_to_task", note_id=await note("d"))
        assert by_mcp["not_takeable"] == ["contract_missing"]
        assert await agent.pull() is None


async def test_the_contract_is_part_of_what_a_key_names() -> None:
    async with _an_agent() as agent:

        async def create(contract: dict[str, Any]) -> httpx.Response:
            return await agent.c.post(
                "/tasks",
                headers={**agent.h, "Idempotency-Key": "k-1"},
                json={"title": "once", "contract": contract},
            )

        first, again = await create(DONE_MEANS), await create(DONE_MEANS)
        assert first.status_code == again.status_code == 200, again.text
        assert first.json()["id"] == again.json()["id"]
        history = await agent.c.get(
            "/tasks/contract-history", headers=agent.h, params={"task_id": first.json()["id"]}
        )
        assert len(history.json()["revisions"]) == 1
        other = await create(
            {"assertions": [{**DONE_MEANS["assertions"][0], "statement": "Other."}]}
        )
        assert other.status_code == 422, other.text


async def test_a_contract_that_is_not_one_makes_no_task() -> None:
    async with _an_agent() as agent:
        no_command = {
            "assertions": [{"number": 1, "kind": "command", "statement": "The tests pass."}]
        }
        r = await agent.c.post(
            "/tasks", headers=agent.h, json={"title": "no command", "contract": no_command}
        )
        by_mcp = await execute_tool("create_task", {"title": "no command", "contract": no_command})
        written = await agent.c.post(
            "/tasks/contract",
            headers=agent.h,
            json={"task_id": (await agent.rest_create(title="other"))["id"], **no_command},
        )
        assert r.status_code == written.status_code == 400, r.text
        assert (r.json()["code"], by_mcp["error"]["code"]) == (written.json()["code"],) * 2
        titles = {t["title"] for t in (await agent.c.get("/tasks", headers=agent.h)).json()}
        assert titles == {"other"}


async def _one_of_each(agent: _Agent) -> dict[str, list[str]]:
    """A task for each reason, one for two of them and two for none; titles
    and the reasons each must give."""
    ready = {"contract": DONE_MEANS}
    first = await agent.rest_create(title="nothing in the way", **ready)
    held = await agent.rest_create(title="held", **ready)
    asked = await agent.rest_create(title="asks a person", **ready)
    waits = await agent.rest_create(title="waits for a task", **ready)
    both = await agent.rest_create(title="waits and has no contract")
    await agent.rest_create(title="no contract")
    against = await agent.rest_create(title="decided against", **ready)
    done = await agent.rest_create(title="over", **ready)
    r = await agent.c.post(
        "/tasks", headers=agent.person, json={"title": "a person's, no contract"}
    )
    assert r.status_code == 200, r.text

    worker = (await agent.c.post("/tasks/workers", headers=agent.person, json={})).json()["id"]
    r = await agent.c.post(
        f"/tasks/{held['id']}/leases", headers=agent.person, json={"worker_id": worker}
    )
    assert r.status_code == 200, r.text
    await agent.mcp(
        "escalate_task",
        task_id=asked["id"],
        reason="spec",
        request={
            "context": "It reads two ways.",
            "question": "Which one?",
            "options": [
                {"label": "This", "consequence": "One file."},
                {"label": "That", "consequence": "Two files."},
            ],
            "recommended": "This",
            "recommendation": "It is the smaller one.",
        },
    )
    r = await agent.c.post(
        "/tasks/decisions",
        headers=agent.person,
        json={"kind": "wontfix", "task_ids": [against["id"]], "reason": "Nobody needs it."},
    )
    assert r.status_code == 200, r.text
    for successor in (waits, both):
        r = await agent.c.post(
            "/dependencies",
            headers=agent.person,
            json={
                "predecessor_id": first["id"],
                "successor_id": successor["id"],
                "type": "FS",
                "reason": "it reads what the first writes",
            },
        )
        assert r.status_code == 200, r.text
    for version, state in ((done["version"], "in_progress"), (None, "done")):
        r = await agent.c.post(
            f"/tasks/{done['id']}/state",
            headers=agent.person,
            json={
                "state_id": agent.states[state],
                "expected_version": version or r.json()["version"],
            },
        )
        assert r.status_code == 200, r.text
    return {
        "nothing in the way": [],
        "held": ["held"],
        "asks a person": ["waiting_for_person"],
        "decided against": ["decided_against"],
        "waits for a task": ["waiting_for_task"],
        "waits and has no contract": ["waiting_for_task", "contract_missing"],
        "no contract": ["contract_missing"],
        "over": [],
        "a person's, no contract": [],
    }


async def test_a_list_says_why_each_task_is_not_taken_and_the_queue_agrees(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _an_agent() as agent:
        expected = await _one_of_each(agent)

        rest = (await agent.c.get("/tasks", headers=agent.h)).json()
        assert {t["title"]: t["not_takeable"] for t in rest} == expected
        mcp = (await agent.mcp("list_tasks"))["items"]
        assert {t["title"]: t.get("not_takeable", []) for t in mcp} == expected
        for t in rest:
            one = (await agent.c.get(f"/tasks/{t['id']}", headers=agent.h)).json()
            assert one["not_takeable"] == t["not_takeable"]
            read = await agent.mcp("get_task", task_id=t["id"])
            assert read.get("not_takeable", []) == t["not_takeable"]

        # The tasks of one reason, on the three surfaces.
        for reason in NotTakeable:
            titles = {title for title, why in expected.items() if reason in why}
            r = await agent.c.get("/tasks", headers=agent.h, params={"not_takeable": reason})
            assert {t["title"] for t in r.json()} == titles
            got = await agent.mcp("list_tasks", not_takeable=reason)
            assert {t["title"] for t in got["items"]} == titles
            assert await agent.mcp("count_tasks", not_takeable=reason) == {"total": len(titles)}
        shown = await _cli(agent, monkeypatch, "list", "--not-takeable", "contract_missing")
        assert {t["title"]: t["not_takeable"] for t in shown} == {
            t: why for t, why in expected.items() if "contract_missing" in why
        }

        # One rule: what the queue hands out is what the rows called free.
        handed = set()
        while (title := await agent.pull()) is not None:
            handed.add(title)
        assert handed == {t for t, why in expected.items() if not why and t != "over"}


def test_the_cli_knows_the_reasons_of_the_server() -> None:
    known = [reason.value for reason in tasks_cmd._NotTakeable]
    assert known == [reason.value for reason in NotTakeable]
    assert set(tasks_cmd._WHY_NOT_TAKEN) == set(known)


async def test_a_reason_the_list_does_not_know_is_refused() -> None:
    async with _an_agent() as agent:
        r = await agent.c.get("/tasks", headers=agent.h, params={"not_takeable": "tired"})
        assert r.status_code == 422, r.text
        got = await execute_tool("list_tasks", {"not_takeable": "tired"})
        assert "error" in got and "contract_missing" in json.dumps(got), got


async def _cli(agent: _Agent, monkeypatch: pytest.MonkeyPatch, *args: str) -> list[dict[str, Any]]:
    """What ``mycelium task`` answers in JSON, acting as the agent."""
    loop = asyncio.get_running_loop()

    def client(**_: Any) -> httpx.Client:
        return httpx.Client(transport=_Bridge(loop, agent.c), base_url="http://t", headers=agent.h)

    monkeypatch.setattr(tasks_cmd, "client", client)
    ui.set_json_mode(True)
    try:
        result = await asyncio.to_thread(CliRunner().invoke, tasks_cmd.app, list(args))
    finally:
        ui.set_json_mode(False)
    assert result.exit_code == 0, result.output
    shown: list[dict[str, Any]] = json.loads(result.output)
    return shown
