"""An economic value is the owner's to write too (docs/adr/0109, D5 closed).

``test_economic_sweep.py`` shows a non-owner never reads an economic value;
this shows it never writes one. The candidates are not listed by hand: every
REST route whose request body carries a name of
``economics.ECONOMIC_INPUTS`` and every MCP tool whose signature does are
found from the app and the registry, so a new door is swept the day it
opens. Each is called by a guest, a member, the member accountable for the
task and the owner acting as a member, with the economic field present, and
must answer 403 with the same body whether its target exists or not. After
all of them the owner reads every seeded value back unchanged.

Also pinned: a member's write that leaves the economic fields out is not
refused (a member edits a task's title, a project's colour); a field present
with the value already stored is a write, because accepting the same value
and refusing another would let a non-owner find the value by trying; and no
CLI command takes an economic input (the CLI writes through REST anyway).

Observed failing first, on f43b0a1a (the read rule only): a member's
``PATCH /tasks/{id}`` with ``monetary_cost`` returned 200 and overwrote the
owner's cost, ``POST /tasks`` took a cost and a ``budget_id``, and
``POST /tasks/budget`` took credits from a member.
"""

from __future__ import annotations

import inspect
import re
import uuid
from pathlib import Path
from typing import Any

import pytest
from fastapi.routing import APIRoute
from httpx import AsyncClient
from test_economic_sweep import (  # type: ignore[import-not-found]
    SENTINELS,
    _as_mcp,
    _param_ids,
    _Person,
    _Seed,
    _seed,
    _sweep_mcp,
    _sweep_rest,
    http,  # noqa: F401  (a fixture)
)

from mycelium_api.main import app
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.services.economics import ECONOMIC_INPUTS
from mycelium_mcp import server as mcp_server

ROOT = Path(__file__).resolve().parents[2]
INPUT_NAMES = frozenset().union(*ECONOMIC_INPUTS.values())

#: The refusals a non-owner may get: the economic one, or, on a route whose
#: whole action is the owner's (creating a client, editing a project), the
#: role one that comes first. Either depends on the request only.
REFUSALS = {"economics.owner_only", "rbac.role_insufficient"}

#: A value for each economic input, unlike any seeded one.
_WRITE_VALUE: dict[str, Any] = {
    "monetary_cost": "1.11",
    "budget_id": None,  # filled with the seeded budget
    "budget": "1.11",
    "hourly_rate": "1.11",
    "agent_hourly_rate": "1.11",
    "payment_iban": "DE89370400440532013000",
    "credit_budget": "1.11",
    "credit_rate_per_hour": "1.11",
    "credits": "1.11",
    "tokens": 111,
}


def _resolve(schema: dict[str, Any], comps: dict[str, Any]) -> dict[str, Any]:
    while "$ref" in schema:
        schema = comps[schema["$ref"].split("/")[-1]]
    if "anyOf" in schema:
        options = [s for s in schema["anyOf"] if s.get("type") != "null"]
        return _resolve(options[0], comps) if options else {"type": "null"}
    return schema


def _sample(schema: dict[str, Any], comps: dict[str, Any], seed_ids: dict[str, str]) -> Any:
    s = _resolve(schema, comps)
    if "enum" in s:
        return s["enum"][0]
    t = s.get("type")
    if t == "string":
        fmt = s.get("format")
        if fmt == "uuid":
            return str(uuid.uuid4())
        if fmt == "date":
            return "2026-11-02"
        if fmt == "date-time":
            return "2026-11-02T09:00:00+00:00"
        return "x" * max(1, int(s.get("minLength", 1)))
    if t == "integer":
        return max(1, int(s.get("minimum", 1)))
    if t == "number":
        return 1
    if t == "boolean":
        return False
    if t == "array":
        return []
    if t == "object":
        return _body(s, comps, seed_ids, economic=False)
    return None


def _body(
    schema: dict[str, Any], comps: dict[str, Any], seed_ids: dict[str, str], *, economic: bool
) -> dict[str, Any]:
    s = _resolve(schema, comps)
    props = s.get("properties") or {}
    body = {
        name: seed_ids.get(name) or _sample(props[name], comps, seed_ids)
        for name in s.get("required", [])
    }
    if economic:
        for name in INPUT_NAMES & props.keys():
            body[name] = _WRITE_VALUE[name] or seed_ids["budget_id"]
    return body


def _economic_write_routes() -> list[tuple[APIRoute, str, dict[str, Any]]]:
    doc = app.openapi()
    comps = doc["components"]["schemas"]
    out = []
    for route in app.routes:
        if not isinstance(route, APIRoute):
            continue
        for method in sorted(route.methods & {"POST", "PATCH", "PUT"}):
            op = doc["paths"].get(route.path, {}).get(method.lower(), {})
            schema = (
                op.get("requestBody", {})
                .get("content", {})
                .get("application/json", {})
                .get("schema")
            )
            if schema is None:
                continue
            props = _resolve(schema, comps).get("properties") or {}
            if INPUT_NAMES & props.keys():
                out.append((route, method, schema))
    return out


