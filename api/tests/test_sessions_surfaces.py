"""The sessions a person steers, through the surfaces that reach them
(docs/adr/0078): the routes, the MCP tools, and the CLI's hook driving the
real application.

The service is tested against Postgres in core/tests/test_agent_sessions.py.
What is pinned here is what only the surfaces can get wrong: that
``worker_open`` takes the join key on BOTH surfaces (its route and its tool
are written by hand, and nothing else holds them together), that a person's
browser cannot open a session, that the read reaches MCP, and that the
hook's calls are the ones the server answers.
"""

from __future__ import annotations

import asyncio
import contextlib
import io
import json
import uuid
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app


class _Bridge(httpx.BaseTransport):
    """The CLI's synchronous client served by the app on the test's loop;
    the CLI runs in a worker thread, so blocking here does not block it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, ac: AsyncClient) -> None:
        self.loop = loop
        self.ac = ac

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req = self.ac.build_request(
            request.method,
            str(request.url),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.read(),
        )
        r = asyncio.run_coroutine_threadsafe(self.ac.send(req), self.loop).result()
        return httpx.Response(r.status_code, headers=r.headers, content=r.content)


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "SESSIONS",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _token(c: AsyncClient, owner: dict[str, str], scope: str) -> tuple[dict[str, str], str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": scope, "scope": scope})
    assert r.status_code in (200, 201), r.text
    body = r.json()
    return (
        {"Authorization": f"Bearer {body['raw']}", "X-Workspace-Id": owner["X-Workspace-Id"]},
        str(body.get("id") or body["token"]["id"]),
    )


async def _open(c: AsyncClient, h: dict[str, str], ref: str) -> dict[str, Any]:
    r = await c.post(
        "/sessions/open",
        headers=h,
        json={"agent": "claude_code", "host_ref": ref, "project": "humus", "machine": "lab"},
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


async def test_the_rest_worker_joins_by_key_and_the_page_shows_it() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        hooks, _ = await _token(c, owner, "cli")
        agent, _ = await _token(c, owner, "cli")
        opened = await _open(c, hooks, "cc-rest")

        w = await c.post(
            "/tasks/workers", headers=agent, json={"label": "cc", "join_key": opened["join_key"]}
        )
        assert w.status_code == 200, w.text
        assert w.json()["session_id"] == opened["session"]["id"]

        stale = await c.post("/tasks/workers", headers=agent, json={"join_key": "nope"})
        assert stale.status_code == 404
        assert stale.json()["code"] == "session.join_key_unknown"

        page = (await c.get("/sessions", headers=owner)).json()
        (row,) = page["sessions"]
        assert row["session_id"] == opened["session"]["id"]
        assert row["worker_ids"] == [w.json()["id"]]
        # Opened, no turn yet: it asks nothing, so it is finished and unseen,
        # not in the first group of the attention order.
        assert row["group"] == "finished_unseen"
        assert page["counts"] == {
            "asks_you": 0,
            "finished_unseen": 1,
            "working": 0,
            "seen": 0,
            "quiet": 0,
        }


async def test_a_persons_browser_cannot_open_or_report_a_session() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        r = await c.post(
            "/sessions/open", headers=owner, json={"agent": "claude_code", "host_ref": "x"}
        )
        assert r.status_code == 403, r.text
        assert r.json()["code"] == "session.needs_credential"


async def test_the_owner_takes_a_task_back_as_owner_and_finds_the_session_that_held_it() -> None:
    """What "Take it back" on the task page does (task 32f751d7). A person's
    requests act as a member until they ask for more, so their own workspace
    refused them, and the lease ended only with its session.
    ``holder_session_id`` is the way from the task to that session."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        hooks, _ = await _token(c, owner, "cli")
        agent, _ = await _token(c, owner, "cli")
        opened = await _open(c, hooks, "cc-held")
        tasks = {}
        for name, key in (("in", {"join_key": opened["join_key"]}), ("alone", {})):
            w = await c.post("/tasks/workers", headers=agent, json={"label": name, **key})
            t = (await c.post("/tasks", headers=owner, json={"title": name})).json()
            r = await c.post(
                f"/tasks/{t['id']}/leases", headers=agent, json={"worker_id": w.json()["id"]}
            )
            assert r.status_code == 200, r.text
            tasks[name] = f"/tasks/{t['id']}/leases"
        [held] = (await c.get(tasks["in"], headers=owner)).json()
        assert held["holder_session_id"] == opened["session"]["id"]
        [alone] = (await c.get(tasks["alone"], headers=owner)).json()
        assert alone["holder_session_id"] is None

        as_member = {k: v for k, v in owner.items() if k != "X-Workspace-Role"}
        refused = await c.post(f"{tasks['in']}/preempt", headers=as_member)
        assert (refused.status_code, refused.json()["code"]) == (403, "rbac.role_insufficient")
        assert len((await c.get(tasks["in"], headers=owner)).json()) == 1

        taken = await c.post(
            f"{tasks['in']}/preempt", headers={**owner, "X-Workspace-Role": "owner"}
        )
        assert taken.status_code == 200, taken.text
        assert taken.json()["release_reason"] == "preempted"
        assert (await c.get(tasks["in"], headers=owner)).json() == []


