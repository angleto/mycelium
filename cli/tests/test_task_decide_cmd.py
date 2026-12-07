"""``mycelium task decide`` and ``mycelium task waiting`` (offline): a
person's decision about a set of tasks goes to the server as one act with
its reason (docs/adr/0102), and the list of tasks waiting for a person is
read from the server (docs/adr/0104). The API is stubbed with
httpx.MockTransport."""

from __future__ import annotations

import contextlib
import json
from typing import Any

import httpx
from typer.testing import CliRunner

from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.main import app

runner = CliRunner()

_A = "33333333-3333-3333-3333-333333333333"
_B = "44444444-4444-4444-4444-444444444444"


def _stub_client(seen: list[dict[str, Any]], answer: dict[str, Any]):
    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(
            {
                "method": request.method,
                "path": request.url.path,
                "params": dict(request.url.params),
                "body": json.loads(request.content or b"{}"),
            }
        )
        return httpx.Response(200, json=answer)

    @contextlib.contextmanager
    def _cm(*_a, **_k):
        with httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test") as c:
            yield c

    return _cm


def test_decide_sends_every_task_and_the_reason_in_one_act(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(tasks_cmd, "client", _stub_client(seen, {"id": "d-1"}))
    res = runner.invoke(app, ["task", "decide", "wontfix", _A, _B, "-m", "superseded"])
    assert res.exit_code == 0, res.output
    assert seen == [
        {
            "method": "POST",
            "path": "/tasks/decisions",
            "params": {},
            "body": {"kind": "wontfix", "task_ids": [_A, _B], "reason": "superseded"},
        }
    ]
    assert "d-1" in res.output


def test_decide_without_a_reason_is_refused_before_any_call(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    monkeypatch.setattr(tasks_cmd, "client", _stub_client(seen, {}))
    res = runner.invoke(app, ["task", "decide", "wontfix", _A])
    assert res.exit_code != 0
    assert seen == []


def test_waiting_lists_escalations_and_rounds_a_person_closes(monkeypatch) -> None:
    seen: list[dict[str, Any]] = []
    answer = {
        "tasks": [
            {
                "task_id": _A,
                "title": "the round",
                "reasons": [],
                "round_is_a_persons": True,
                "is_archived": False,
            },
            {
                "task_id": _B,
                "title": "the budget",
                "reasons": ["budget"],
                "round_is_a_persons": False,
                "is_archived": True,
            },
        ],
        "total": 3,
        "next_cursor": "abc",
        "truncated": True,
    }
    monkeypatch.setattr(tasks_cmd, "client", _stub_client(seen, answer))
    res = runner.invoke(app, ["task", "waiting", "--limit", "2", "--cursor", "prev"])
    assert res.exit_code == 0, res.output
    assert seen[0]["path"] == "/tasks/waiting-for-person"
    assert seen[0]["params"] == {"limit": "2", "cursor": "prev"}
    assert "round is a person's to close" in res.output
    assert "budget" in res.output and "(archived)" in res.output
    # The page says how many there are and how to read the next one.
    assert "2 of 3 waiting" in res.output and "--cursor abc" in res.output