def _without_id(r: Any) -> tuple[int, dict[str, Any]]:
    body = r.json() if r.content else {}
    return r.status_code, {k: v for k, v in body.items() if k != "correlation_id"}


async def _try_rest_writes(c: AsyncClient, seed: _Seed, person: _Person) -> list[str]:
    """Every economic write route as ``person``; what did not refuse."""
    comps = app.openapi()["components"]["schemas"]
    ids = _param_ids(seed) | {"budget_id": seed.ids["budget"], "rev_id": str(uuid.uuid4())}
    wrong = []
    for route, method, schema in _economic_write_routes():
        answers = []
        seeded = re.sub(
            r"{(\w+)(:\w+)?}", lambda m: ids.get(m.group(1), str(uuid.uuid4())), route.path
        )
        missing = re.sub(r"{(\w+)(:\w+)?}", lambda _m: str(uuid.uuid4()), route.path)
        for path in (seeded, missing):
            body = _body(schema, comps, ids, economic=True)
            r = await c.request(method, path, headers=person.headers, json=body)
            answers.append(_without_id(r))
        (status, body), other = answers
        if status != 403 or body.get("code") not in REFUSALS or other != answers[0]:
            wrong.append(f"{method} {route.path}: {answers}")
    return wrong


def _economic_tools() -> list[Any]:
    return [
        t
        for t in mcp_server.mcp._tool_manager.list_tools()
        if INPUT_NAMES & set(inspect.signature(t.fn).parameters)
        and t.name not in _NOT_ECONOMIC_TOOLS
    ]


#: Tools whose parameter only shares a name with an economic input:
#: ``budget`` there is how many steps a graph traversal may take.
_NOT_ECONOMIC_TOOLS = frozenset({"graph_focus_context", "graph_walk"})


async def _try_mcp_writes(seed: _Seed, person: _Person) -> list[str]:
    ids = _param_ids(seed) | {"budget_id": seed.ids["budget"]}
    wrong = []
    async with _as_mcp(person.user_id, seed.ws):
        for tool in _economic_tools():
            args: dict[str, Any] = {"token": "", "org_id": seed.ws}
            for name, p in inspect.signature(tool.fn).parameters.items():
                if name in args:
                    continue
                if name in INPUT_NAMES:
                    v = _WRITE_VALUE[name] or ids["budget_id"]
                    args[name] = float(v) if p.annotation in ("float | None", "float") else v
                elif name in ids:
                    args[name] = ids[name]
                elif p.default is inspect.Parameter.empty:
                    args[name] = (
                        str(uuid.uuid4())
                        if name.endswith("_id")
                        else 1
                        if "int" in str(p.annotation)
                        else "x"
                    )
            try:
                await tool.fn(**args)
            except ForbiddenError as exc:
                if exc.code not in (
                    MessageCode.ECONOMICS_OWNER_ONLY,
                    MessageCode.RBAC_ROLE_INSUFFICIENT,
                ):
                    wrong.append(f"{tool.name}: {exc.code}")
                continue
            except Exception as exc:
                wrong.append(f"{tool.name}: {type(exc).__name__} {exc}")
                continue
            wrong.append(f"{tool.name}: accepted")
    return wrong


async def test_no_economic_value_is_written_by_a_non_owner(http: AsyncClient) -> None:  # noqa: F811
    seed = await _seed(http)
    assert len(_economic_write_routes()) >= 10
    assert {t.name for t in _economic_tools()} >= {
        "create_task",
        "update_task",
        "set_task_budget",
    }

    wrong: dict[str, list[str]] = {}
    for who, person in seed.people.items():
        hits = await _try_rest_writes(http, seed, person)
        if who != "owner_as_member":  # MCP has no act-as (docs/adr/0109)
            hits += await _try_mcp_writes(seed, person)
        if hits:
            wrong[who] = hits
    assert wrong == {}

    # Nothing was overwritten: the owner still reads every seeded value.
    rest, _ = await _sweep_rest(http, seed, seed.owner)
    tools, _ = await _sweep_mcp(seed, seed.owner)
    seen = {n for hits in (*rest.values(), *tools.values()) for n in hits}
    assert seen == set(SENTINELS), set(SENTINELS) - seen


