"""No economic value reaches anyone but the owner, on any read (docs/adr/0109).

``core/tests/test_economic_shape.py`` holds the shape that is meant to make a
leak impossible to write; this measures what actually leaves. It seeds one
workspace with a distinctive value in every economic field a non-owner
could stumble on (a client's rates and IBAN, a project's budget, a task's
cost and credit budget, a time entry's rate, a budget, an executor's
credits, the autonomous credit cap, an invoice line's price), then calls
every GET route of the REST app and every read tool of the MCP server as
each of these, and looks for the values in the raw answer:

- a guest, and a member;
- the member the task is assigned to and accountable for, who logged time
  on it: the nearest thing this line has to a project owner who is not the
  workspace owner (there is no per-project role to give it);
- the owner acting as a member (no ``X-Workspace-Role`` asked), which is
  the "act as" lever: it must lower what the owner reads.

The owner is swept too, as the control: a sweep that cannot see a value
when it is allowed to proves nothing when it does not see it.

Observed failing first: against 2.6 before this change (8d8d3452) the
member and the guest read the client's rates and IBAN from ``GET /clients``,
the project budget from ``GET /projects``, the task cost from ``GET
/tasks``, the executor credits, the entry rate, the credit cap from
``GET /workspaces/me`` and the autonomous spend from ``GET
/garden/health``; a non-owner got 409 from a credit note on a draft and
404 on a random id.
"""

from __future__ import annotations

import asyncio
import inspect
import json
import re
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass, field
from typing import Any

import pytest
from fastapi.routing import APIRoute
from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_mcp import server as mcp_server
from mycelium_mcp.tool_scopes import TOOL_SCOPES

_PW = "pw-strong-123"

#: name -> the text it is looked for as. Distinctive enough that no id,
#: timestamp or count collides with them.
SENTINELS: dict[str, str] = {
    "client.hourly_rate": "7331.17",
    "client.agent_hourly_rate": "7332.19",
    "client.payment_iban": "IT60X0542811101000000123456",
    "project.budget": "7333.23",
    "task.monetary_cost": "7334.29",
    "budget.amount": "7335.31",
    "workspace.autonomous_daily_credit_cap": "7336.37",
    "executor.credit_budget": "7337.41",
    "executor.credit_rate_per_hour": "7338.43",
    "task.budget_credits": "7339.47",
    "task.budget_tokens": "733949",
    "invoice_line.unit_price": "7340.53",
}


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


@dataclass
class _Person:
    user_id: str
    headers: dict[str, str]


@dataclass
class _Seed:
    ws: str
    owner: _Person
    people: dict[str, _Person]
    ids: dict[str, str] = field(default_factory=dict)


async def _signup(c: AsyncClient) -> tuple[str, str, str, str]:
    email = _email()
    su = (await c.post("/auth/signup", json={"email": email, "password": _PW})).json()
    return email, su["token"], su["user_id"], su["workspace_id"]


async def _ok(r: Any) -> dict[str, Any]:
    assert r.status_code in (200, 201, 204), (r.request.url, r.text)
    return r.json() if r.content else {}