async def test_the_mcp_worker_joins_by_key_and_the_read_reaches_mcp() -> None:
    from mycelium_mcp import server as mcp_server
    from mycelium_mcp import tools_sessions

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        hooks, _ = await _token(c, owner, "cli")
        _, agent_token_id = await _token(c, owner, "mcp")
        opened = await _open(c, hooks, "cc-mcp")
        me = (await c.get("/auth/me", headers=owner)).json()

    org = uuid.UUID(owner["X-Workspace-Id"])
    user = uuid.UUID(str(me["user_id"]))
    reset = mcp_server._PRINCIPAL.set((user, org, uuid.UUID(agent_token_id)))
    try:
        w = await mcp_server.worker_open(
            token="", org_id="", label="cc", join_key=opened["join_key"]
        )
        page = await tools_sessions.TOOLS["sessions_list"](token="", org_id="")
    finally:
        mcp_server._PRINCIPAL.reset(reset)

    assert w["session_id"] == opened["session"]["id"]
    rows = page["sessions"] if isinstance(page, dict) else json.loads(page)["sessions"]
    assert [r["session_id"] for r in rows] == [opened["session"]["id"]]


@pytest.fixture
def _state(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Path]:
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.setenv("MYCELIUM_MACHINE_LABEL", "lab")
    monkeypatch.setenv("CLAUDE_ENV_FILE", str(tmp_path / "env"))
    yield tmp_path


async def test_the_hook_drives_the_real_server_through_a_turn(
    monkeypatch: pytest.MonkeyPatch, _state: Path
) -> None:
    """The CLI's hook, unchanged, against the application: what it sends is
    what the server accepts, and what it reads back is what it sent."""
    from mycelium_cli import session_hook
    from mycelium_cli import session_sync as sync

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        hooks, _ = await _token(c, owner, "cli")
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def bridged(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=hooks) as sc:
                yield sc

        monkeypatch.setattr(sync, "client", bridged)
        monkeypatch.setattr(sync, "logged_in", lambda: True)
        monkeypatch.setattr(session_hook, "_detached", lambda _mode: None)
        # The registry is this machine's; in a test it lists the one session.
        live = sync.agent_host.LiveSession(
            "cc-hook", None, str(_state), "interactive", "busy", None, None
        )  # one literal row
        monkeypatch.setattr(sync.agent_host, "live_sessions", lambda: [live])

        def run(payload: dict[str, Any]) -> str:
            out = io.StringIO()
            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
            monkeypatch.setattr("sys.stdout", out)
            assert session_hook.main([]) == 0
            return out.getvalue()

        base = {"session_id": "cc-hook", "cwd": str(_state)}
        started = await asyncio.to_thread(run, {"hook_event_name": "SessionStart", **base})
        key = (_state / "env").read_text(encoding="utf-8").strip().split("=", 1)[1]
        assert f"join_key='{key}'" in json.loads(started)["hookSpecificOutput"]["additionalContext"]

        await asyncio.to_thread(
            run,
            {"hook_event_name": "Notification", "notification_type": "permission_prompt", **base},
        )
        (row,) = (await c.get("/sessions", headers=owner)).json()["sessions"]
        assert (row["attention"], row["blocked_on"], row["machine"]) == (
            "blocked",
            "permission",
            "lab",
        )

        await asyncio.to_thread(run, {"hook_event_name": "Stop", **base})
        (row,) = (await c.get("/sessions", headers=owner)).json()["sessions"]
        assert row["attention"] == "your_turn"

        await asyncio.to_thread(run, {"hook_event_name": "SessionEnd", **base})
        assert (await c.get("/sessions", headers=owner)).json()["sessions"] == []

    log = _state / "state" / "hooks.log"
    assert not log.exists(), log.read_text(encoding="utf-8")


