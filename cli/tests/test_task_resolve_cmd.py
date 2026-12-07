"""``mycelium task resolve`` (offline): the decision on one reason a task
waits for. An escalation is one reason and several may be open (ADR-0104):
``--reason`` names the one decided and goes in the body; left out, the body
names none and the server takes the only one open. The API is stubbed with
httpx.MockTransport."""

from __future__ import annotations

import contextlib
import json

import httpx
from typer.testing import CliRunner

from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.main import app

runner = CliRunner()

_TASK = "33333333-3333-3333-3333-333333333333"


def _stub_client(seen: list[dict]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append({"path": request.url.path, "body": json.loads(request.content or b"{}")})
        return httpx.Response(200, json={"id": "e-1"})

    @contextlib.contextmanager
    def _cm(*_a, **_k):
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test") as c:
            yield c

    return _cm


def test_resolve_names_the_reason_decided(monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(tasks_cmd, "client", _stub_client(seen))
    res = runner.invoke(app, ["task", "resolve", _TASK, "Split it.", "--reason", "scope"])
    assert res.exit_code == 0, res.output
    assert seen == [
        {
            "path": "/tasks/escalation/resolve",
            "body": {"task_id": _TASK, "resolution": "Split it.", "reason": "scope"},
        }
    ]


def test_resolve_without_a_reason_names_none(monkeypatch) -> None:
    seen: list[dict] = []
    monkeypatch.setattr(tasks_cmd, "client", _stub_client(seen))
    res = runner.invoke(app, ["task", "resolve", _TASK, "Split it."])
    assert res.exit_code == 0, res.output
    assert seen[-1]["body"] == {"task_id": _TASK, "resolution": "Split it."}
