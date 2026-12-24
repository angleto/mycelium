"""One text at a session's start, whatever door it comes through
(docs/adr/0127): the hook on every host that has one, ``whoami``, the route
and the command, each against the real application.

The composition is tested in core/tests/test_startup_context.py. What is
pinned here is that no surface writes a text of its own, cuts the server's,
or answers a question nobody asked, and that ``whoami`` called with nothing
is what it was.

Observed failing on 2026-12-19, each mutation applied alone:
``context_for_agent`` adding a sentence about the work to the composition
(the hook test, on each host); ``whoami`` keeping ``open_tasks`` beside the
composition (the MCP test); ``whoami`` composing without asking the scope
(the scope test).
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
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from test_sessions_surfaces import _Bridge, _owner, _token  # type: ignore[import-not-found]
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli import session_hook
from mycelium_cli import session_sync as sync
from mycelium_cli.cmds import auth as auth_cmd
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_mcp import server as mcp_server


async def _site(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    """The project ``humus`` with two tasks to take; the titles' ids."""
    r = await c.post("/projects", headers=owner, json={"name": "humus"})
    assert r.is_success, r.text
    ids = {}
    for title in ("first", "second"):
        t = await c.post(
            "/tasks",
            headers=owner,
            json={"title": title, "description": f"Do the {title}.", "tag_ids": [r.json()["id"]]},
        )
        assert t.is_success, t.text
        ids[title] = str(t.json()["id"])
    return ids


async def _start(c: AsyncClient, h: dict[str, str], **params: str) -> httpx.Response:
    return await c.get("/sessions/start-context", headers=h, params=params)


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    """No model in a test: the tasks' memory is recalled with the fake one."""
    set_embedder_override(FakeEmbedder)
    yield
    set_embedder_override(None)


@contextlib.contextmanager
def _as_mcp(me: dict[str, Any], owner: dict[str, str], token_id: str) -> Iterator[None]:
    reset = mcp_server._PRINCIPAL.set(
        (uuid.UUID(me["user_id"]), uuid.UUID(owner["X-Workspace-Id"]), uuid.UUID(token_id))
    )
    try:
        yield
    finally:
        mcp_server._PRINCIPAL.reset(reset)


@pytest.fixture
def _machine(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """This machine's state, and the repository the session starts in."""
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "cfg"))
    monkeypatch.delenv("CLAUDE_ENV_FILE", raising=False)
    repo = tmp_path / "humus"
    repo.mkdir()
    return repo


