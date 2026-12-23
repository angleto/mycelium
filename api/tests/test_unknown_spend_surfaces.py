"""REST and MCP answer an undeclared cost as unknown, never as 0 (task
dbd0d3df, docs/adr/0104). The CLI and the web read this same answer:
``cli/tests/test_unknown_spend_cli.py``, ``TaskEscalation.test.tsx``.

Observed failing on 062028bc on 2026-12-23: the unknown spend read ``0``, and
the answer had no ``budget_check``."""

from __future__ import annotations

from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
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
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        tid = await _task(c, owner)
        r = await c.post("/tasks/budget", headers=owner, json={"task_id": tid, "tokens": 1000})
        assert r.is_success, r.text
        worker = (
            await c.post(
                "/tasks/workers", headers=cli, json={"label": "w", "model": "m", "provider": "p"}
            )
        ).json()["id"]
        for cost in costs:
            await _into_station(c, owner, states, tid)
            r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
            assert r.is_success, r.text
            extra: dict[str, Any] = {"report": {"sha": SHA, "cause": "implementation"}}
            if cost is not None:
                extra["cost"] = cost
            r = await _to(c, cli, tid, states["todo"]["id"], worker_id=worker, **extra)
            assert r.is_success, r.text
        rest = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
    async with as_agent(cli["Authorization"].removeprefix("Bearer ")):
        mcp = await tools_tasks.TOOLS["task_escalations"](
            token="", org_id=owner["X-Workspace-Id"], task_id=tid
        )
    # The person and their agent read the same.
    for answer in (rest, mcp):
        spent = answer["spent"]
        assert spent["tokens"] == tokens
        assert (spent["possessions"], spent["tokens_undeclared"]) == (len(costs), undeclared)
        assert spent["held"] is False
        assert answer["budget_check"]["tokens"] == check
        assert answer["budget_check"].get("credits") is None
