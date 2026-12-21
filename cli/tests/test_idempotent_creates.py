"""The CLI sends a create under a key and resends it when the outcome is
unknown (task 35f3f3a9, offline).

A create whose answer was lost may have landed. Before this task the CLI sent
no key, so the only safe reaction to a timeout was to tell the person to go
and look. Now every create carries an ``Idempotency-Key`` generated once per
run: a transport failure, a gateway status or the in-flight sibling's 409 is
resent under the SAME key, and anything else is the answer. A key the person
passes with ``--idempotency-key`` makes two runs one create.

Asserted at the network edge (the transport), which is the one place a test
may count calls. Observed failing on 2.6 at c25732d6: ``post_create`` and
``--idempotency-key`` did not exist, and ``task add`` sent no header.
"""

from __future__ import annotations

import contextlib
import json
from collections.abc import Callable, Iterator
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from mycelium_cli.cmds import _common
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.cmds._common import IDEMPOTENCY_HEADER, post_create
from mycelium_cli.http import CLIError
from mycelium_cli.main import app

runner = CliRunner()

Handler = Callable[[httpx.Request], httpx.Response]


@pytest.fixture(autouse=True)
def _no_backoff(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(_common, "CREATE_BACKOFF_S", (0.0, 0.0))


def _scripted(answers: list[httpx.Response | Exception], seen: list[httpx.Request]) -> Handler:
    """Answer each send with the next scripted outcome."""

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        outcome = answers.pop(0)
        if isinstance(outcome, Exception):
            raise outcome
        return outcome

    return handler


def _client(handler: Handler) -> httpx.Client:
    return httpx.Client(transport=httpx.MockTransport(handler), base_url="http://test")


_CREATED = httpx.Response(200, json={"id": "t1", "title": "x"})
_IN_FLIGHT = httpx.Response(
    409, json={"code": "idempotency.in_progress", "message": "still in progress"}
)


def test_a_lost_answer_is_resent_under_the_same_key() -> None:
    seen: list[httpx.Request] = []
    answers: list[httpx.Response | Exception] = [httpx.ReadTimeout("lost"), _CREATED]
    with _client(_scripted(answers, seen)) as c:
        assert post_create(c, "/tasks", json={"title": "x"}) == {"id": "t1", "title": "x"}
    keys = [r.headers[IDEMPOTENCY_HEADER] for r in seen]
    assert len(keys) == 2 and keys[0] == keys[1] and keys[0]


@pytest.mark.parametrize("unsettled", [_IN_FLIGHT, httpx.Response(502), httpx.Response(504)])
def test_an_answer_that_does_not_settle_the_create_is_resent(unsettled: httpx.Response) -> None:
    seen: list[httpx.Request] = []
    with _client(_scripted([unsettled, _CREATED], seen)) as c:
        assert post_create(c, "/tasks", json={"title": "x"})["id"] == "t1"
    assert len(seen) == 2
    assert seen[0].headers[IDEMPOTENCY_HEADER] == seen[1].headers[IDEMPOTENCY_HEADER]


@pytest.mark.parametrize(
    "refusal",
    [
        httpx.Response(422, json={"code": "idempotency.body_mismatch", "message": "other"}),
        httpx.Response(409, json={"code": "task.version_conflict", "message": "stale"}),
        httpx.Response(500, json={"code": "internal", "message": "boom"}),
    ],
)
def test_a_refusal_is_the_answer_and_is_not_resent(refusal: httpx.Response) -> None:
    seen: list[httpx.Request] = []
    with _client(_scripted([refusal], seen)) as c, pytest.raises(CLIError):
        post_create(c, "/tasks", json={"title": "x"})
    assert len(seen) == 1


def test_an_exhausted_create_names_its_key_for_the_rerun() -> None:
    seen: list[httpx.Request] = []
    answers: list[httpx.Response | Exception] = [httpx.ConnectError("down")] * 3
    with _client(_scripted(answers, seen)) as c, pytest.raises(CLIError) as exc:
        post_create(c, "/tasks", json={"title": "x"})
    assert len(seen) == _common.CREATE_ATTEMPTS
    key = seen[0].headers[IDEMPOTENCY_HEADER]
    assert exc.value.hint is not None and f"--idempotency-key {key}" in exc.value.hint


def test_two_runs_are_two_keys_unless_one_is_given() -> None:
    seen: list[httpx.Request] = []
    with _client(_scripted([_CREATED, _CREATED, _CREATED], seen)) as c:
        post_create(c, "/tasks", json={"title": "x"})
        post_create(c, "/tasks", json={"title": "x"})
        post_create(c, "/tasks", json={"title": "x"}, idempotency_key="mine")
    keys = [r.headers[IDEMPOTENCY_HEADER] for r in seen]
    assert keys[0] != keys[1]
    assert keys[2] == "mine"


def test_task_add_sends_the_key_it_was_given(monkeypatch: pytest.MonkeyPatch) -> None:
    seen: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        seen.append(request)
        return httpx.Response(200, json={"id": "abcdef12-0000", "title": "x"})

    @contextlib.contextmanager
    def _cm(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
        with _client(handler) as c:
            yield c

    monkeypatch.setattr(tasks_cmd, "client", _cm)
    res = runner.invoke(
        app, ["--json", "task", "add", "x", "--no-editor", "--idempotency-key", "run-1"]
    )
    assert res.exit_code == 0, res.output
    assert json.loads(res.output)["id"] == "abcdef12-0000"
    assert [r.headers[IDEMPOTENCY_HEADER] for r in seen] == ["run-1"]
