"""Fourth verification of task 6568cd4d: attacks on the passkey step-up
(docs/adr/0112, migration 0087) and on the task's acceptance.

Each test states the claim it attacks. A model reads the person's terminal
session from ``~/.config/mycelium/terminal`` and sends it; signatures come
from ``tests_helpers.SoftwareAuthenticator`` so the server's WebAuthn checks
run on real assertions.
"""

from __future__ import annotations

import asyncio
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient, Request, Response
from tests_helpers import SoftwareAuthenticator, register_passkey

from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services import step_up as step_up_svc

_PASSWORD = "pw-strong-123"


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Client(AsyncClient):
    """Each request in a task of its own, as a server runs it, so an
    approval does not leak from one request into the next."""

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

    async def terminal(self) -> str:
        r = await self.c.post(
            "/auth/login", json={"email": self.email, "password": _PASSWORD, "terminal": True}
        )
        assert r.status_code == 200, r.text
        return str(r.json()["token"])

    async def get(self, url: str, token: str | None = None, **params: Any) -> Any:
        r = await self.c.get(url, headers=self.h(token), params=params or None)
        assert r.status_code == 200, r.text
        return r.json()

    async def task(self) -> str:
        r = await self.c.post("/tasks", headers=self.h(), json={"title": "r4"})
        assert r.status_code == 200, r.text
        return str(r.json()["id"])

    async def approve(self, held: dict[str, Any]) -> None:
        assert self.key is not None
        r = await self.c.post(
            f"/step-up/{held['step_up_id']}/approve",
            headers=self.h(),
            json={"assertion": self.key.get(held["options"])},
        )
        assert r.status_code == 204, r.text

    async def row(self, sql: str, **params: Any) -> Any:
        from sqlalchemy import text

        from mycelium_core.db import admin_session

        async with admin_session() as s:
            return (await s.execute(text(sql), params)).all()


async def _signup(c: AsyncClient) -> _P:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": _PASSWORD, "workspace_name": "STEP-UP-R4"},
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


# ----- acceptance: a close from the mediated terminal ------------------------


async def _close_path(p: _P, tid: str, token: str) -> tuple[list[str], str]:
    """The states from the task's start to the first one that closes work,
    in the default workflow."""
    wf = next(w for w in await p.get("/workflows", token) if w["is_default"])
    states = {s["id"]: s for s in await p.get(f"/tasks/{tid}/states", token)}
    edges = await p.get(f"/workflows/{wf['id']}/transitions", token)
    start = (await p.get(f"/tasks/{tid}", token))["state_id"]
    path: dict[str, list[str]] = {start: []}
    queue = [start]
    while queue:
        at = queue.pop(0)
        for e in edges:
            if e["from_state_id"] != at or e["to_state_id"] in path:
                continue
            path[e["to_state_id"]] = [*path[at], e["to_state_id"]]
            to = states[e["to_state_id"]]
            if to["closes_work"]:
                return path[to["id"]], str(to["name"])
            queue.append(to["id"])
    raise AssertionError((states, edges))


async def test_a_model_on_the_terminal_does_not_close_unchecked_work() -> None:
    """Acceptance of 6568cd4d: from the mediated terminal a close goes
    through the agent-verification rule (b871a510), and a person's own
    close, which skips that rule (``task_leases.assert_may_close``), is a
    person's decision. Attack: with the terminal's session alone, walk a
    task to the first state that closes work. It must be refused or held
    for the person's passkey, not closed."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        tid = await p.task()
        steps, name = await _close_path(p, tid, stolen)
        last = None
        for step in steps:
            version = (await p.get(f"/tasks/{tid}", stolen))["version"]
            last = await c.post(
                f"/tasks/{tid}/state",
                headers=p.h(stolen),
                json={"state_id": step, "expected_version": version},
            )
            if last.status_code != 200:
                break
        assert last is not None
        closed = (await p.get(f"/tasks/{tid}"))["state_id"] == steps[-1]
        assert not closed, (
            f"the terminal's session alone closed the task into {name!r} with no check "
            f"and no passkey: {last.status_code} {last.text[:200]}"
        )


# ----- what the person sees is what is signed -------------------------------


async def test_a_padded_body_does_not_hide_the_act_from_the_person() -> None:
    """Claim (ADR-0112): what the person approves is what runs; the page
    shows the act. Attack: a model pads a reserved act's JSON body past
    BODY_SHOWN_MAX with a field the route ignores, so the page shows only
    a size and a digest, and asks the person to approve that. Here the act
    is an agent token with every scope; the person sees neither the name
    nor the scope. Either the page shows what runs, or such an act is not
    offered for approval."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        body = {
            "name": "looks-harmless",
            "scope": "cli",
            "zz": "x" * (step_up_svc.body_shown_max() + 1),
        }
        r = await c.post("/agent-tokens", headers=p.h(stolen), json=body)
        if r.status_code == 422 and r.json()["code"] == "step_up.unshown":
            # Not held, so not offered: what the page cannot show whole is
            # not signed (round 5). And it did not run.
            tokens = await p.get("/agent-tokens")
            assert all(t.get("name") != "looks-harmless" for t in tokens), tokens
            return
        held = _held(r)
        shown = await p.get(f"/step-up/{held['step_up_id']}")
        offered = shown["status"] == "waiting" and shown["options"] is not None
        if not offered:
            return
        if shown["body"] is not None:
            assert "cli" in shown["body"]
            return
        # The page offers the approval of a body it does not show.
        await p.approve(held)
        again = await c.post(
            "/agent-tokens",
            headers={**p.h(stolen), "X-Mycelium-Step-Up": held["step_up_id"]},
            json=body,
        )
        raise AssertionError(
            "the approval page offers to sign a body it does not show "
            f"({shown['body_size']} bytes); sent again the act answers {again.status_code} "
            f"{again.text[:160]}"
        )