async def _seed(c: AsyncClient) -> _Seed:
    _, owner_token, owner_id, ws = await _signup(c)

    def hdr(token: str, role: str | None) -> dict[str, str]:
        h = {"Authorization": f"Bearer {token}", "X-Workspace-Id": ws}
        if role:
            h["X-Workspace-Role"] = role
        return h

    owner = _Person(owner_id, hdr(owner_token, "owner"))
    people: dict[str, _Person] = {}
    for name, role in (("guest", "guest"), ("member", "member"), ("accountable", "member")):
        email, token, uid, _ = await _signup(c)
        await _ok(
            await c.post(
                "/workspaces/me/members", headers=owner.headers, json={"email": email, "role": role}
            )
        )
        # Every one of them asks for owner: the server clamps to the membership.
        people[name] = _Person(uid, hdr(token, "owner"))
    people["owner_as_member"] = _Person(owner_id, hdr(owner_token, None))
    seed = _Seed(ws=ws, owner=owner, people=people)
    h = owner.headers
    S = SENTINELS

    client = await _ok(
        await c.post(
            "/clients",
            headers=h,
            json={
                "name": "Client SpA",
                "legal_name": "Client SpA",
                "country_code": "IT",
                "vat_number": "09876543210",
                "sdi_code": "ABCDEFG",
                "address": "Via Milano 2",
                "postal_code": "20100",
                "city": "Milano",
                "hourly_rate": S["client.hourly_rate"],
                "agent_hourly_rate": S["client.agent_hourly_rate"],
                "payment_iban": S["client.payment_iban"],
            },
        )
    )
    seed.ids["client"] = client["id"]
    project = await _ok(
        await c.post(
            "/projects",
            headers=h,
            json={"name": "Site", "client_tag_id": client["id"], "budget": S["project.budget"]},
        )
    )
    seed.ids["project"] = project["id"]
    acc = people["accountable"]
    task = await _ok(
        await c.post(
            "/tasks",
            headers=h,
            json={
                "title": "shared work",
                "project_tag_id": project["id"],
                "monetary_cost": S["task.monetary_cost"],
                "owner_id": acc.user_id,
                "assignee_id": acc.user_id,
            },
        )
    )
    seed.ids["task"] = task["id"]
    await _ok(
        await c.post(
            "/tasks/budget",
            headers=h,
            json={
                "task_id": task["id"],
                "credits": S["task.budget_credits"],
                "tokens": int(S["task.budget_tokens"]),
            },
        )
    )
    for who, hour in ((owner, 9), (acc, 11), (people["member"], 13)):
        entry = await _ok(
            await c.post(
                "/time/entries",
                headers=who.headers,
                json={
                    "task_id": task["id"],
                    "started_at": f"2026-11-02T{hour:02d}:00:00+00:00",
                    "ended_at": f"2026-11-02T{hour:02d}:30:00+00:00",
                },
            )
        )
        seed.ids.setdefault("entry", entry["id"])
    budget = await _ok(
        await c.post(
            "/budgets",
            headers=h,
            json={
                "name": "Q4",
                "period_kind": "custom",
                "period_start": "2026-10-01",
                "period_end": "2026-12-31",
                "amount": S["budget.amount"],
            },
        )
    )
    seed.ids["budget"] = budget["id"]
    executor = await _ok(
        await c.post(
            "/executors",
            headers=h,
            json={
                "name": "bot",
                "kind": "llm_agent",
                "credit_budget": S["executor.credit_budget"],
                "credit_rate_per_hour": S["executor.credit_rate_per_hour"],
            },
        )
    )
    seed.ids["executor"] = executor["id"]
    ws_me = (await c.get("/workspaces/me", headers=h)).json()
    await _ok(
        await c.patch(
            "/workspaces/me/settings",
            headers=h,
            json={
                "expected_version": ws_me["version"],
                "estimate_presets": ws_me["settings"]["estimate_presets"],
                "autonomous_daily_credit_cap": float(S["workspace.autonomous_daily_credit_cap"]),
            },
        )
    )
    issuer = await _ok(
        await c.post(
            "/issuer-profiles",
            headers=h,
            json={
                "label": "Ditta",
                "legal_name": "Acme Srl",
                "vat_number": "01234567890",
                "address": "Via Roma 1",
                "postal_code": "00100",
                "city": "Roma",
            },
        )
    )
    seed.ids["issuer"] = issuer["id"]
    inv = await _ok(await c.post("/invoices", headers=h, json={"client_tag_id": client["id"]}))
    seed.ids["invoice"] = inv["id"]
    line = await _ok(
        await c.post(
            f"/invoices/{inv['id']}/lines",
            headers=h,
            json={
                "expected_version": inv["version"],
                "description": "work",
                "unit_price": S["invoice_line.unit_price"],
                "quantity": "1",
            },
        )
    )
    seed.ids["line"] = str(line.get("id") or (line.get("line") or {}).get("id") or uuid.uuid4())
    return seed


#: Path and query parameter name -> the seeded id it takes.
def _param_ids(seed: _Seed) -> dict[str, str]:
    i = seed.ids
    return {
        "task_id": i["task"],
        "invoice_id": i["invoice"],
        "issuer_profile_id": i["issuer"],
        "profile_id": i["issuer"],
        "budget_id": i["budget"],
        "entry_id": i["entry"],
        "line_id": i["line"],
        "executor_id": i["executor"],
        "tag_id": i["project"],
        "client_id": i["client"],
        "client_tag_id": i["client"],
        "project_id": i["project"],
        "project_tag_id": i["project"],
        "user_id": seed.owner.user_id,
    }


def _leaks(text: str) -> list[str]:
    return [name for name, v in SENTINELS.items() if v in text]


