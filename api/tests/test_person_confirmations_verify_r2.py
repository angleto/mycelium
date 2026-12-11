"""Adversarial verification of task 6568cd4d, round 2 (and of task 7272ab25),
written by a verifier that did not author the work.

Round 1 lives in ``test_person_confirmations_verify.py``. This file pushes
each of its six defects one step further on 2.6 at b44ec976. Each test states
the claim it attacks: a red test is a claim the delivery makes and the code
does not keep, a green one is a claim that held.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel
from sqlalchemy import text
from tests_helpers import live_api, stdio_agent

from mycelium_api.main import app
from mycelium_core import operations as ops
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.person_confirmation import PersonConfirmation
from mycelium_core.services import person_confirmations as svc
from mycelium_mcp.tools_person_acts import TOOLS

_PASSWORD = "pw-strong-123"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _signup(c: AsyncClient) -> dict[str, Any]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "VERIFY-R2"},
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    out["email"] = email
    return out


def _h(token: str, org: str) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Workspace-Id": org,
        "X-Workspace-Role": "owner",
    }


async def _a_models_proposal(c: AsyncClient, p: dict[str, Any]) -> tuple[str, str, str]:
    """A model on stdio proposes ``set_task_budget``: (task, confirmation,
    the digest the model computes from what it sent)."""
    r = await c.post("/tasks", headers=_h(p["token"], p["workspace_id"]), json={"title": "b"})
    task_id = r.json()["id"]
    await stdio_agent(p["token"], p["workspace_id"])
    prop = await TOOLS["set_task_budget"](token="", org_id="", task_id=task_id, tokens=999)
    assert prop["status"] == "pending", prop
    own = svc.digest({"task_id": task_id, "tokens": 999, "credits": None, "seconds": None})
    return task_id, prop["confirmation_id"], own


# ----- b. defect 1: can a model still confirm its own proposal? ------------


async def test_a_model_reading_the_unlocked_terminal_does_not_confirm_its_own_proposal() -> None:
    """Claim (task 6568cd4d, title and acceptance): a terminal unlocked with a
    person's session, which is how Claude Code reaches the CLI, is mediated by
    a model; an act reserved to a person from there is refused or asks the
    person's confirmation. ADR-0066's amendment lists it as a limit and sends
    it to ADR-0112, which is still Proposed: no decision of Angelo's covers it
    (e271c117 decides stdio only).

    Attack: ``mycelium auth unlock`` stores the token of ``/auth/login`` with
    ``terminal: true`` in ``~/.config/mycelium/terminal`` (mode 0600, the same
    OS user as the model). The model reads it and confirms its own
    proposal."""
    async with _client() as c:
        p = await _signup(c)
        _task, cid, own = await _a_models_proposal(c, p)
        r = await c.post(
            "/auth/login",
            json={"email": p["email"], "password": _PASSWORD, "terminal": True},
        )
        assert r.status_code == 200, r.text
        terminal_token = r.json()["token"]
        assert r.json()["ends_at"], "not a terminal's session"
        r = await c.post(
            "/confirmations/confirm",
            headers=_h(terminal_token, p["workspace_id"]),
            json={"confirmation_id": cid, "params_digest": own},
        )
    assert r.status_code == 403, (
        "a model holding the unlocked terminal's session confirmed its own proposal: "
        f"{r.status_code} {r.text}"
    )


async def test_the_process_the_snippet_starts_holds_no_database_credential() -> None:
    """Claim (amendment of ADR-0066, 2026-12-09): "the channel the model cannot
    reach is the person's own session".

    Reformulated on 2026-12-11 (decision 2bd90419 on task 6568cd4d): this
    test attacked a model holding the database credential that stdio's
    environment carried, and asserted with the credential the test process
    reads from its own settings, which is the API's. That asserts that the
    database refuses whoever holds the API's credential, a stronger property
    than the one decided, and it is opened as a task of its own. What was
    decided is that the process a model's client starts holds no database
    credential: it is measured here on that process, the one the web app's
    snippet starts, by reading its environment and its children's from
    ``/proc/<pid>/environ`` while it serves."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client
    from sqlalchemy.engine import make_url

    from mycelium_core.config import get_settings

    repo, command, args, env_keys = _snippet()
    async with _client() as c:
        p = await _signup(c)
        raw = await _minted_by_the_page(c, p)
    async with live_api() as origin:
        params = StdioServerParameters(
            command=command, args=args, env=_snippet_env(env_keys, raw, origin, repo)
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            await session.call_tool("whoami", {})
            seen = _environs_holding(f"{env_keys[0]}={raw}")
    assert any("mycelium_mcp.main" in cmd for cmd, _env in seen.values()), (
        f"the snippet's server process was not found among {sorted(seen)}"
    )
    settings = get_settings()
    urls = {settings.database_url, settings.database_url_sync}
    passwords = {str(make_url(u).password) for u in urls if make_url(u).password}
    held = {
        pid: sorted(
            k
            for k, v in env.items()
            if k.startswith("MYCELIUM_DATABASE_URL")
            or k in {"MYCELIUM_DB_APP_PASSWORD", "DATABASE_URL", "PGPASSWORD"}
            or any(u in v for u in urls)
            # A password alone, or in a URL under another name; not as any
            # substring, since "mycelium" is also in this checkout's path.
            or any(v == pw or f":{pw}@" in v for pw in passwords)
        )
        for pid, (_cmd, env) in seen.items()
    }
    assert not any(held.values()), (
        f"the process the snippet starts holds a database credential: {held}"
    )


def _environs_holding(marker: str) -> dict[int, tuple[str, dict[str, str]]]:
    """Every process of this user whose environment holds ``marker``: its
    command line and its environment, read from ``/proc``."""
    out: dict[int, tuple[str, dict[str, str]]] = {}
    for entry in os.listdir("/proc"):
        if not entry.isdigit():
            continue
        try:
            with open(f"/proc/{entry}/environ", "rb") as f:
                raw_env = f.read().decode(errors="replace").split("\0")
            with open(f"/proc/{entry}/cmdline", "rb") as f:
                cmd = f.read().decode(errors="replace").replace("\0", " ")
        except OSError:
            continue
        if marker in raw_env:
            env = dict(item.split("=", 1) for item in raw_env if "=" in item)
            out[int(entry)] = (cmd, env)
    return out


def _snippet() -> tuple[Any, str, list[str], list[str]]:
    """The repository, and the command, arguments and environment keys of
    the configuration ``McpConnect`` renders (``buildSnippet``), read from
    its source; ``/path/to/mycelium`` is this checkout."""
    from pathlib import Path

    repo = Path(__file__).resolve().parents[2]
    src = (repo / "web/src/components/McpConnect.tsx").read_text()
    command = re.search(r"command: '([^']+)'", src)
    args = re.search(r"args: \[([^\]]+)\]", src)
    env = re.search(r"env: \{([^}]+)\}", src)
    assert command and args and env
    env_keys = re.findall(r"(\w+):", env.group(1))
    assert env_keys == ["MYCELIUM_MCP_AGENT_TOKEN", "MYCELIUM_MCP_URL"], env_keys
    return (
        repo,
        command.group(1),
        [
            a.replace("/path/to/mycelium", str(repo))
            for a in re.findall(r"'([^']+)'", args.group(1))
        ],
        env_keys,
    )


def _snippet_env(env_keys: list[str], raw: str, origin: str, repo: Any) -> dict[str, str]:
    """The environment the snippet gives the process, and nothing else (the
    client adds the system's own, ``PATH`` and ``HOME``): the token the page
    minted, and the address ``mcpRegistryUrl`` builds from the page's origin,
    read from its source so the two cannot differ."""
    src = (repo / "web/src/lib/aiAssistants.ts").read_text()
    path = re.search(r"function mcpRegistryUrl[^`]*`\$\{[^}]+\}([^`]+)`", src)
    assert path, "mcpRegistryUrl not found"
    return {env_keys[0]: raw, env_keys[1]: f"{origin}{path.group(1)}"}


async def _minted_by_the_page(c: AsyncClient, p: dict[str, Any]) -> str:
    """The token the page mints (``POST /agent-tokens`` with the body and
    headers ``McpConnect.onCreate`` sends through ``authFetch``)."""
    r = await c.post(
        "/agent-tokens",
        # The page's tab acts as owner (getWorkspaceRole), as minting asks.
        headers=_h(p["token"], p["workspace_id"]),
        json={"name": "Claude Desktop", "scope": "mcp", "ttl_days": 365},
    )
    assert r.status_code in (200, 201), r.text
    return str(r.json()["raw"])


@pytest.mark.parametrize("which", ["access", "refresh", "access_with_spaces"])
async def test_stdio_does_not_open_with_any_form_of_a_persons_session(which: str) -> None:
    """Claim: stdio refuses a person's token in the environment; it never
    classifies one as a person."""
    from mycelium_core.errors import AuthError
    from mycelium_mcp.main import authenticate

    async with _client() as c:
        p = await _signup(c)
    raw = {
        "access": p["token"],
        "refresh": p["refresh_token"],
        "access_with_spaces": f"  {p['token']}\n",
    }[which]
    with pytest.raises(AuthError):
        await authenticate(raw.strip())


# ----- c2. falsy values pushed further --------------------------------------


async def _described(operation: str, params: dict[str, Any]) -> dict[str, dict[str, Any]]:
    async with _client() as c:
        p = await _signup(c)
    row = PersonConfirmation(
        org_id=uuid.UUID(p["workspace_id"]),
        person_id=uuid.UUID(p["user_id"]),
        operation=operation,
        params=params,
        params_digest=svc.digest(params),
        targets=[],
        proposed_by_kind="mcp_token",
    )
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        fields = await svc.describe(s, row)
    return {f.name: {"value": f.value, "objects": f.objects} for f in fields}


async def test_a_zero_is_shown() -> None:
    shown = await _described(
        "tasks.set_budget",
        {"task_id": str(uuid.uuid4()), "tokens": 0, "credits": None, "seconds": 0},
    )
    assert shown["tokens"]["value"] == "0" and shown["seconds"]["value"] == "0", shown


async def test_an_empty_string_is_shown_as_something_a_person_reads() -> None:
    """Claim (ADR-0066 amendment): an argument is left out only when not
    given, never because it is false, zero or empty. ``memo=""`` clears the
    memo; the page renders ``f.value`` verbatim in a ``<dd>``, so the person
    reads the label over an empty cell."""
    shown = await _described(
        "time.entry.update",
        {
            "entry_id": str(uuid.uuid4()),
            "expected_version": 1,
            "memo": "",
            "billable": None,
            "task_id": None,
            "note_id": None,
            "clear_note_id": False,
            "started_at": None,
            "ended_at": None,
        },
    )
    assert "memo" in shown, sorted(shown)
    assert shown["memo"]["value"], f"memo='' is shown as {shown['memo']['value']!r}"


async def test_nested_falsy_values_are_shown() -> None:
    shown = await _described(
        "workflows.create",
        {
            "name": "w",
            "states": [
                {
                    "name": "a",
                    "ord": 0,
                    "is_initial": True,
                    "is_terminal": False,
                    "is_hidden": False,
                    "description": "",
                    "closes_work": False,
                    "checks_work": None,
                    "close_evidence": None,
                }
            ],
            "transitions": [],
        },
    )
    value = shown["states"]["value"] or ""
    for part in ("ord: 0", "is_terminal: no", "is_hidden: no", "closes_work: no"):
        assert part in value, value


# ----- c3. the registry refuses an id that is not a target ------------------


class _FlatIn(BaseModel):
    task_id: uuid.UUID
    other_id: uuid.UUID


class _Inner(BaseModel):
    thing_id: uuid.UUID


class _NestedIn(BaseModel):
    task_id: uuid.UUID
    items: list[_Inner]


async def _act(ctx: Any, p: Any) -> None:
    return None


@pytest.mark.parametrize(("params", "label"), [(_FlatIn, "flat"), (_NestedIn, "nested")])
def test_the_registry_refuses_a_persons_act_with_an_id_that_is_not_a_target(
    params: type[BaseModel], label: str
) -> None:
    """Claim (round-1 correction, ADR-0066 amendment): the registry refuses at
    import a HUMAN_ONLY act whose arguments name an object that is not a
    target. A uuid inside a nested model (as ``workflows.update.states[].id``)
    is an object named all the same."""
    op_id = f"tasks.verify_r2_{label}_{uuid.uuid4().hex[:6]}"
    try:
        with pytest.raises(ValueError, match="not targets"):
            ops.operation(
                op_id,
                domain="tasks",
                kind=ops.Kind.WRITE,
                access=HUMAN_ONLY,
                params=params,
                result=None,
                targets=(ops.Target("tasks", "task_id"),),
            )(_act)
    finally:
        ops.REGISTRY.pop(op_id, None)


async def test_a_workflows_states_are_shown_by_name_not_bare_id() -> None:
    """``workflows.update`` reconciles states by id; the page shows each
    state's ``id`` as a bare uuid, so a renaming that swaps two states is not
    readable."""
    sid = str(uuid.uuid4())
    shown = await _described(
        "workflows.update",
        {
            "workflow_id": str(uuid.uuid4()),
            "expected_version": 1,
            "name": "w",
            "states": [
                {
                    "id": sid,
                    "name": "renamed",
                    "ord": 0,
                    "is_initial": True,
                    "is_terminal": False,
                    "is_hidden": False,
                    "description": None,
                    "closes_work": None,
                    "checks_work": None,
                    "close_evidence": None,
                }
            ],
            "transitions": [],
        },
    )
    assert sid not in (shown["states"]["value"] or ""), shown["states"]


# ----- c4. the identity is the trigger's whatever is inserted ---------------


@pytest.mark.parametrize("kind", ["human_api", "mcp_token"])
async def test_the_identity_is_derived_whatever_the_session_inserts(kind: str) -> None:
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/agent-tokens",
            headers=_h(p["token"], p["workspace_id"]),
            json={"name": "cli", "scope": "cli"},
        )
        token_id = r.json()["id"]
    async with tenant_session(
        p["workspace_id"],
        p["user_id"],
        actor_kind=kind,  # type: ignore[arg-type]
        actor_subject_id=token_id if kind == "mcp_token" else None,
    ) as s:
        ident = (
            await s.execute(
                text("SELECT id FROM identities WHERE user_id = :u LIMIT 1"),
                {"u": uuid.UUID(p["user_id"])},
            )
        ).scalar_one()
        row = (
            await s.execute(
                text(
                    "INSERT INTO person_confirmations (id, org_id, person_id, operation, params, "
                    "params_digest, targets, proposed_by_kind, proposed_by_subject, "
                    "proposed_by_identity_id, expires_at) VALUES (gen_random_uuid(), :o, :u, "
                    "'tasks.set_budget', '{}', 'x', '[]', 'system', :sub, :i, now()) "
                    "RETURNING proposed_by_kind, proposed_by_subject, proposed_by_identity_id"
                ),
                {
                    "o": uuid.UUID(p["workspace_id"]),
                    "u": uuid.UUID(p["user_id"]),
                    "sub": uuid.uuid4(),
                    "i": ident,
                },
            )
        ).one()
    assert row[0] == kind
    assert row[1] == (uuid.UUID(token_id) if kind == "mcp_token" else None)
    assert row[2] is None


