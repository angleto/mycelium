"""REST and MCP answer an undeclared cost as unknown, never as 0 (task
dbd0d3df, docs/adr/0104). The CLI and the web read this same answer:
``cli/tests/test_unknown_spend_cli.py``, ``TaskEscalation.test.tsx``.

Observed failing on 062028bc, before the change, on 2026-12-24: all of them.
The unknown spend read ``0``, and the answer had no count of what was not
declared, no ``held`` and no ``budget_check``. The first version of the change
answered them already: planted there, a count of the credits that is the
tokens', a ``held`` always false and a check shown without the grant were each
seen by one of these.
"""

from __future__ import annotations

import json
import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from test_economic_sweep import _as_mcp  # type: ignore[import-not-found]
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    SHA,
    _cli_token,
    _into_station,
    _owner,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import as_agent

from mycelium_api.main import app
from mycelium_mcp import tools_tasks

_NONE = {"tokens": None, "credits": None, "seconds": None}


class _Spending:
    """One owner's task with a budget, and the agent whose possessions of it
    are ended in the checking station, each with its cost or with none."""

    def __init__(self, c: AsyncClient) -> None:
        self.c = c

    async def start(self, **budget: Any) -> None:
        self.owner = await _owner(self.c)
        self.states = await _station_workflow(self.c, self.owner)
        self.agent = await _cli_token(self.c, self.owner)
        self.task = await _task(self.c, self.owner)
        r = await self.c.post(
            "/tasks/budget", headers=self.owner, json={"task_id": self.task, **budget}
        )
        assert r.is_success, r.text
        named = {"label": "w", "model": "m", "provider": "p"}
        r = await self.c.post("/tasks/workers", headers=self.agent, json=named)
        self.worker = r.json()["id"]

    async def take(self) -> None:
        await _into_station(self.c, self.owner, self.states, self.task)
        r = await self.c.post(
            f"/tasks/{self.task}/leases", headers=self.agent, json={"worker_id": self.worker}
        )
        assert r.is_success, r.text

    async def spend(self, cost: dict[str, Any] | None) -> None:
        await self.take()
        extra: dict[str, Any] = {"report": {"sha": SHA, "cause": "implementation"}}
        if cost is not None:
            extra["cost"] = cost
        todo = self.states["todo"]["id"]
        r = await _to(self.c, self.agent, self.task, todo, worker_id=self.worker, **extra)
        assert r.is_success, r.text

    async def rest(self, person: dict[str, str]) -> dict[str, Any]:
        r = await self.c.get("/tasks/escalations", headers=person, params={"task_id": self.task})
        assert r.is_success, r.text
        return dict(r.json())

    async def mcp(self) -> dict[str, Any]:
        return dict(
            await tools_tasks.TOOLS["task_escalations"](
                token="", org_id=self.owner["X-Workspace-Id"], task_id=self.task
            )
        )

    async def answers(self) -> list[dict[str, Any]]:
        """What the owner reads over REST and what their agent reads over MCP."""
        async with as_agent(self.agent["Authorization"].removeprefix("Bearer ")):
            return [await self.rest(self.owner), await self.mcp()]


@pytest.mark.parametrize(
    ("costs", "tokens", "undeclared", "check"),
    [
        ([None], None, 1, "unknown"),
        ([{"tokens": 600}, None], 600, 1, "unknown"),
        ([{"tokens": 0}], 0, 0, "within"),
    ],
)
async def test_rest_and_mcp_say_what_is_known_of_the_spend(
    costs: list[dict[str, int] | None], tokens: int | None, undeclared: int, check: str
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = _Spending(c)
        await t.start(tokens=1000)
        for cost in costs:
            await t.spend(cost)
        # The person and their agent read the same.
        for answer in await t.answers():
            spent = answer["spent"]
            assert spent["tokens"] == tokens
            assert (spent["possessions"], spent["tokens_undeclared"]) == (len(costs), undeclared)
            assert spent["held"] is False
            assert answer["budget_check"]["tokens"] == check
            assert answer["budget_check"].get("credits") is None


async def test_rest_and_mcp_count_credits_apart_and_say_an_agent_holds_the_task() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = _Spending(c)
        await t.start(tokens=1000, credits="5")
        await t.spend({"tokens": 600})
        for answer in await t.answers():
            spent = answer["spent"]
            assert (spent["tokens"], spent.get("credits")) == (600, None)
            assert (spent["tokens_undeclared"], spent["credits_undeclared"]) == (0, 1)
            assert spent["held"] is False
            checks = answer["budget_check"]
            assert (checks["tokens"], checks["credits"]) == ("within", "unknown")
        await t.take()
        for answer in await t.answers():
            spent = answer["spent"]
            assert (spent["held"], spent["possessions"]) == (True, 1)
            # What the holder spends is still to declare, so 600 is a part.
            assert (spent["tokens"], spent["tokens_undeclared"]) == (600, 0)
            assert answer["budget_check"]["tokens"] == "unknown"


async def test_a_member_without_the_grant_reads_no_amount_and_no_check() -> None:
    """The amounts are the owner's (docs/adr/0109), and so is whether a limit
    on them exists, which an answered check would say. How many possessions
    declared nothing is every member's. A guest reads none of it."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        t = _Spending(c)
        await t.start(tokens=987654, credits="76.5432")
        await t.spend({"tokens": 424242})
        await t.spend(None)

        async def joined(role: str) -> tuple[str, dict[str, str]]:
            email = f"{uuid.uuid4().hex[:10]}@example.test"
            new = {"email": email, "password": "pw-strong-123", "workspace_name": "X"}
            person = (await c.post("/auth/signup", json=new)).json()
            r = await c.post(
                "/workspaces/me/members", headers=t.owner, json={"email": email, "role": role}
            )
            assert r.is_success, r.text
            return person["user_id"], {
                "Authorization": f"Bearer {person['token']}",
                "X-Workspace-Id": t.owner["X-Workspace-Id"],
                # Asked and not held: what they read follows the role they have.
                "X-Workspace-Role": "owner",
            }

        member_id, member = await joined("member")
        async with _as_mcp(member_id, t.owner["X-Workspace-Id"]):
            over_mcp = await t.mcp()
        for answer in (await t.rest(member), over_mcp):
            assert _NONE | answer["budget_check"] == _NONE
            assert _NONE | answer["budget"] == _NONE
            spent = answer["spent"]
            assert (spent.get("tokens"), spent.get("credits")) == (None, None)
            assert (spent["possessions"], spent["tokens_undeclared"]) == (2, 1)
            assert (spent["credits_undeclared"], spent["held"]) == (2, False)
            assert not any(n in json.dumps(answer) for n in ("987654", "76.5432", "424242"))
        _, guest = await joined("guest")
        r = await c.get("/tasks/escalations", headers=guest, params={"task_id": t.task})
        assert r.status_code == 403
        for answer in await t.answers():
            checks = answer["budget_check"]
            assert (checks["tokens"], checks["credits"]) == ("unknown", "unknown")