async def _sweep_rest(
    c: AsyncClient, seed: _Seed, person: _Person
) -> tuple[dict[str, list[str]], int]:
    ids = _param_ids(seed)
    seen: dict[str, list[str]] = {}
    called = 0
    for route in app.routes:
        if not isinstance(route, APIRoute) or "GET" not in route.methods:
            continue
        path = re.sub(
            r"{(\w+)(:\w+)?}",
            lambda m: ids.get(m.group(1), str(uuid.uuid4())),
            route.path,
        )
        query = {p.name: ids[p.name] for p in route.dependant.query_params if p.name in ids}
        try:
            r = await asyncio.wait_for(c.get(path, headers=person.headers, params=query), 15)
        except TimeoutError:
            continue
        called += 1
        assert r.status_code < 500, (route.path, r.status_code, r.text[:300])
        hits = _leaks(r.text)
        if hits:
            seen[route.path] = hits
    return seen, called


def _read_tools() -> list[Any]:
    out = []
    for tool in mcp_server.mcp._tool_manager.list_tools():
        scope = TOOL_SCOPES.get(tool.name)
        keys = (
            scope if isinstance(scope, frozenset) else {scope} if isinstance(scope, str) else set()
        )
        if keys and all(k.endswith(":read") for k in keys):
            out.append(tool)
    return out


@asynccontextmanager
async def _as_mcp(user_id: str, ws: str) -> AsyncIterator[None]:
    tok = mcp_server._PRINCIPAL.set((uuid.UUID(user_id), uuid.UUID(ws), None))
    try:
        yield
    finally:
        mcp_server._PRINCIPAL.reset(tok)


def _tool_args(fn: Any, seed: _Seed) -> dict[str, Any] | None:
    """The tool's required arguments from the seed, or None when one of them
    cannot be filled (the tool is then not callable without a guess)."""
    ids = _param_ids(seed) | {"comment_id": str(uuid.uuid4()), "note_id": str(uuid.uuid4())}
    args: dict[str, Any] = {"token": "", "org_id": seed.ws}
    for name, p in inspect.signature(fn).parameters.items():
        if name in args or p.default is not inspect.Parameter.empty:
            if name in ids and name not in args:
                args[name] = ids[name]
            continue
        if name in ids:
            args[name] = ids[name]
        elif name.endswith("_id"):
            args[name] = str(uuid.uuid4())
        else:
            return None
    return args


async def _sweep_mcp(seed: _Seed, person: _Person) -> tuple[dict[str, list[str]], int]:
    seen: dict[str, list[str]] = {}
    called = 0
    async with _as_mcp(person.user_id, seed.ws):
        for tool in _read_tools():
            args = _tool_args(tool.fn, seed)
            if args is None:
                continue
            try:
                out = await asyncio.wait_for(tool.fn(**args), 15)
            except TimeoutError:
                continue
            except Exception as exc:  # a refusal or a not-found is an answer too
                out = {"error": str(exc), "params": getattr(exc, "params", None)}
            called += 1
            hits = _leaks(json.dumps(out, default=str))
            if hits:
                seen[tool.name] = hits
    return seen, called


@pytest.fixture
async def http() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=StepUpTransport(app), base_url="http://t") as c:
        yield c


async def test_no_economic_value_reaches_a_non_owner_on_any_read(http: AsyncClient) -> None:
    seed = await _seed(http)

    # The control: the owner sees every value somewhere, so a clean sweep
    # below means the values were withheld, not that the sweep was blind.
    owner_rest, rest_calls = await _sweep_rest(http, seed, seed.owner)
    owner_mcp, mcp_calls = await _sweep_mcp(seed, seed.owner)
    seen_by_owner = {n for hits in (*owner_rest.values(), *owner_mcp.values()) for n in hits}
    assert seen_by_owner == set(SENTINELS), set(SENTINELS) - seen_by_owner
    assert rest_calls > 150
    assert mcp_calls > 50

    leaks: dict[str, dict[str, list[str]]] = {}
    for who, person in seed.people.items():
        rest, _ = await _sweep_rest(http, seed, person)
        # MCP has no "act as": an agent acts with its person's membership, so
        # the owner's agent is the owner there (docs/adr/0109).
        tools = {} if who == "owner_as_member" else (await _sweep_mcp(seed, person))[0]
        for k, v in {**rest, **{f"mcp:{t}": h for t, h in tools.items()}}.items():
            leaks.setdefault(who, {})[k] = v
    assert leaks == {}