# ----- c6. what a scoped stdio token is told --------------------------------


async def test_the_stdio_instructions_name_only_tools_a_scoped_token_lists() -> None:
    """Claim (fa11b9a2, 70e59ade): stdio is told only of tools it lists, and
    ``tools/list`` is filtered by the token's scope. Measured with an
    assistant granted ``tasks:read`` only."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    from mycelium_mcp.main import TOKEN_ENV

    async with _client() as c:
        p = await _signup(c)
    raw = await stdio_agent(p["token"], p["workspace_id"], scope=["tasks:read"])
    params = StdioServerParameters(
        command=sys.executable,
        args=["-m", "mycelium_mcp.main"],
        env={**os.environ, TOKEN_ENV: raw},
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        init = await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
    quoted = set(re.findall(r"'([a-z_]+)'", init.instructions or ""))
    named = {q for q in quoted if "_" in q or q in {"whoami", "help"}} - {"search_tools"}
    missing = sorted(named - listed)
    assert not missing, f"stdio instructions tell a tasks:read token to call {missing}"


# ----- d. task 7272ab25: the web snippet, with the token the web mints ------


async def test_the_web_snippet_runs_with_the_token_the_web_page_mints() -> None:
    """Claim (7272ab25): the snippet produces a configuration that works.
    The author's e2e mints its token through the service; here the token is
    the one the page itself mints (``POST /agent-tokens`` with the body and
    headers ``McpConnect.onCreate`` sends through ``authFetch``), and the
    server is started with the snippet's command, arguments and environment
    as rendered by ``buildSnippet``. It answers ``whoami`` as the person
    and turns a person's act into a proposal, never the act.

    Reformulated on 2026-12-11 (decision 2bd90419 on task 6568cd4d): the
    snippet passes the server's address as well as the token, since the
    stdio process is a client of the server; the process is given the
    snippet's environment only, not this test's, which holds the database
    credential; and the server it reaches is a real one on a loopback port,
    since a process cannot reach the in-process app."""
    import json

    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    repo, command, args, env_keys = _snippet()
    async with _client() as c:
        p = await _signup(c)
        raw = await _minted_by_the_page(c, p)
        r = await c.post("/tasks", headers=_h(p["token"], p["workspace_id"]), json={"title": "t"})
        task_id = r.json()["id"]
    async with live_api() as origin:
        params = StdioServerParameters(
            command=command, args=args, env=_snippet_env(env_keys, raw, origin, repo)
        )
        async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
            await session.initialize()
            me = json.loads((await session.call_tool("whoami", {})).content[0].text)  # type: ignore[union-attr]
            act = json.loads(
                (await session.call_tool("set_task_budget", {"task_id": task_id, "tokens": 5}))
                .content[0]
                .text  # type: ignore[union-attr]
            )
    assert me["identity"]["user_id"] == p["user_id"], me
    assert act.get("status") == "pending", act
