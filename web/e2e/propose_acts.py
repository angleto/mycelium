"""Proposes acts as a model would, for the browser tests of what a person
is asked (``decisions.spec.ts``).

An act is proposed over MCP only, a server the browser tests do not run, so
this calls the service that tool calls, on the database the API under test
serves. Reads one JSON object on stdin, ``{org, user, session, acts:
[{operation, params}]}``, and prints the ids of the requests as JSON.
"""

from __future__ import annotations

import asyncio
import json
import sys
import uuid
from typing import Any

from mycelium_core import operations as ops
from mycelium_core.db import tenant_session
from mycelium_core.services import agent_workers, decision_requests


async def propose(asked: dict[str, Any]) -> list[str]:
    org, user = uuid.UUID(asked["org"]), uuid.UUID(asked["user"])
    agent = {"actor_kind": "mcp_token", "actor_subject_id": str(uuid.uuid4())}
    ops.load_all()
    async with tenant_session(str(org), str(user), **agent) as s:
        worker = await agent_workers.open_worker(
            s, org_id=org, actor_id=user, label=asked["session"]
        )
        opened = worker.id
    ids = []
    for act in asked["acts"]:
        op = ops.get(act["operation"])
        async with tenant_session(str(org), str(user), worker_id=opened, **agent) as s:
            row = await decision_requests.propose_act(
                s,
                org_id=org,
                actor_id=user,
                operation=op.id,
                params=op.parse(act["params"]),
            )
            ids.append(str(row.id))
    return ids


if __name__ == "__main__":
    print(json.dumps(asyncio.run(propose(json.load(sys.stdin)))))
