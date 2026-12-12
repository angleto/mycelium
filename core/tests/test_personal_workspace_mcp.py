"""The personal workspace over MCP (docs/adr/0101), through the real HTTP
transport and its bearer middleware.

On MCP the tenant is the credential's home workspace, so an account-wide
credential minted in a workspace that later becomes personal would read it
on every call if the door did not refuse it. A credential minted for the
personal workspace itself must keep working: it is the owner's connector.

Seen failing on 2026-12-06 with ``_admit_credential`` removed from
``tenant_session``: the account credential read the tag list.
"""

from __future__ import annotations

import json
import uuid

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.agent_token import WorkspaceBinding
from mycelium_core.services import agent_tokens
from mycelium_core.services.auth import set_workspace_personal, signup
from mycelium_mcp.server_http import make_mcp_app

_HEADERS = {
    "Content-Type": "application/json",
    "Accept": "application/json, text/event-stream",
}


async def _person() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Me",
        )
    return r.org_id, r.user_id


async def _mint(org: uuid.UUID, user: uuid.UUID, binding: WorkspaceBinding) -> str:
    async with tenant_session(str(org), str(user)) as s:
        m = await agent_tokens.mint(
            s, org_id=org, actor_id=user, name="t", workspace_binding=binding
        )
    return m.raw


async def _list_tags(c: AsyncClient, raw: str) -> object:
    """The tool's own answer, unwrapped from the SSE frame and the JSON-RPC
    result. The gateway reports a domain refusal as ``{"error": {...}}``
    inside a successful result, so the answer is what has to be read."""
    call = {
        "jsonrpc": "2.0",
        "id": 1,
        "method": "tools/call",
        "params": {"name": "execute_tool", "arguments": {"name": "list_tags", "arguments": {}}},
    }
    resp = await c.post("/", headers={**_HEADERS, "Authorization": f"Bearer {raw}"}, json=call)
    assert resp.status_code == 200, resp.text
    data = next(line for line in resp.text.splitlines() if line.startswith("data: "))
    result = json.loads(data.removeprefix("data: "))["result"]
    return json.loads(result["content"][0]["text"])


def _refusal(answer: object) -> str | None:
    if isinstance(answer, dict) and isinstance(answer.get("error"), dict):
        return str(answer["error"].get("code"))
    return None


async def test_an_account_credential_reads_nothing_of_a_personal_workspace_over_mcp() -> None:
    org, owner = await _person()
    account = await _mint(org, owner, WorkspaceBinding.account)
    confined = await _mint(org, owner, WorkspaceBinding.workspace)
    app = make_mcp_app()
    async with app.router.lifespan_context(app):
        async with AsyncClient(transport=StepUpTransport(app), base_url="http://mcp") as c:
            # An ordinary workspace: the account credential reads it.
            assert _refusal(await _list_tags(c, account)) is None

            async with admin_session() as s:
                await set_workspace_personal(s, user_id=owner, org_id=org, personal=True)

            assert _refusal(await _list_tags(c, account)) == "agent.personal_workspace"
            # The credential minted for this workspace still reads it.
            assert _refusal(await _list_tags(c, confined)) is None