async def test_multi_harness_sessions_and_workers_surface_capabilities() -> None:
    """Sessions from agy, codex, and gemini_cli open alongside Claude Code,
    and both the sessions page and workers_list (REST and MCP) expose host,
    model, and declared missing capabilities."""
    from mycelium_mcp import server as mcp_server
    from mycelium_mcp import tools_sessions

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        hooks, _ = await _token(c, owner, "cli")
        _, mcp_token_id = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()

        r_agy = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "agy",
                "capabilities": ["lifecycle_events", "context_injection", "usage_export"],
                "host_ref": "agy-conv-1",
                "project": "mycelium",
                "machine": "mulo",
                "model": "gemini-4-neon-high",
                "accepts_messages": False,
            },
        )
        assert r_agy.status_code == 200, r_agy.text
        agy_opened = r_agy.json()

        r_codex = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "codex",
                "capabilities": ["lifecycle_events", "context_injection", "usage_export"],
                "host_ref": "codex-1",
                "project": "humus",
                "machine": "mulo",
                "model": "gpt-5-codex",
            },
        )
        assert r_codex.status_code == 200, r_codex.text

        r_cc = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "claude_code",
                "capabilities": [
                    "live_registry",
                    "lifecycle_events",
                    "context_injection",
                    "wake",
                    "usage_export",
                    "hub_session_id",
                ],
                "host_ref": "cc-relay-1",
                "project": "mycelium",
                "machine": "mulo",
                "accepts_messages": True,
            },
        )
        assert r_cc.status_code == 200, r_cc.text
        cc_opened = r_cc.json()

        # A service the server never heard of opens by declaring itself.
        r_new = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "mystery_host",
                "agent_name": "Mystery <b>Host</b>",
                "capabilities": ["resume", "messages_in_turn"],
                "reported_by": "orchestrator",
                "host_ref": "x-1",
                "accepts_messages": True,
            },
        )
        assert r_new.status_code == 200, r_new.text
        assert r_new.json()["session"]["agent_name"] == "Mystery <b>Host</b>"
        w_new = await c.post(
            "/tasks/workers",
            headers=hooks,
            json={"label": "new-worker", "join_key": r_new.json()["join_key"]},
        )
        assert w_new.json()["host_name"] == "Mystery <b>Host</b>"

        # A malformed key or a capability outside the closed set is refused.
        for bad in ({"agent": "Mystery Host"}, {"agent": "x", "capabilities": ["teleport"]}):
            r_bad = await c.post("/sessions/open", headers=hooks, json={"host_ref": "x-2", **bad})
            assert r_bad.status_code == 422

        # Join one worker to the agy session (inheriting model from session)
        # and one worker to the claude_code session with relay enabled.
        w_agy = await c.post(
            "/tasks/workers",
            headers=hooks,
            json={"label": "agy-worker", "join_key": agy_opened["join_key"]},
        )
        assert w_agy.status_code == 200, w_agy.text
        assert w_agy.json()["host"] == "agy"
        assert w_agy.json()["model"] == "gemini-4-neon-high"
        assert "wake" in w_agy.json()["missing_capabilities"]
        assert "live_registry" in w_agy.json()["missing_capabilities"]

        w_cc = await c.post(
            "/tasks/workers",
            headers=hooks,
            json={
                "label": "cc-worker",
                "join_key": cc_opened["join_key"],
                "model": "claude-opus-5-5",
            },
        )
        assert w_cc.status_code == 200, w_cc.text
        assert w_cc.json()["host"] == "claude_code"
        assert w_cc.json()["missing_capabilities"] == []

        # REST GET /sessions exposes host, model, and missing capabilities per row.
        page = (await c.get("/sessions", headers=owner)).json()
        by_agent = {row["agent"]: row for row in page["sessions"]}
        assert set(by_agent) == {"agy", "codex", "claude_code", "mystery_host"}
        assert by_agent["mystery_host"]["agent_name"] == "Mystery <b>Host</b>"
        assert by_agent["mystery_host"]["missing_capabilities"] == [
            "context_injection",
            "wake",
            "usage_export",
            "hub_session_id",
            "permission_prompts",
        ]
        assert by_agent["agy"]["model"] == "gemini-4-neon-high"
        assert by_agent["agy"]["missing_capabilities"] == [
            "live_registry",
            "wake",
            "hub_session_id",
        ]
        assert by_agent["codex"]["model"] == "gpt-5-codex"
        assert "wake" in by_agent["codex"]["missing_capabilities"]
        assert by_agent["claude_code"]["model"] == "claude-opus-5-5"
        assert by_agent["claude_code"]["missing_capabilities"] == []

        # REST GET /tasks/workers exposes the same metadata.
        rest_workers = (await c.get("/tasks/workers", headers=owner)).json()
        rest_by_label = {w["label"]: w for w in rest_workers}
        assert rest_by_label["agy-worker"]["host"] == "agy"
        assert rest_by_label["agy-worker"]["model"] == "gemini-4-neon-high"
        assert "wake" in rest_by_label["agy-worker"]["missing_capabilities"]

    # MCP workers_list and sessions_list agree with REST.
    org = uuid.UUID(owner["X-Workspace-Id"])
    user = uuid.UUID(str(me["user_id"]))
    reset = mcp_server._PRINCIPAL.set((user, org, uuid.UUID(mcp_token_id)))
    try:
        mcp_workers = await mcp_server.workers_list(token="", org_id="", mine_only=False)
        mcp_page = await tools_sessions.TOOLS["sessions_list"](token="", org_id="")
    finally:
        mcp_server._PRINCIPAL.reset(reset)

    mcp_by_label = {w["label"]: w for w in mcp_workers}
    assert mcp_by_label["agy-worker"]["host"] == "agy"
    assert mcp_by_label["agy-worker"]["model"] == "gemini-4-neon-high"
    assert "wake" in mcp_by_label["agy-worker"]["missing_capabilities"]
    assert mcp_by_label["cc-worker"]["host"] == "claude_code"
    assert mcp_by_label["cc-worker"]["missing_capabilities"] == []

    mcp_rows = (
        mcp_page["sessions"] if isinstance(mcp_page, dict) else json.loads(mcp_page)["sessions"]
    )
    assert {r["agent"] for r in mcp_rows} == {"agy", "codex", "claude_code", "mystery_host"}
    new = next(r for r in mcp_rows if r["agent"] == "mystery_host")
    assert new["agent_name"] == "Mystery <b>Host</b>"
    assert "wake" in new["missing_capabilities"]
    assert mcp_by_label["new-worker"]["host_name"] == "Mystery <b>Host</b>"
