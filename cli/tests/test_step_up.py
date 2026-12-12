"""A person's write the server holds for their passkey (docs/adr/0112, task
6568cd4d): the CLI shows the link, waits for the approval, and sends the
same request once more with the step-up's id; it runs then, once.

The server is faked with ``httpx.MockTransport`` answering as
``api/src/mycelium_api/step_up_gate.py`` and ``routers/step_up.py`` do:
403 ``step_up.required`` with ``params``, ``GET /step-up/{id}`` with a
status, and the held request run when it comes back carrying the header.
The fake compares what it held with what comes back byte for byte, which is
what the server's act digest does.
"""

from __future__ import annotations

import contextlib
import datetime as dt
from collections.abc import Iterator
from dataclasses import dataclass, field
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from mycelium_cli import http as http_mod
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import (
    STEP_UP_HEADER,
    Client,
    CLIError,
    StepUpNotApproved,
    raise_for_response,
)
from mycelium_cli.main import app

_ID = "55555555-5555-5555-5555-555555555555"
_URL = f"https://app.test/step-up/{_ID}"
_WS = "66666666-6666-6666-6666-666666666666"
_AUTHORITY = ("x-workspace-id", "x-admin-mode", "x-workspace-role")


@dataclass(frozen=True)
class Sent:
    """A request as it reached the server, with the bytes of its body."""

    request: httpx.Request
    body: bytes


def _refusal(expires: dt.datetime) -> httpx.Response:
    return httpx.Response(
        403,
        json={
            "code": "step_up.required",
            "detail": "This act is reserved to you.",
            "correlation_id": "c-1",
            "params": {
                "step_up_id": _ID,
                "approve_url": _URL,
                "expires_at": expires.isoformat(),
                "options": {"challenge": "x"},
            },
        },
    )


@dataclass
class FakeServer:
    """Holds the first write, answers the polls from ``statuses`` in turn
    (the last one repeats), and runs a write carrying the header only when
    it is the held act and the act is approved; otherwise it holds it
    again, as the server does when the claimed approval does not match."""

    statuses: list[str]
    refuse_resend: bool = False
    held: tuple[str, str, bytes, tuple[str | None, ...]] | None = None
    writes: list[Sent] = field(default_factory=list)
    polls: int = 0

    def handler(self, request: httpx.Request, body: bytes) -> httpx.Response:
        if request.method == "GET" and request.url.path == f"/api/step-up/{_ID}":
            status = self.statuses[min(self.polls, len(self.statuses) - 1)]
            self.polls += 1
            return httpx.Response(200, json={"id": _ID, "status": status})
        self.writes.append(Sent(request, body))
        # A client that resends without end is a defect this suite must see
        # as a failure, not as a hang.
        assert len(self.writes) <= 3, "the CLI keeps resending the act"
        act = (
            request.method,
            str(request.url),
            body,
            tuple(request.headers.get(h) for h in _AUTHORITY),
        )
        expires = dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10)
        claimed = request.headers.get(STEP_UP_HEADER)
        if claimed is None:
            self.held = act
            return _refusal(expires)
        approved = self.statuses[min(self.polls, len(self.statuses)) - 1] == "approved"
        if self.refuse_resend or claimed != _ID or not approved or act != self.held:
            return _refusal(expires)
        return httpx.Response(201, json={"id": "d-1"})


class _Wire(httpx.BaseTransport):
    """Consumes the request body as a socket does, from its stream, without
    leaving the bytes on the request; ``httpx.MockTransport`` reads them
    into it, which would hide a client that never buffered what it must
    send twice."""

    def __init__(self, server: FakeServer) -> None:
        self.server = server

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        assert isinstance(request.stream, httpx.SyncByteStream)
        body = b"".join(request.stream)
        return self.server.handler(request, body)


def _client(server: FakeServer) -> Client:
    c = Client(
        transport=_Wire(server),
        base_url="http://test/api",
        headers={"X-Workspace-Id": _WS, "X-Admin-Mode": "1", "X-Workspace-Role": "owner"},
    )
    c.step_up_poll = 0
    return c


def test_an_approved_act_is_sent_again_once_identical_with_the_header(capsys) -> None:
    server = FakeServer(statuses=["waiting", "waiting", "approved"])
    with _client(server) as c:
        resp = c.post("/tasks/x/decide?force=1", content=b'{"kind": "wontfix",  "z": 1}')
    assert resp.status_code == 201, resp.text
    assert len(server.writes) == 2
    first, again = server.writes
    assert again.body == first.body == b'{"kind": "wontfix",  "z": 1}'
    assert str(again.request.url) == str(first.request.url)
    assert str(first.request.url) == "http://test/api/tasks/x/decide?force=1"
    for h in _AUTHORITY:
        assert again.request.headers.get(h) == first.request.headers.get(h) is not None
    assert STEP_UP_HEADER.lower() not in first.request.headers
    assert again.request.headers[STEP_UP_HEADER] == _ID
    assert server.polls == 3
    err = capsys.readouterr().err
    assert "needs your passkey" in err
    assert f"Approve it at: {_URL}" in err
    assert "(expires " in err


