"""What the answer of an /auth route lets a caller deduce (signup: task
f5a8f50a).

Observed on 983e654b: signup looked the address up, wrote and sent the mail
before it answered.
"""

from __future__ import annotations

import json
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from sqlalchemy import event

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, get_engine
from mycelium_core.services import auth
from mycelium_core.services.mailer import OutboundEmail, set_mailer

_PASSWORD = "pw-strong-123"


async def _person() -> tuple[str, uuid.UUID]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        made = await auth.signup(s, email=email, password=_PASSWORD, org_name="W")
    return email, made.user_id


# ---- what the time tells --------------------------------------------------


@pytest.fixture
def order() -> Iterator[list[str]]:
    """What a request does, in order: its statements, its password checks and
    its mails, and ``answered`` where the answer has left whole."""
    seen: list[str] = []

    class Mailer:
        async def send(self, message: OutboundEmail) -> None:
            seen.append("mail")

    def statement(_c: Any, _cur: Any, sql: str, *_: Any) -> None:
        seen.append(sql)

    set_mailer(Mailer())
    engine = get_engine().sync_engine
    event.listen(engine, "before_cursor_execute", statement)
    yield seen
    event.remove(engine, "before_cursor_execute", statement)


async def _post(path: str, body: dict[str, str], order: list[str]) -> int:
    """The request at the level of ASGI: a client sees the answer only once the
    work after it has ended too."""
    status = 0
    sent = json.dumps(body).encode()

    async def receive() -> dict[str, Any]:
        return {"type": "http.request", "body": sent, "more_body": False}

    async def send(message: Any) -> None:
        nonlocal status
        status = message.get("status", status)
        if message["type"] == "http.response.body" and not message.get("more_body"):
            order.append("answered")

    scope = {
        "type": "http",
        "asgi": {"version": "3.0"},
        "http_version": "1.1",
        "method": "POST",
        "path": path,
        "raw_path": path.encode(),
        "root_path": "",
        "scheme": "http",
        "query_string": b"",
        "headers": [(b"content-type", b"application/json"), (b"host", b"t")],
        "client": ("127.0.0.1", 1),
        "server": ("t", 80),
    }
    await app(scope, receive, send)
    return status


@pytest.mark.parametrize(
    ("path", "mails"),
    [("/auth/signup", (1, 1))],
)
async def test_a_mail_route_answers_before_it_looks_the_address_up(
    path: str, mails: tuple[int, int], order: list[str], monkeypatch: pytest.MonkeyPatch
) -> None:
    """So the time it takes is the same for every address, the mail server's
    included."""
    known, _ = await _person()
    monkeypatch.setattr(get_settings(), "require_email_verification", True)
    before = []
    for email, sent in zip((known, f"{uuid.uuid4().hex[:10]}@example.test"), mails, strict=True):
        order.clear()
        body = {"email": email} | ({"password": _PASSWORD} if path == "/auth/signup" else {})
        assert await _post(path, body, order) in (200, 202, 204)
        before.append(order[: order.index("answered")])
        assert order[len(before[-1]) :].count("mail") == sent
    assert before[0] == before[1]
    assert not any("users" in done for done in before[0])