# ----- binding of the approval to the act ------------------------------------


async def test_an_approval_does_not_run_another_act() -> None:
    """Claim: the approval binds method, path with its query, authority
    headers and body. Attack, with one approved act: another task id, the
    same body with a query string, another role header, the same JSON with
    its keys reordered; then the act itself, which runs once."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        t1, t2 = await p.task(), await p.task()
        body = {"task_id": t1, "tokens": 777}
        held = _held(await c.post("/tasks/budget", headers=p.h(stolen), json=body))
        await p.approve(held)
        hdr = {**p.h(stolen), "X-Mycelium-Step-Up": held["step_up_id"]}

        others = [
            ("/tasks/budget", hdr, {"task_id": t2, "tokens": 777}),
            ("/tasks/budget?x=1", hdr, body),
            ("/tasks/budget", {**hdr, "X-Workspace-Role": "admin"}, body),
            ("/tasks/budget", hdr, {"tokens": 777, "task_id": t1}),
        ]
        for url, headers, b in others:
            r = await c.post(url, headers=headers, json=b)
            assert r.status_code == 403, (url, r.status_code, r.text)
        rows = await p.row("SELECT id, budget_tokens FROM tasks WHERE id IN (:a, :b)", a=t1, b=t2)
        assert all(r[1] is None for r in rows), rows

        r = await c.post("/tasks/budget", headers=hdr, json=body)
        assert r.status_code == 200, r.text
        r = await c.post("/tasks/budget", headers=hdr, json=body)
        assert r.status_code == 403, r.text


async def test_two_concurrent_spends_of_one_approval_run_once() -> None:
    """Claim: single use. Attack: the approved act sent ten times at once,
    each in its own request; exactly one runs."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        # A reserved act whose second run would be visible: a new agent token.
        body = {"name": f"race-{uuid.uuid4().hex[:6]}", "scope": "cli"}
        held = _held(await c.post("/agent-tokens", headers=p.h(stolen), json=body))
        await p.approve(held)
        hdr = {**p.h(stolen), "X-Mycelium-Step-Up": held["step_up_id"]}
        results = await asyncio.gather(
            *(c.post("/agent-tokens", headers=hdr, json=body) for _ in range(10))
        )
        codes = sorted(r.status_code for r in results)
        assert codes.count(200) + codes.count(201) == 1, codes
        listed = await p.get("/agent-tokens")
        rows = listed if isinstance(listed, list) else listed.get("tokens", listed.get("items"))
        made = [t for t in rows if t.get("name") == body["name"]]
        assert len(made) == 1, made


async def test_another_member_neither_reads_nor_approves_the_act() -> None:
    """Claim: the page and the approval are the person's. Attack: a second
    member of the same workspace, with a passkey of their own, reads the
    first person's held act and approves it with their own key."""
    async with _client() as c:
        alice = await _signup(c)
        bob = await _signup(c)
        r = await c.post(
            "/workspaces/me/members",
            headers=alice.h(),
            json={"email": bob.email, "role": "admin"},
        )
        held_invite = r.status_code == 403 and r.json().get("code") == "step_up.required"
        if held_invite:
            params = r.json()["params"]
            await alice.approve(params)
            r = await c.post(
                "/workspaces/me/members",
                headers={**alice.h(), "X-Mycelium-Step-Up": params["step_up_id"]},
                json={"email": bob.email, "role": "admin"},
            )
        assert held_invite and r.status_code == 200, r.text
        assert bob.email in r.text  # Bob is a member of Alice's workspace
        tid = await alice.task()
        held = _held(
            await c.post("/tasks/budget", headers=alice.h(), json={"task_id": tid, "tokens": 5})
        )
        bob_h = {"Authorization": f"Bearer {bob.token}", "X-Workspace-Id": alice.org}
        r = await c.get(f"/step-up/{held['step_up_id']}", headers=bob_h)
        assert r.status_code == 404, r.text
        assert bob.key is not None
        r = await c.post(
            f"/step-up/{held['step_up_id']}/approve",
            headers=bob_h,
            json={"assertion": bob.key.get(held["options"])},
        )
        assert r.status_code in (403, 404), r.text
        st = (await c.get(f"/step-up/{held['step_up_id']}", headers=alice.h())).json()
        assert st["status"] == "waiting", st