def test_an_upload_is_sent_again_as_the_same_bytes() -> None:
    """A multipart body streams from an open file; the request sent again
    must be the bytes the server held, boundary included."""
    server = FakeServer(statuses=["approved"])
    with _client(server) as c:
        resp = c.post("/notes/n/attachments", files={"file": ("a.txt", b"hello", "text/plain")})
    assert resp.status_code == 201, resp.text
    first, again = server.writes
    assert again.body == first.body
    assert b"hello" in again.body
    assert again.request.headers["content-type"] == first.request.headers["content-type"]


def test_a_body_streamed_once_is_sent_again_as_the_same_bytes() -> None:
    """A body from a generator can be read once; the CLI keeps what it sent."""
    server = FakeServer(statuses=["approved"])
    with _client(server) as c:
        resp = c.post("/tasks/x/decide", content=iter([b'{"a":', b" 1}"]))
    assert resp.status_code == 201, resp.text
    first, again = server.writes
    assert again.body == first.body == b'{"a": 1}'


@pytest.mark.parametrize(
    ("status", "words"),
    [
        ("expired", "expired before your passkey approved it"),
        ("used", "spent by another request"),
    ],
)
def test_an_act_not_approved_is_not_sent_again(status: str, words: str) -> None:
    server = FakeServer(statuses=["waiting", status])
    with _client(server) as c, pytest.raises(StepUpNotApproved) as exc:
        c.post("/tasks/x/decide", json={"kind": "wontfix"})
    assert words in str(exc.value)
    assert _ID in str(exc.value)
    assert len(server.writes) == 1


def test_a_state_the_cli_does_not_know_stops_the_wait() -> None:
    server = FakeServer(statuses=["archived"])
    with _client(server) as c, pytest.raises(StepUpNotApproved, match="does not know"):
        c.post("/tasks/x/decide", json={})
    assert len(server.writes) == 1


def test_a_refused_resend_is_the_answer_and_not_a_second_wait() -> None:
    server = FakeServer(statuses=["approved"], refuse_resend=True)
    with _client(server) as c:
        resp = c.post("/tasks/x/decide", json={"kind": "wontfix"})
    assert len(server.writes) == 2
    assert server.polls == 1
    with pytest.raises(CLIError, match=r"step_up\.required"):
        raise_for_response(resp)


def test_ctrl_c_while_waiting_stops_cleanly(monkeypatch) -> None:
    def interrupted(_s: float) -> None:
        raise KeyboardInterrupt

    monkeypatch.setattr(http_mod.time, "sleep", interrupted)
    server = FakeServer(statuses=["waiting"])
    with _client(server) as c, pytest.raises(StepUpNotApproved, match="stopped waiting"):
        c.post("/tasks/x/decide", json={})
    assert len(server.writes) == 1


def test_a_read_is_never_held() -> None:
    """The server holds writes only; a 403 on a read is rendered as is."""
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return _refusal(dt.datetime.now(dt.UTC) + dt.timedelta(minutes=10))

    with Client(transport=httpx.MockTransport(handler), base_url="http://test") as c:
        resp = c.get("/tasks")
    assert resp.status_code == 403
    assert len(calls) == 1


def test_without_a_passkey_the_person_is_told_where_to_register_one() -> None:
    detail = (
        "This act is reserved to you and is approved with a passkey, and you have none: "
        "register one in the web app, Settings, Passkeys."
    )
    calls: list[httpx.Request] = []

    def handler(request: httpx.Request) -> httpx.Response:
        calls.append(request)
        return httpx.Response(403, json={"code": "step_up.passkey_none", "detail": detail})

    with Client(transport=httpx.MockTransport(handler), base_url="http://test") as c:
        resp = c.post("/tasks/x/decide", json={})
    assert len(calls) == 1
    with pytest.raises(CLIError) as exc:
        raise_for_response(resp)
    assert "step_up.passkey_none" in str(exc.value)
    assert "Settings, Passkeys" in str(exc.value)


def _command_client(server: FakeServer) -> Any:
    @contextlib.contextmanager
    def _cm(*_a: Any, **_k: Any) -> Iterator[Client]:
        with _client(server) as c:
            yield c

    return _cm


_A = "33333333-3333-3333-3333-333333333333"


def test_a_command_waits_for_the_approval_and_succeeds(monkeypatch) -> None:
    server = FakeServer(statuses=["waiting", "approved"])
    monkeypatch.setattr(tasks_cmd, "client", _command_client(server))
    res = CliRunner().invoke(app, ["task", "decide", "wontfix", _A, "-m", "superseded"])
    assert res.exit_code == 0, res.output
    assert len(server.writes) == 2


def test_a_command_whose_act_expired_exits_non_zero(monkeypatch) -> None:
    server = FakeServer(statuses=["expired"])
    monkeypatch.setattr(tasks_cmd, "client", _command_client(server))
    res = CliRunner().invoke(app, ["task", "decide", "wontfix", _A, "-m", "superseded"])
    assert res.exit_code != 0
    assert isinstance(res.exception, StepUpNotApproved)
    assert len(server.writes) == 1
