"""Every act a service reserves to a person, over REST (task 6568cd4d round
4, docs/adr/0112).

``SERVICE_GUARDS`` in test_step_up.py names a test here for each service
function that calls ``require_person_act``. Each does the act with the
person's session alone and sees it held (403 ``step_up.required``, nothing
written), then sends it through ``stepped_up`` with the person's passkey and
sees it run. Signatures come from ``tests_helpers.SoftwareAuthenticator``,
so the server's WebAuthn checks run on real assertions.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient, Request, Response
from tests_helpers import (
    SoftwareAuthenticator,
    register_passkey,
    seed_ai_assistant_identity,
    stepped_up,
)

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override

_PASSWORD = "pw-strong-123"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Client(AsyncClient):
    """Each request in a task of its own, as a server runs it.

    The gate marks an approved request in a context variable it does not
    reset; an in-process transport runs the app in the caller's task, so
    without this one approval would carry into every later request of the
    test and the holds after it would prove nothing."""

    async def send(self, request: Request, **kwargs: Any) -> Response:
        return await asyncio.create_task(super().send(request, **kwargs))


def _client() -> AsyncClient:
    return _Client(transport=ASGITransport(app=app), base_url="http://t")


class _P:
    def __init__(self, c: AsyncClient, su: dict[str, Any], email: str) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.user_id: str = su["user_id"]
        self.email = email
        self.key: SoftwareAuthenticator | None = None

    def h(self, token: str | None = None) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token or self.token}",
            "X-Workspace-Id": self.org,
            "X-Workspace-Role": "owner",
        }

    async def send(self, method: str, url: str, json: Any = None) -> Response:
        """The act with the person's session and nothing else."""
        return await self.c.request(method, url, headers=self.h(), json=json)

    async def approved(self, method: str, url: str, json: Any = None) -> Response:
        """The same act, approved with the person's passkey."""
        assert self.key is not None
        if json is None:
            return await stepped_up(self.c, self.h(), self.key, method, url)
        return await stepped_up(self.c, self.h(), self.key, method, url, json=json)

    async def cli(self) -> dict[str, str]:
        """An agent credential of the person's: the CLI's token."""
        r = await self.approved("POST", "/agent-tokens", {"name": "cli", "scope": "cli"})
        assert r.status_code in (200, 201), r.text
        return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": self.org}

    async def task(self, **extra: Any) -> dict[str, Any]:
        r = await self.c.post("/tasks", headers=self.h(), json={"title": "guarded", **extra})
        assert r.status_code == 200, r.text
        return dict(r.json())

    async def get(self, url: str, **params: Any) -> Any:
        r = await self.c.get(url, headers=self.h(), params=params or None)
        assert r.status_code == 200, r.text
        return r.json()


async def _signup(c: AsyncClient) -> _P:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "STEP-UP"},
    )
    assert r.status_code == 200, r.text
    p = _P(c, r.json(), email)
    p.key = await register_passkey(c, p.h(), _PASSWORD)
    return p


def _held(r: Response) -> dict[str, Any]:
    assert r.status_code == 403, r.text
    body = r.json()
    assert body["code"] == "step_up.required", body
    return dict(body["params"])


def _ran(r: Response) -> Response:
    assert r.status_code in (200, 204), r.text
    return r


async def _open_session(p: _P) -> str:
    """A session the person opened, through the CLI's hook token, whose
    relay delivers messages."""
    cli = await p.cli()
    r = await p.c.post(
        "/sessions/open",
        headers=cli,
        json={
            "agent": "claude_code",
            "host_ref": uuid.uuid4().hex,
            "project": "guards",
            "machine": "lab",
            "accepts_messages": True,
        },
    )
    assert r.status_code == 200, r.text
    return str(r.json()["session"]["id"])


async def _session_row(p: _P, session_id: str) -> dict[str, Any]:
    page = await p.get("/sessions")
    (row,) = [s for s in page["sessions"] if s["session_id"] == session_id]
    return dict(row)


# ----- sessions ---------------------------------------------------------------


async def test_mark_seen() -> None:
    """Claim: a session alone does not mark a session seen (an agent that
    could would empty the group that tells the person who needs them)."""
    async with _client() as c:
        p = await _signup(c)
        sid = await _open_session(p)
        assert (await _session_row(p, sid)).get("seen_at") is None

        _held(await p.send("POST", "/sessions/seen", {"session_id": sid}))
        assert (await _session_row(p, sid)).get("seen_at") is None

        r = _ran(await p.approved("POST", "/sessions/seen", {"session_id": sid}))
        assert r.json()["session_id"] == sid
        assert (await _session_row(p, sid)).get("seen_at") is not None