async def test_a_model_on_the_terminal_waits_on_an_escalation() -> None:
    """Acceptance of 6568cd4d, F2 as Angelo decided it (comment 923ecd49):
    while an agent's escalation waits, the acts the wait refuses to a model
    (migration 0062, ``escalations.assert_not_waiting``) are the person's
    decision, and their session alone does not do them. Attack: an agent
    escalates; with the terminal's session alone, move the waiting task and
    archive it. Both are held for the passkey, and nothing changes.
    Editing the description is not one of those acts, for the agent as for
    the person: the control below is admitted for both."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        mint = {"name": "cli", "scope": "cli"}
        held = _held(await c.post("/agent-tokens", headers=p.h(), json=mint))
        await p.approve(held)
        r = await c.post(
            "/agent-tokens",
            headers={**p.h(), "X-Mycelium-Step-Up": held["step_up_id"]},
            json=mint,
        )
        assert r.status_code == 200, r.text
        cli = {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": p.org}
        tid = await p.task()
        w = await c.post("/tasks/workers", headers=cli, json={"label": "w"})
        assert w.status_code == 200, w.text
        worker = w.json()["id"]
        r = await c.post(
            "/tasks/escalate",
            headers=cli,
            json={"task_id": tid, "reason": "scope", "proposal": "drop it", "worker_id": worker},
        )
        assert r.status_code == 200, r.text
        assert (await p.get("/tasks/escalations", task_id=tid))["waiting"] is True
        before = await p.get(f"/tasks/{tid}")
        steps, _ = await _close_path(p, tid, stolen)

        moved = await c.post(
            f"/tasks/{tid}/state",
            headers=p.h(stolen),
            json={"state_id": steps[0], "expected_version": before["version"]},
        )
        archived = await c.post(
            f"/tasks/{tid}/archive",
            headers=p.h(stolen),
            json={"expected_version": before["version"]},
        )
        after = await p.get(f"/tasks/{tid}")
        observed = {
            "move": (moved.status_code, moved.json().get("code")),
            "archive": (archived.status_code, archived.json().get("code")),
            "state_kept": after["state_id"] == before["state_id"],
            "not_archived": after["is_archived"] is False,
        }
        assert observed == {
            "move": (403, "step_up.required"),
            "archive": (403, "step_up.required"),
            "state_kept": True,
            "not_archived": True,
        }

        # The control: the description is not the wait's, for either.
        for headers, text in (
            ({**cli, "X-Mycelium-Worker": worker}, "by the agent"),
            (p.h(stolen), "via the terminal"),
        ):
            v = (await p.get(f"/tasks/{tid}"))["version"]
            r = await c.patch(
                f"/tasks/{tid}", headers=headers, json={"expected_version": v, "description": text}
            )
            assert r.status_code == 200, r.text


# ----- a held act that carries a credential ----------------------------------


async def test_a_held_act_does_not_keep_or_return_the_credential_it_carries() -> None:
    """Claim (ADR-0023, ``LLMProviderOut``): a provider key is stored
    encrypted and never returned. Attack: the person saves a BYOK key, a
    reserved act, so it is held: the key is in ``step_ups.body`` in clear,
    and ``GET /step-up/{id}``, a read any holder of the session does, returns
    it, before and after the act ran. The value below is a placeholder."""
    placeholder = f"sk-placeholder-{uuid.uuid4().hex}"
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        body = {"provider": "openai", "model": "gpt-x", "api_key": placeholder}
        held = _held(await c.put("/llm-provider", headers=p.h(), json=body))
        shown = await p.get(f"/step-up/{held['step_up_id']}", stolen)
        stored = await p.row("SELECT body FROM step_ups WHERE id = :i", i=held["step_up_id"])
        leaks = []
        if placeholder in (shown.get("body") or ""):
            leaks.append("GET /step-up/{id} returns the key to the session's bearer")
        if stored and stored[0][0] is not None and placeholder.encode() in bytes(stored[0][0]):
            leaks.append("step_ups.body keeps the key in clear")
        assert not leaks, leaks


async def test_a_session_alone_neither_unprotects_nor_deletes_a_protected_note() -> None:
    """Claim: the guard in ``notes._assert_writable_by_this_credential`` holds
    every write on a protected note, the flag itself included. The round's
    own test reaches only the body and a part (``note_parts``), so removing
    this guard left that suite green. Attack: with the terminal's session
    alone, unprotect, archive and delete a protected note."""
    async with _client() as c:
        p = await _signup(c)
        stolen = await p.terminal()
        r = await c.post("/notes", headers=p.h(), json={"kind": "text", "text": "procedure\n"})
        assert r.status_code == 200, r.text
        note = r.json()
        url = f"/notes/{note['id']}"
        r = await c.post(
            f"{url}/protect", headers=p.h(), json={"expected_version": note["version"]}
        )
        assert r.status_code == 200, r.text
        version = r.json()["version"]
        for verb in ("unprotect", "archive", "delete"):
            r = await c.post(
                f"{url}/{verb}", headers=p.h(stolen), json={"expected_version": version}
            )
            _held(r)
        after = await p.get(url)
        assert after["version"] == version, after
