"""A reading of verification as a script (task 80a7b696): the moves of a
task, the checks of a workspace and the history of possessions, read over
REST, MCP and the CLI with no call per task.

What a reading needs from these reads, and what is asserted: every row of
the window and no other (since inclusive, until exclusive, the filters by
state and kind), pages that neither repeat nor skip a row, and the
workspace boundary: one workspace never reads another's moves or checks.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import importlib.util
import json
import sys
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    SHA,
    _Bridge,
    _call,
    _cli_token,
    _into_station,
    _owner,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.ui import set_json_mode
from mycelium_mcp import tools_tasks
from mycelium_mcp.server import task_leases_list

_READING = Path(__file__).resolve().parents[2] / "scripts" / "verification_wait.py"
FAR = "2999-01-01T00:00:00+00:00"
LONG_AGO = "2000-01-01T00:00:00+00:00"


async def _checked_once(
    c: AsyncClient,
) -> tuple[dict[str, str], dict[str, str], dict[str, Any], str]:
    """A workspace whose task went into verify and was sent back by a worker:
    moves, a take, and one check on record."""
    owner = await _owner(c)
    states = await _station_workflow(c, owner)
    cli = await _cli_token(c, owner)
    worker = (await c.post("/tasks/workers", headers=cli, json={"label": "checker"})).json()["id"]
    tid = await _task(c, owner)
    await _into_station(c, owner, states, tid)
    assert (
        await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
    ).is_success
    r = await _to(
        c, cli, tid, states["todo"]["id"], worker_id=worker, report={"sha": SHA, "cause": "gate"}
    )
    assert r.status_code == 200, r.text
    return owner, cli, states, tid


def _shape(rows: list[dict[str, Any]]) -> list[tuple[str, str | None, str | None]]:
    return sorted((r["kind"], r["from_state"], r["into_state"]) for r in rows)


async def test_rest_reads_the_moves_of_a_window_and_pages_them_whole() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _cli, states, tid = await _checked_once(c)
        got = await c.get("/tasks/moves", headers=owner, params={"task_id": tid})
        assert got.status_code == 200, got.text
        rows = got.json()["items"]
        assert _shape(rows) == sorted(
            [
                ("move", "todo", "in_progress"),
                ("move", "in_progress", "verify"),
                ("take", "verify", "verify"),
                ("move", "verify", "todo"),
            ]
        ), rows
        stamps = [r["moved_at"] for r in rows]
        assert stamps == sorted(stamps)
        # A take records the state it was taken in as both ends; the exit is the move.
        out_of_station = [r for r in rows if r["kind"] == "move" and r["from_state"] == "verify"]
        assert [r["from_station"] for r in out_of_station] == [True]

        into = await c.get(
            "/tasks/moves", headers=owner, params={"into_state_id": states["verify"]["id"]}
        )
        assert _shape(into.json()["items"]) == sorted(
            [("move", "in_progress", "verify"), ("take", "verify", "verify")]
        )
        takes = await c.get("/tasks/moves", headers=owner, params={"kind": "take"})
        assert [r["kind"] for r in takes.json()["items"]] == ["take"]
        assert (
            await c.get("/tasks/moves", headers=owner, params={"kind": "teleport"})
        ).status_code == 422

        # The window: since inclusive, until exclusive, both at a row's instant.
        first = rows[0]["moved_at"]
        assert (await c.get("/tasks/moves", headers=owner, params={"since": FAR})).json()[
            "items"
        ] == []
        upto = await c.get("/tasks/moves", headers=owner, params={"until": first})
        assert upto.json()["items"] == []
        since = await c.get("/tasks/moves", headers=owner, params={"since": first})
        assert len(since.json()["items"]) == len(rows)

        # One row a page: every row once, in the same order, then no cursor.
        paged: list[dict[str, Any]] = []
        params: dict[str, Any] = {"task_id": tid, "limit": 1}
        for _ in range(len(rows) + 1):
            page = (await c.get("/tasks/moves", headers=owner, params=params)).json()
            paged.extend(page["items"])
            if page["next_cursor"] is None:
                assert page["truncated"] is False
                break
            assert page["truncated"] is True
            params["cursor"] = page["next_cursor"]
        else:
            pytest.fail(f"paging did not end after {len(rows) + 1} pages: {paged}")
        assert [r["id"] for r in paged] == [r["id"] for r in rows]
        bad = await c.get("/tasks/moves", headers=owner, params={"cursor": "not-a-cursor"})
        assert bad.status_code in (400, 422), bad.text


async def test_rest_reads_the_checks_of_the_workspace_and_the_history_of_possessions() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _cli, _states, tid = await _checked_once(c)
        log = (await c.get("/tasks/check-log", headers=owner, params={"since": LONG_AGO})).json()
        assert [(x["task_id"], x["outcome"], x["cause"]) for x in log["items"]] == [
            (tid, "todo", "gate")
        ]
        empty = await c.get("/tasks/check-log", headers=owner, params={"since": FAR})
        assert empty.json()["items"] == []

        history = {"include_released": "true"}
        all_ = (await c.get("/tasks/leases", headers=owner, params=history)).json()
        assert [x["task_id"] for x in all_] == [tid]
        later = await c.get("/tasks/leases", headers=owner, params={**history, "since": FAR})
        assert later.json() == []
        one = await c.get(f"/tasks/{tid}/leases", headers=owner, params={**history, "since": FAR})
        assert one.json() == []
        one = await c.get(
            f"/tasks/{tid}/leases", headers=owner, params={**history, "since": LONG_AGO}
        )
        assert len(one.json()) == 1


async def test_a_workspace_never_reads_another_workspaces_moves_or_checks() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner_a, _cli, _states, tid = await _checked_once(c)
        other = await _owner(c)
        moves = (await c.get("/tasks/moves", headers=other)).json()["items"]
        assert all(r["task_id"] != tid for r in moves)
        assert moves == []
        named = await c.get("/tasks/moves", headers=other, params={"task_id": tid})
        assert named.json()["items"] == []
        assert (await c.get("/tasks/check-log", headers=other)).json()["items"] == []
        leases = await c.get("/tasks/leases", headers=other, params={"include_released": "true"})
        assert leases.json() == []


async def test_mcp_reads_the_same_rows() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner_a, cli, _states, tid = await _checked_once(c)
    raw = cli["Authorization"].split(" ", 1)[1]
    async with as_agent(raw):
        moves = await tools_tasks.TOOLS["task_moves"](token="", org_id="", task_id=tid)
        log = await tools_tasks.TOOLS["task_check_log"](token="", org_id="", since=LONG_AGO)
        held = await task_leases_list(token="", org_id="", include_released=True, since=LONG_AGO)
        none = await task_leases_list(token="", org_id="", include_released=True, since=FAR)
        naive = await _call(
            task_leases_list, token="", org_id="", include_released=True, since="2026-12-01T00:00"
        )
    assert [x["task_id"] for x in held["items"]] == [tid] and none["items"] == []
    assert naive == "operation.invalid_argument", naive
    assert len(moves["items"]) == 4 and moves["next_cursor"] is None, moves
    assert [(x["task_id"], x["outcome"]) for x in log["items"]] == [(tid, "todo")]


@pytest.fixture
def _json_cli() -> Iterator[CliRunner]:
    set_json_mode(True)
    try:
        yield CliRunner()
    finally:
        set_json_mode(False)


async def test_the_cli_reads_them_as_json_a_script_can_use(
    monkeypatch: pytest.MonkeyPatch, _json_cli: CliRunner
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner_a, cli, states, tid = await _checked_once(c)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)

        def run(*args: str) -> Any:
            got = _json_cli.invoke(tasks_cmd.app, list(args), catch_exceptions=False)
            assert got.exit_code == 0, got.output
            return json.loads(got.stdout)

        moves = await asyncio.to_thread(run, "moves", tid)
        verify_exits = await asyncio.to_thread(
            run,
            "moves",
            "--from-state",
            states["verify"]["id"],
            "--kind",
            "move",
            "--since",
            LONG_AGO,
        )
        log = await asyncio.to_thread(run, "check-log", "--since", LONG_AGO)
        history = await asyncio.to_thread(run, "leases", tid, "--history")
        none_later = await asyncio.to_thread(run, "leases", "--history", "--since", FAR)
    assert len(moves) == 4
    assert [(r["from_state"], r["into_state"]) for r in verify_exits] == [("verify", "todo")]
    assert [(x["task_id"], x["outcome"]) for x in log] == [(tid, "todo")]
    assert [x["holder_label"] for x in history] == ["checker"]
    assert none_later == []
    assert dt.datetime.fromisoformat(moves[0]["moved_at"]).tzinfo is not None

    # The committed reading runs on exactly this output.
    spec = importlib.util.spec_from_file_location("verification_wait", _READING)
    assert spec and spec.loader
    reading = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = reading
    spec.loader.exec_module(reading)
    found = reading.stays(moves, log, "verify")
    assert [(s.left_into, s.left_by_class, s.checks) for s in found] == [("todo", "agent", 1)]
    assert found[0].first_checker_take is not None