async def test_message_and_close_request() -> None:
    """Claim: a session alone does not put words into an agent's session
    nor ask it to end; reading the person's own messages stays open."""
    async with _client() as c:
        p = await _signup(c)
        sid = await _open_session(p)

        async def mine() -> list[dict[str, Any]]:
            # A read: the session alone answers it.
            return list((await p.get("/sessions/messages"))["messages"])

        assert await mine() == []
        send = {"session_id": sid, "body": "stop and summarise"}
        _held(await p.send("POST", "/sessions/send", send))
        _held(await p.send("POST", "/sessions/request-close", {"session_id": sid}))
        assert await mine() == []

        r = _ran(await p.approved("POST", "/sessions/send", send))
        assert r.json()["kind"] == "text"
        r = _ran(await p.approved("POST", "/sessions/request-close", {"session_id": sid}))
        assert r.json()["kind"] == "close"
        kinds = sorted(m["kind"] for m in await mine())
        assert kinds == ["close", "text"]


# ----- tasks ------------------------------------------------------------------


async def _walk_to_the_end(p: _P, tid: str) -> dict[str, Any]:
    """Move the task, by the person with their passkey, along the default
    workflow up to the state before one that ends the work; return that
    ending state."""
    wf = next(w for w in await p.get("/workflows") if w["is_default"])
    states = {s["id"]: s for s in await p.get(f"/tasks/{tid}/states")}
    edges = await p.get(f"/workflows/{wf['id']}/transitions")
    start = (await p.get(f"/tasks/{tid}"))["state_id"]
    path: dict[str, list[str]] = {start: []}
    queue = [start]
    end: str | None = None
    while queue and end is None:
        at = queue.pop(0)
        for e in edges:
            if e["from_state_id"] != at or e["to_state_id"] in path:
                continue
            path[e["to_state_id"]] = [*path[at], e["to_state_id"]]
            to = states[e["to_state_id"]]
            if to["is_terminal"] or to["closes_work"]:
                end = to["id"]
                break
            queue.append(to["id"])
    assert end is not None, (states, edges)
    for step in path[end][:-1]:
        version = (await p.get(f"/tasks/{tid}"))["version"]
        # A move of a waiting task is the person's decision, approved with
        # their passkey (task 6568cd4d, F2 as Angelo decided it).
        r = await p.approved(
            "POST", f"/tasks/{tid}/state", {"state_id": step, "expected_version": version}
        )
        assert r.status_code == 200, r.text
    return dict(states[end])


async def test_resolve_by_move() -> None:
    """Claim: a session alone does not resolve an escalation by moving the
    waiting task into a state that ends the work."""
    async with _client() as c:
        p = await _signup(c)
        cli = await p.cli()
        tid = (await p.task())["id"]
        w = await c.post("/tasks/workers", headers=cli, json={"label": "w"})
        assert w.status_code == 200, w.text
        r = await c.post(
            "/tasks/escalate",
            headers=cli,
            json={
                "task_id": tid,
                "reason": "scope",
                "proposal": "drop it, the importer covers it",
                "worker_id": w.json()["id"],
            },
        )
        assert r.status_code == 200, r.text
        assert (await p.get("/tasks/escalations", task_id=tid))["waiting"] is True

        terminal = await _walk_to_the_end(p, tid)
        version = (await p.get(f"/tasks/{tid}"))["version"]
        move = {"state_id": terminal["id"], "expected_version": version}
        _held(await p.send("POST", f"/tasks/{tid}/state", move))
        assert (await p.get("/tasks/escalations", task_id=tid))["waiting"] is True
        assert (await p.get(f"/tasks/{tid}"))["version"] == version

        _ran(await p.approved("POST", f"/tasks/{tid}/state", move))
        st = await p.get("/tasks/escalations", task_id=tid)
        assert st["waiting"] is False
        assert st["escalations"][0]["resolution"] == f"moved to {terminal['name']}"


async def test_decide_and_revoke() -> None:
    """Claim: a session alone neither records a person's decision on tasks
    nor withdraws one."""
    async with _client() as c:
        p = await _signup(c)
        tid = (await p.task())["id"]
        decide = {"kind": "wontfix", "task_ids": [tid], "reason": "not worth it"}
        _held(await p.send("POST", "/tasks/decisions", decide))
        assert (await p.get("/tasks/decisions", task_id=tid))["decisions"] == []

        r = _ran(await p.approved("POST", "/tasks/decisions", decide))
        decision_id = r.json()["id"]
        (row,) = (await p.get("/tasks/decisions", task_id=tid))["decisions"]
        assert row["id"] == decision_id and row["revoked_at"] is None

        revoke = {"decision_id": decision_id}
        _held(await p.send("POST", "/tasks/decisions/revoke", revoke))
        (row,) = (await p.get("/tasks/decisions", task_id=tid))["decisions"]
        assert row["revoked_at"] is None

        _ran(await p.approved("POST", "/tasks/decisions/revoke", revoke))
        (row,) = (await p.get("/tasks/decisions", task_id=tid))["decisions"]
        assert row["revoked_at"] is not None


