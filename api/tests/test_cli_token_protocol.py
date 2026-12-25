"""The CLI's token is an agent's, and the CLI's own code is enough for it.

``mycelium auth login`` mints an agent token (scope ``cli``, no assistant)
and stores it in a file every process of the user can read. Over REST it is
published as ``human_api`` with the token as subject, which is an agent to
``services.caller`` (docs/adr/0072). Before that, the same token was a
person: it moved tasks it never took, took the owner's exemption and could
rewrite a workflow, and so could every agent on the machine that read the
file.

The moves here run the CLI's real ``tasks._transition`` against the real
app: a synchronous httpx transport hands each request to the ASGI client on
the test's loop. A stub would only repeat what the CLI assumes about the
routes, which is how the first version called ``/workers`` instead of
``/tasks/workers`` with its stubbed tests green.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import shlex
import uuid
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import create_engine, text
from tests_helpers import rest_handoff
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import Client, CLIError
from mycelium_cli.main import app as cli_app
from mycelium_core.config import get_settings


class _Bridge(httpx.BaseTransport):
    """The CLI's synchronous client, served by the app on the test's loop.

    The CLI runs in a worker thread (``asyncio.to_thread``), so blocking on
    the loop's future here does not block the loop."""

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
                "workspace_name": "CLI",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _cli_token(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    """What ``mycelium auth login`` mints and the CLI then sends."""
    r = await c.post("/agent-tokens", headers=owner, json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return {
        "Authorization": f"Bearer {r.json()['raw']}",
        "X-Workspace-Id": owner["X-Workspace-Id"],
    }


async def _worker_open(c: AsyncClient, h: dict[str, str]) -> str:
    r = await c.post("/tasks/workers", headers=h, json={"label": "terminal"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _as_cli(
    monkeypatch: pytest.MonkeyPatch,
    ac: AsyncClient,
    h: dict[str, str],
    *,
    worker: str | None = None,
) -> None:
    loop = asyncio.get_running_loop()

    @contextlib.contextmanager
    def _client(*_a: Any, **_k: Any):
        # The CLI's own client class: it is what puts the shell's worker on
        # a write (``X-Mycelium-Worker``).
        with Client(transport=_Bridge(loop, ac), base_url="http://t", headers=h) as sc:
            sc.worker = worker
            yield sc

    monkeypatch.setattr(tasks_cmd, "client", _client)


async def _move(
    task_id: str, state: str, worker: str | None, report: dict[str, Any] | None = None
) -> str:
    """``mycelium task to <task> <state> [--worker W] [--assert ...]``: "ok",
    or the error."""
    try:
        await asyncio.to_thread(
            tasks_cmd._transition, task_id, target_name=state, worker=worker, report=report
        )
    except CLIError as exc:
        return str(exc)
    return "ok"


async def _held(c: AsyncClient, h: dict[str, str], task_id: str) -> int:
    return len((await c.get(f"/tasks/{task_id}/leases", headers=h)).json())


async def _task(c: AsyncClient, h: dict[str, str]) -> str:
    """A task the CLI's token creates, as the worker a shell opens first: a
    model's credential writes on a task only as one (docs/adr/0115). With what
    done means, or no agent may take it (docs/adr/0124)."""
    worker = {"X-Mycelium-Worker": await _worker_open(c, h)}
    contract = {"assertions": [{"number": 1, "kind": "judgment", "statement": "Done."}]}
    r = await c.post("/tasks", headers=h | worker, json={"title": "t", "contract": contract})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


# The new workspace's Default workflow is todo -> in_progress -> done: no
# checking station, so an agent closes nothing there and the person does.


async def test_without_a_worker_the_server_refuses_the_cli_token() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cli = await _cli_token(c, await _owner(c))
        tid = await _task(c, cli)
        states = (await c.get(f"/tasks/{tid}/states", headers=cli)).json()
        doing = next(s for s in states if s["name"] == "in_progress")
        r = await c.post(
            f"/tasks/{tid}/state",
            headers=cli,
            json={"state_id": doing["id"], "expected_version": 1},
        )
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.lease.required"


async def _add_verify_station(c: AsyncClient, owner: dict[str, str]) -> None:
    """The person gives the Default workflow a checking station, which the
    one a new workspace is born with does not have."""
    wf = next(w for w in (await c.get("/workflows", headers=owner)).json() if w["is_default"])
    states = (await c.get(f"/workflows/{wf['id']}/states", headers=owner)).json()
    edits = [{k: s[k] for k in ("id", "name", "ord", "is_initial", "is_terminal")} for s in states]
    edits.append({"name": "verify", "ord": 10, "checks_work": True})
    pairs = [
        ("todo", "in_progress"),
        ("in_progress", "verify"),
        ("in_progress", "done"),
        ("verify", "done"),
    ]
    r = await c.patch(
        f"/workflows/{wf['id']}",
        headers=owner,
        json={
            "name": wf["name"],
            "states": edits,
            "transitions": [{"from_state": a, "to_state": b} for a, b in pairs],
        },
    )
    assert r.status_code == 204, r.text


async def test_a_cli_worker_moves_its_work_and_another_closes_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        cli = await _cli_token(c, owner)
        _as_cli(monkeypatch, c, cli)
        author = await _worker_open(c, cli)
        checker = await _worker_open(c, cli)
        tid = await _task(c, cli)
        assert await _move(tid, "in_progress", author) == "ok"
        assert await _held(c, cli, tid) == 0
        # The Default workflow has no checking station: what the author left
        # in in_progress is nobody's to close but the person's.
        assert "missing: check_station" in await _move(tid, "done", checker)
        # The checker has written no handoff, so the hold the refused move
        # took is not given back (docs/adr/0125): it ends by itself, within
        # the shortest lease there is.
        (hold,) = (await c.get(f"/tasks/{tid}/leases", headers=cli)).json()
        left = dt.datetime.fromisoformat(hold["expires_at"]) - dt.datetime.now(dt.UTC)
        assert left <= dt.timedelta(seconds=tasks_cmd._MOVE_HOLD_SECONDS)

        await _add_verify_station(c, owner)
        assert "task.handoff_missing" in await _move(tid, "verify", checker)
        await rest_handoff(c, cli, tid, checker)
        assert await _move(tid, "verify", checker) == "ok"
        assert "task.lease.self_verification" in await _move(tid, "done", checker)
        # The refused close gave back the hold it took to try.
        assert await _held(c, cli, tid) == 0
        # Both have passed this task on; a third session checks it.
        third = await _worker_open(c, cli)
        # ``--assert 1:pass``: the one judgment of the task's prose contract
        # (docs/adr/0124).
        passed = {"assertions": [tasks_cmd._assertion("1:pass")]}
        assert await _move(tid, "done", third, passed) == "ok"


async def test_an_expired_hold_of_the_same_worker_is_taken_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """An unreleased lease past its deadline is still listed until the sweep;
    reading it as held made every move fail until then."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cli = await _cli_token(c, await _owner(c))
        _as_cli(monkeypatch, c, cli)
        me = await _worker_open(c, cli)
        tid = await _task(c, cli)
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": me})
        assert r.status_code == 200, r.text
        eng = create_engine(get_settings().database_url_sync)
        try:
            with eng.begin() as conn:
                conn.execute(
                    text(
                        "UPDATE task_leases SET expires_at = now() - interval '5 minutes' "
                        "WHERE task_id = :t AND released_at IS NULL"
                    ),
                    {"t": tid},
                )
        finally:
            eng.dispose()
        assert await _move(tid, "in_progress", me) == "ok"


async def test_a_hold_taken_before_survives_a_refused_move_whatever_the_case_of_the_id(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cli = await _cli_token(c, await _owner(c))
        _as_cli(monkeypatch, c, cli)
        me = await _worker_open(c, cli)
        tid = await _task(c, cli)
        await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": me})
        # todo -> done has no check behind it: refused.
        assert await _move(tid, "done", me.upper()) != "ok"
        assert await _held(c, cli, tid) == 1


async def test_a_closed_worker_is_named_with_the_shell_repair(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cli = await _cli_token(c, await _owner(c))
        _as_cli(monkeypatch, c, cli)
        gone = await _worker_open(c, cli)
        await c.post(f"/tasks/workers/{gone}/close", headers=cli)
        tid = await _task(c, cli)
        with pytest.raises(CLIError) as exc:
            await asyncio.to_thread(
                tasks_cmd._transition, tid, target_name="in_progress", worker=gone
            )
        assert "worker open" in (exc.value.hint or "")
        assert await _held(c, cli, tid) == 0


async def test_the_cli_token_cannot_write_a_workflow() -> None:
    doc = {
        "kind": "mycelium.workflow",
        "version": 1,
        "name": f"imp-{uuid.uuid4().hex[:6]}",
        "states": [
            {"name": "a", "is_initial": True},
            {"name": "b", "is_terminal": True},
        ],
        "transitions": [{"from_state": "a", "to_state": "b"}],
    }
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        r = await c.post("/workflows/import", headers=owner, json=doc)
        assert r.status_code in (200, 201), r.text
        cli = await _cli_token(c, owner)
        doc["name"] = f"imp-{uuid.uuid4().hex[:6]}"
        r = await c.post(
            "/workflows/import", headers={**cli, "X-Workspace-Role": "owner"}, json=doc
        )
        assert r.status_code == 403, r.text


async def test_a_task_made_in_a_terminal_says_how_an_agent_may_take_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The credential of ``mycelium auth login`` is an agent's to the server, so
    a task a person makes with it and no contract is handed to nobody. The
    person reads that when they make it, with a command that, run as printed,
    is the one that was missing. Before, the message named the command without
    the task and without its arguments."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        cli = await _cli_token(c, await _owner(c))
        me = await _worker_open(c, cli)
        _as_cli(monkeypatch, c, cli, worker=me)
        made = await _run("task", "add", "written in a terminal", "--no-editor")
        assert "no agent takes it until it says what done means" in made
        command = next(x for x in made.splitlines() if x.startswith("  mycelium "))
        (tid,) = [t["id"] for t in (await c.get("/tasks", headers=cli)).json()]
        assert "task.contract_missing" in await _move(tid, "in_progress", me)
        assert "contract revision 1" in await _run(*shlex.split(command)[1:])
        assert await _move(tid, "in_progress", me) == "ok"


async def _run(*argv: str) -> str:
    """A command of the CLI in a terminal: what it prints on either stream."""
    done = await asyncio.to_thread(CliRunner().invoke, cli_app, list(argv))
    assert done.exit_code == 0, done.output
    return done.output