@pytest.mark.parametrize("host", ["claude_code", "codex", "gemini_cli"])
async def test_every_door_gives_the_same_text(
    host: str, monkeypatch: pytest.MonkeyPatch, _machine: Path
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        ids = await _site(c, owner)
        hooks, _ = await _token(c, owner, "cli")
        _, mcp_token = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def bridged(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=hooks) as sc:
                yield sc

        monkeypatch.setattr(sync, "client", bridged)
        monkeypatch.setattr(sync, "logged_in", lambda: True)
        monkeypatch.setattr(session_hook, "_detached", lambda *_a, **_k: None)
        monkeypatch.setattr(auth_cmd, "client", bridged)

        def hook() -> str:
            out = io.StringIO()
            payload = {
                "hook_event_name": "SessionStart",
                "session_id": "h-1",
                "cwd": str(_machine),
                "source": "startup",
            }
            monkeypatch.setattr("sys.stdin", io.StringIO(json.dumps(payload)))
            monkeypatch.setattr("sys.stdout", out)
            assert session_hook.main(["--host", host]) == 0
            return str(json.loads(out.getvalue())["hookSpecificOutput"]["additionalContext"])

        injected = await asyncio.to_thread(hook)
        (row,) = (await c.get("/sessions", headers=owner)).json()["sessions"]
        of_session = await _start(c, hooks, session_id=row["session_id"])
        of_project = await _start(c, hooks, project="humus")
        with _as_mcp(me, owner, mcp_token):
            asked = await mcp_server.whoami(project="humus", role="implement")
        printed = await asyncio.to_thread(
            CliRunner().invoke, auth_cmd.app, ["whoami", "--project", "humus"]
        )

    assert of_session.is_success and of_project.is_success, (of_session.text, of_project.text)
    text = of_project.json()["text"]
    assert all(f"@{i[:8]}" in text for i in ids.values())
    assert of_session.json()["text"] == text
    assert asked["start_context"] == of_project.json()
    assert printed.output == text + "\n", printed.output
    # The join key is this machine's to say; after it, the server's text and
    # not a word of the hook's about the work.
    registered, _, rest = injected.partition("\n\n")
    assert rest == text
    assert "join_key=" in registered
    assert "task" not in registered.replace("the tasks you hold show on this session's row", "")
    log = _machine.parent / "state" / "hooks.log"
    assert not log.exists(), log.read_text(encoding="utf-8")


async def test_whoami_answers_what_it_is_asked() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        await _site(c, owner)
        _, token = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()
        with _as_mcp(me, owner, token):
            bare = await mcp_server.whoami()
            started = await mcp_server.whoami(project="humus", role="verify")
            with pytest.raises(DomainError) as alone:
                await mcp_server.whoami(role="verify")
            with pytest.raises(DomainError) as unknown:
                await mcp_server.whoami(project="humus", role="chief")

    assert "start_context" not in bare
    assert isinstance(bare["open_tasks"], list)
    assert isinstance(bare["memory_lane"]["recall"], list)
    assert started["start_context"]["role"] == "verify"
    # Not asked for, so not answered with an empty list that says "none".
    assert "open_tasks" not in started
    assert "recall" not in started["memory_lane"]
    assert set(bare) - set(started) == {"open_tasks"}
    assert alone.value.code is MessageCode.STARTUP_SUBJECT_REQUIRED
    assert unknown.value.code is MessageCode.STARTUP_ROLE_UNKNOWN


async def test_an_assistant_that_may_not_read_tasks_is_told_so() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        await _site(c, owner)
        _, token = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()
        scope = mcp_server._PRINCIPAL_SCOPE.set(("notes:read",))
        try:
            with _as_mcp(me, owner, token):
                got = await mcp_server.whoami(project="humus")
        finally:
            mcp_server._PRINCIPAL_SCOPE.reset(scope)
    assert "start_context" not in got
    assert any("start_context" in w for w in got["withheld"]), got


async def test_the_route_wants_one_subject_and_a_known_role() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        await _site(c, owner)
        hooks, _ = await _token(c, owner, "cli")
        for params in ({}, {"project": "humus", "session_id": str(uuid.uuid4())}):
            r = await _start(c, hooks, **params)
            assert (r.status_code, r.json()["code"]) == (422, "startup.subject_required"), r.text
        assert (await _start(c, hooks, project="humus", role="chief")).status_code == 422
        # Somebody else's session, or none: not found, with nothing about it.
        assert (await _start(c, hooks, session_id=str(uuid.uuid4()))).status_code == 404


async def test_the_start_says_the_scope_the_calls_it_names_need() -> None:
    """The start context is given to whoever may list tasks, and its lines
    name calls that ask for more: the scope each needs stands beside the
    text, with the tools that ask for it, and only the ones the caller has
    not. With ``list_tasks`` allowed and nothing said, the reader learned it
    from the refusal of the call it was told to make (task 0fa73a5c)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        ids = await _site(c, owner)
        for task_id in ids.values():
            r = await c.get(f"/tasks/{task_id}", headers=owner)
            r = await c.patch(
                f"/tasks/{task_id}",
                headers=owner,
                json={
                    "description": "what to do " * 4_000,
                    "expected_version": r.json()["version"],
                },
            )
            assert r.is_success, r.text
        _, token = await _token(c, owner, "mcp")
        me = (await c.get("/auth/me", headers=owner)).json()
        got = {}
        for scopes in (("tasks:read",), ("tasks:read", "search:read"), None):
            scope = mcp_server._PRINCIPAL_SCOPE.set(scopes)  # type: ignore[arg-type]
            try:
                with _as_mcp(me, owner, token):
                    got[scopes] = (await mcp_server.whoami(project="humus"))["start_context"]
            finally:
                mcp_server._PRINCIPAL_SCOPE.reset(scope)
    named = {s: g.get("needs", {}) for s, g in got.items()}
    assert named == {
        ("tasks:read",): {"search:read": ["memory_search"]},
        ("tasks:read", "search:read"): {},
        None: {},
    }