async def test_a_member_writes_the_rest_of_a_task_and_not_its_cost(
    http: AsyncClient,  # noqa: F811
) -> None:
    seed = await _seed(http)
    m = seed.people["accountable"]
    task = f"/tasks/{seed.ids['task']}"
    version = (await http.get(task, headers=seed.owner.headers)).json()["version"]

    # The cost absent: an ordinary edit, not refused.
    ok = await http.patch(
        task, headers=m.headers, json={"expected_version": version, "title": "renamed"}
    )
    assert ok.status_code == 200, ok.text
    version = ok.json()["version"]

    # The cost present, even with the value already stored, is a write.
    for cost in (SENTINELS["task.monetary_cost"], "2.22", None):
        r = await http.patch(
            task,
            headers=m.headers,
            json={"expected_version": version, "title": "again", "monetary_cost": cost},
        )
        assert r.status_code == 403, (cost, r.text)
        assert r.json()["code"] == "economics.owner_only"
    owners = (await http.get(task, headers=seed.owner.headers)).json()
    assert owners["title"] == "renamed"
    assert owners["monetary_cost"] == SENTINELS["task.monetary_cost"]

    # Restoring everything restores, for a member, everything else.
    revs = (await http.get(f"{task}/revisions", headers=m.headers)).json()
    oldest = revs[-1]["id"]
    restored = await http.post(
        f"{task}/revisions/{oldest}/restore",
        headers=m.headers,
        json={"expected_version": owners["version"]},
    )
    assert restored.status_code == 200, restored.text
    after = (await http.get(task, headers=seed.owner.headers)).json()
    assert after["title"] == "shared work"
    assert after["monetary_cost"] == SENTINELS["task.monetary_cost"]
    # Naming the cost in a restore is a write, refused before the revision is read.
    named = await http.post(
        f"{task}/revisions/{uuid.uuid4()}/restore",
        headers=m.headers,
        json={"expected_version": after["version"], "fields": ["monetary_cost"]},
    )
    assert (named.status_code, named.json()["code"]) == (403, "economics.owner_only")


async def test_the_owner_writes_the_cost(http: AsyncClient) -> None:  # noqa: F811
    seed = await _seed(http)
    task = f"/tasks/{seed.ids['task']}"
    version = (await http.get(task, headers=seed.owner.headers)).json()["version"]
    r = await http.patch(
        task,
        headers=seed.owner.headers,
        json={"expected_version": version, "monetary_cost": "3.33"},
    )
    assert r.status_code == 200, r.text
    assert r.json()["monetary_cost"] == "3.33"


#: Every CLI command with an option named like an economic input, and how
#: to run it. ``task done`` and ``task to`` take ``--tokens``/``--credits`` as
#: the holder's report of what its own possession cost, which is how a budget
#: is enforced at all; they are not a value the caller is given to set.
_CLI_ECONOMIC = {
    ("task", "budget"): ["--tokens", "5", "--credits", "1.11"],
}
_CLI_COST_REPORTS = {("task", "done"), ("task", "to")}


def _cli_commands_with_economic_options() -> set[tuple[str, ...]]:
    import typer.main

    from mycelium_cli.main import app as cli_app

    def walk(cmd: Any, path: tuple[str, ...]) -> Any:
        subs = getattr(cmd, "commands", None)
        if subs:
            for n, c in subs.items():
                yield from walk(c, (*path, n))
        else:
            yield path, cmd

    return {
        path
        for path, cmd in walk(typer.main.get_command(cli_app), ())
        if INPUT_NAMES & {p.name for p in cmd.params}
    }


def test_every_cli_command_with_an_economic_option_is_swept() -> None:
    assert _cli_commands_with_economic_options() == set(_CLI_ECONOMIC) | _CLI_COST_REPORTS


async def test_a_cli_economic_write_is_refused_to_a_non_owner(
    http: AsyncClient,  # noqa: F811
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The CLI's request, captured as it would leave, then sent by each
    non-owner to the real API: the CLI holds no rule of its own."""
    import contextlib
    import json

    import httpx
    from typer.testing import CliRunner

    from mycelium_cli.cmds import tasks as tasks_cmd
    from mycelium_cli.main import app as cli_app

    seed = await _seed(http)
    sent: list[tuple[str, str, Any]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method != "GET":
            sent.append((request.method, request.url.path, json.loads(request.content or b"{}")))
        return httpx.Response(200, json={"id": seed.ids["task"]})

    @contextlib.contextmanager
    def stub(*_a: Any, **_k: Any) -> Any:
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://t") as c:
            yield c

    monkeypatch.setattr(tasks_cmd, "client", stub)
    for (group, command), opts in _CLI_ECONOMIC.items():
        res = CliRunner().invoke(cli_app, [group, command, seed.ids["task"], *opts])
        assert res.exit_code == 0, res.output
    assert sent, "the CLI sent nothing to replay"
    for who, person in seed.people.items():
        for method, path, body in sent:
            r = await http.request(method, path, headers=person.headers, json=body)
            assert (r.status_code, r.json().get("code")) == (403, "economics.owner_only"), (
                who,
                path,
                r.text,
            )