async def test_set_verifier() -> None:
    """Claim: a session alone does not take a person off as verifier;
    naming a person where nobody was named is not held."""
    async with _client() as c:
        p = await _signup(c)
        tid = (await p.task())["id"]
        version = (await p.get(f"/tasks/{tid}"))["version"]
        name = {"task_id": tid, "expected_version": version, "verifier_handle": p.email}
        r = await p.send("POST", "/tasks/verifier", name)
        assert r.status_code == 200, r.text
        assert r.json()["verifier_kind"] == "user"
        named = r.json()["verifier_id"]

        version = r.json()["version"]
        clear = {"task_id": tid, "expected_version": version}
        _held(await p.send("POST", "/tasks/verifier", clear))
        assert (await p.get(f"/tasks/{tid}"))["version"] == version

        r = _ran(await p.approved("POST", "/tasks/verifier", clear))
        assert r.json()["verifier_id"] is None
        assert named is not None


# ----- time -------------------------------------------------------------------


async def test_time_entry() -> None:
    """Claim: a session alone neither corrects nor deletes an entry of the
    person's time; adding a finished one is not held."""
    async with _client() as c:
        p = await _signup(c)
        tid = (await p.task())["id"]
        start = dt.datetime.now(dt.UTC).replace(microsecond=0) - dt.timedelta(hours=2)
        r = await p.send(
            "POST",
            "/time/entries",
            {
                "task_id": tid,
                "started_at": start.isoformat(),
                "ended_at": (start + dt.timedelta(hours=1)).isoformat(),
                "memo": "first",
            },
        )
        assert r.status_code == 200, r.text
        entry = r.json()
        url = f"/time/entries/{entry['id']}"

        patch = {"expected_version": entry["version"], "memo": "moved"}
        _held(await p.send("PATCH", url, patch))
        assert (await p.get(url))["memo"] == "first"
        _ran(await p.approved("PATCH", url, patch))
        assert (await p.get(url))["memo"] == "moved"

        _held(await p.send("DELETE", url))
        assert (await p.get(url))["id"] == entry["id"]
        _ran(await p.approved("DELETE", url))
        assert (await c.get(url, headers=p.h())).status_code == 404


# ----- comments ---------------------------------------------------------------


async def test_instruction_comment() -> None:
    """Claim: a session alone neither rewrites nor closes a person's
    instruction to an assistant."""
    async with _client() as c:
        p = await _signup(c)
        tid = (await p.task(description="ship on friday"))["id"]
        async with tenant_session(p.org, p.user_id) as s:
            ident = await seed_ai_assistant_identity(
                s, org_id=uuid.UUID(p.org), user_id=uuid.UUID(p.user_id), label="claude"
            )
        r = await p.send(
            "POST",
            "/annotations/comment",
            {
                "doc_kind": "task_description",
                "doc_id": tid,
                "body": "make the day concrete",
                "anchor_quote": "friday",
                "assignee_handle": ident.handle,
            },
        )
        assert r.status_code == 200, r.text
        ins = r.json()
        assert (ins["author_kind"], ins["assignee_kind"]) == ("user", "ai_assistant")
        url = f"/annotations/{ins['id']}"

        edit = {"expected_version": ins["version"], "body": "make it monday"}
        _held(await p.send("PATCH", url, edit))
        assert (await p.get(url))["body"] == "make the day concrete"
        _ran(await p.approved("PATCH", url, edit))
        now = await p.get(url)
        assert now["body"] == "make it monday"

        resolve = {"expected_version": now["version"]}
        _held(await p.send("POST", f"{url}/resolve", resolve))
        assert (await p.get(url))["status"] != "resolved"
        _ran(await p.approved("POST", f"{url}/resolve", resolve))
        assert (await p.get(url))["status"] == "resolved"


# ----- notes ------------------------------------------------------------------


async def test_protected_note() -> None:
    """Claim: a session alone does not write a protected note, its body nor
    a part; marking a note protected the first time is not held."""
    async with _client() as c:
        p = await _signup(c)
        r = await p.send("POST", "/notes", {"kind": "text", "text": "the procedure\n"})
        assert r.status_code == 200, r.text
        note = r.json()
        url = f"/notes/{note['id']}"
        r = await p.send("POST", f"{url}/protect", {"expected_version": note["version"]})
        assert r.status_code == 200, r.text
        version = r.json()["version"]

        body = {"expected_version": version, "text": "rewritten\n"}

        async def text() -> str:
            return "".join(part["body"] for part in await p.get(f"{url}/parts"))

        _held(await p.send("PATCH", url, body))
        assert await text() == "the procedure\n"
        _ran(await p.approved("PATCH", url, body))
        assert await text() == "rewritten\n"

        (part,) = await p.get(f"{url}/parts")
        purl = f"{url}/parts/{part['id']}"
        edit = {"expected_version": part["version"], "body": "rewritten again\n"}
        _held(await p.send("PATCH", purl, edit))
        assert (await p.get(f"{url}/parts"))[0]["body"] == part["body"]
        _ran(await p.approved("PATCH", purl, edit))
        assert (await p.get(f"{url}/parts"))[0]["body"] == "rewritten again\n"
