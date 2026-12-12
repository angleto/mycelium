"""Third adversarial verification of task f17b0650, on the REST surface:
what a client renewing its lease is told when the budget refuses the renewal.

Written by a verifier that is not an author of the change.
"""

from __future__ import annotations

import datetime as dt

from httpx import AsyncClient
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _cli_token,
    _owner,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import StepUpTransport

from mycelium_api.main import app


async def test_a_renewal_refused_by_the_budget_does_not_answer_with_a_future_deadline() -> None:
    """62a20098 returns the lease released, ``release_reason`` expired, with
    HTTP 200. A client that renews reads ``expires_at`` to know until when it
    holds the task: the answer must not be a success that carries a deadline
    still in the future for a possession that has ended."""
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        worker = (await c.post("/tasks/workers", headers=cli, json={"label": "w"})).json()["id"]
        tid = await _task(c, owner)
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post(
            "/tasks/budget",
            headers=owner,
            json={"task_id": tid, "tokens": None, "credits": None, "seconds": 600},
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker, "ttl_seconds": 300}
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/tasks/{tid}/leases/renew",
            headers=cli,
            json={"worker_id": worker, "ttl_seconds": 3600, "fence": r.json()["fence"]},
        )
        body = r.json()
        st = (await c.get("/tasks/escalations", headers=owner, params={"task_id": tid})).json()
        assert st["waiting"] is True, st
        if r.status_code == 200:
            expires = dt.datetime.fromisoformat(body["expires_at"])
            released = dt.datetime.fromisoformat(body["released_at"])
            assert expires <= released, (
                f"HTTP 200 to a refused renewal: expires_at {body['expires_at']} after "
                f"released_at {body['released_at']}, release_reason {body['release_reason']}"
            )
