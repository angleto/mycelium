"""The CLI's side of verification (docs/adr/0102), against a stubbed API.

What the CLI owns is what it sends: a close names what the state asks for
beyond the check (``--duplicate-of``, ``--decision``), ``task verifier``
names or clears who checks the work, and ``task show`` prints the verifier.
Whether the server accepts it is the server's, tested there.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from typing import Any

import httpx
import pytest
from starlette.requests import Request
from typer.testing import CliRunner

import mycelium_api.main  # noqa: F401  (builds the route scopes derived from operations)
from mycelium_api.app import _make_handler
from mycelium_api.route_scopes import scope_permits
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds import worker as worker_cmd
from mycelium_cli.main import app
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import EXTENSION_SCOPES, SELF_SERVICE_SCOPES

runner = CliRunner()

_TASK = "11111111-1111-1111-1111-111111111111"
_ORIGINAL = "77777777-7777-7777-7777-777777777777"
_COMMENT = "88888888-8888-8888-8888-888888888888"
_VERIFY = "22222222-2222-2222-2222-222222222222"
_DUP = "33333333-3333-3333-3333-333333333333"
_ME = "55555555-5555-5555-5555-555555555555"
_PERSON = "99999999-9999-9999-9999-999999999999"


def _stub(
    cap: dict[str, Any],
    *,
    verifier: dict[str, Any] | None = None,
    scopes: list[str] | None = None,
    refuse: dict[str, MessageCode] | None = None,
):
    """``scopes``: the credential's scope list, judged by the API's own
    route table, so a read is refused exactly when the real API refuses it.
    ``refuse``: a path refused 403 with that code for another reason. A
    refusal is built by the API's own error handler, so its body has the
    shape the real API sends."""

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(request.content) if request.content else None
        cap.setdefault("calls", []).append((request.method, request.url.path, body))
        path = request.url.path
        template = path.replace(_TASK, "{task_id}")
        if scopes is not None and not scope_permits(request.method, template, scopes):
            return _refused(MessageCode.AGENT_SCOPE_DENIED)
        if refuse and path in refuse:
            return _refused(refuse[path])
        if path == f"/tasks/{_TASK}" and request.method == "GET":
            return httpx.Response(
                200,
                json={
                    "id": _TASK,
                    "title": "t",
                    "state": "verify",
                    "state_id": _VERIFY,
                    "priority": 3,
                    "version": 7,
                    **(verifier or {}),
                },
            )
        if path == f"/tasks/{_TASK}/states":
            return httpx.Response(
                200, json=[{"id": _VERIFY, "name": "verify"}, {"id": _DUP, "name": "duplicated"}]
            )
        if path in (f"/tasks/{_TASK}/comments", f"/tasks/{_TASK}/reminders"):
            return httpx.Response(200, json=[])
        if path == "/dependencies/ended":
            # `task show` lists the waits ended on the task (task fe7fa7e7).
            return httpx.Response(200, json={"items": [], "next_cursor": None})
        if path == f"/tasks/{_TASK}/leases" and request.method == "GET":
            return httpx.Response(200, json=[])
        if path == f"/tasks/{_TASK}/leases" and request.method == "POST":
            return httpx.Response(200, json={"holder_worker_id": _ME})
        if path == f"/tasks/{_TASK}/state":
            return httpx.Response(200, json={"id": _TASK, "version": 8})
        if path == "/tasks/verifier":
            named = (body or {}).get("verifier_handle")
            return httpx.Response(
                200,
                json={
                    "task_id": _TASK,
                    "version": 8,
                    "verifier_id": _PERSON if named else None,
                    "verifier_handle": named,
                    "verifier_kind": "user" if named else None,
                },
            )
        return httpx.Response(404, json={"detail": f"unstubbed {request.method} {path}"})

    @contextlib.contextmanager
    def _cm(*_a: Any, **_k: Any):
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test") as c:
            yield c

    return _cm


def _refused(code: MessageCode) -> httpx.Response:
    scope = {"type": "http", "method": "GET", "path": "/", "headers": [], "query_string": b""}
    real = asyncio.run(_make_handler(403)(Request(scope), ForbiddenError(code)))
    return httpx.Response(
        real.status_code,
        content=bytes(real.body),
        headers={"content-type": "application/json"},
    )


def _posts(cap: dict[str, Any]) -> list[tuple[str, Any]]:
    return [(p, b) for m, p, b in cap.get("calls", []) if m == "POST"]


def test_a_close_names_the_duplicate_and_the_decision(monkeypatch) -> None:
    monkeypatch.setenv(worker_cmd.ENV_VAR, _ME)
    cap: dict[str, Any] = {}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap))
    res = runner.invoke(
        app,
        ["task", "to", _TASK, "duplicated", "--duplicate-of", _ORIGINAL, "--decision", _COMMENT],
    )
    assert res.exit_code == 0, res.output
    assert _posts(cap)[-1] == (
        f"/tasks/{_TASK}/state",
        {
            "state_id": _DUP,
            "expected_version": 7,
            "worker_id": _ME,
            "duplicate_of": _ORIGINAL,
            "decision_id": _COMMENT,
        },
    )


def test_a_move_that_names_nothing_sends_nothing_more(monkeypatch) -> None:
    monkeypatch.setenv(worker_cmd.ENV_VAR, _ME)
    cap: dict[str, Any] = {}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap))
    res = runner.invoke(app, ["task", "to", _TASK, "duplicated"])
    assert res.exit_code == 0, res.output
    assert set(_posts(cap)[-1][1]) == {"state_id", "expected_version", "worker_id"}


def test_the_verifier_is_named_by_handle_and_cleared(monkeypatch) -> None:
    cap: dict[str, Any] = {}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap))
    res = runner.invoke(app, ["task", "verifier", _TASK, "angelo"])
    assert res.exit_code == 0, res.output
    assert _posts(cap) == [
        ("/tasks/verifier", {"task_id": _TASK, "expected_version": 7, "verifier_handle": "angelo"})
    ]
    cap.clear()
    res = runner.invoke(app, ["task", "verifier", _TASK, "--clear"])
    assert res.exit_code == 0, res.output
    assert _posts(cap) == [("/tasks/verifier", {"task_id": _TASK, "expected_version": 7})]


def test_a_verifier_and_clear_together_are_refused_before_any_call(monkeypatch) -> None:
    cap: dict[str, Any] = {}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap))
    for args in (["angelo", "--clear"], []):
        res = runner.invoke(app, ["task", "verifier", _TASK, *args])
        assert res.exit_code == 1
    assert "calls" not in cap


def test_show_prints_the_verifier(monkeypatch) -> None:
    cap: dict[str, Any] = {}
    monkeypatch.setattr(
        tasks_cmd,
        "client",
        _stub(
            cap,
            verifier={"verifier_id": _PERSON, "verifier_handle": "angelo", "verifier_kind": "user"},
        ),
    )
    res = runner.invoke(app, ["task", "show", _TASK])
    assert res.exit_code == 0, res.output
    assert "verifier: angelo  (user)" in res.output


@pytest.mark.parametrize(
    "granted",
    [sorted(SELF_SERVICE_SCOPES), list(EXTENSION_SCOPES)],
    ids=["self-service", "extension"],
)
def test_show_still_shows_the_task_to_a_credential_that_can_read_only_tasks(
    monkeypatch, granted: list[str]
) -> None:
    # Seen failing on 7f282351 and before: these scope sets hold tasks:read
    # and none of comments:read, notifications:read, dependencies:read, so
    # the command exited 1 with "403 agent.scope_denied" on the comments read
    # and showed nothing of the task.
    assert scope_permits("GET", "/tasks/{task_id}", granted)
    cap: dict[str, Any] = {}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap, scopes=granted))
    res = runner.invoke(app, ["task", "show", _TASK])
    assert res.exit_code == 0, res.output
    assert "id: " + _TASK in res.output
    for part in ("Comments", "Reminders", "Ended waits"):
        assert f"{part} not shown: this credential may not read them" in res.output, part

    res = runner.invoke(app, ["--json", "task", "show", _TASK])
    assert res.exit_code == 0, res.output
    shown = json.loads(res.output)
    assert shown["task"]["id"] == _TASK
    assert (shown["comments"], shown["reminders"], shown["ended_waits"]) == (None, None, None)
    assert {p["part"] for p in shown["left_out"]} == {"comments", "reminders", "ended_waits"}


def test_show_fails_on_a_refusal_that_is_not_a_missing_scope(monkeypatch) -> None:
    # Only a missing scope is left out: a role refusal is a real failure.
    cap: dict[str, Any] = {}
    refuse = {f"/tasks/{_TASK}/comments": MessageCode.RBAC_ROLE_INSUFFICIENT}
    monkeypatch.setattr(tasks_cmd, "client", _stub(cap, refuse=refuse))
    res = runner.invoke(app, ["task", "show", _TASK])
    assert res.exit_code != 0
    assert "rbac.role_insufficient" in str(res.exception)
