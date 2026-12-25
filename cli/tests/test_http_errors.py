"""How the CLI renders a refusal: which status sends the user to log in.

A 403 used to carry the hint "Run: mycelium auth login". Logging in again
stores the same kind of token, which the server refuses the same act, so
the hint sent the user in a circle. Only a 401, a credential the server does
not accept at all, is a login problem.
"""

from __future__ import annotations

import json

import httpx
import pytest

from mycelium_cli import completion, http, ui
from mycelium_cli.config import Profile
from mycelium_cli.credentials import Credential
from mycelium_cli.http import AuthRequired, CLIError, authed_client, raise_for_response


def _resp(status: int, code: str, message: str) -> httpx.Response:
    return httpx.Response(status, json={"code": code, "message": message})


def test_a_refused_act_names_the_reason_and_not_a_login() -> None:
    msg = "This request is reserved to a person. Make it from the web app."
    with pytest.raises(CLIError) as exc:
        raise_for_response(_resp(403, "agent.person_only", msg))
    assert not isinstance(exc.value, AuthRequired)
    assert exc.value.hint is None
    assert "agent.person_only" in str(exc.value)
    assert "web app" in str(exc.value)


def test_an_unaccepted_credential_still_sends_the_user_to_log_in() -> None:
    with pytest.raises(AuthRequired) as exc:
        raise_for_response(_resp(401, "auth.invalid_token", "Invalid token"))
    assert exc.value.hint == "Run: mycelium auth login"


@pytest.mark.parametrize("tail", [" ", "\n", "è"])
def test_a_token_no_request_can_carry_is_a_login_problem_of_every_command(tail: str) -> None:
    """Every command's client is made in one place. Seen failing on
    05d75ab6: httpx's own error came out, and from a server that answers its
    text quotes the header, token included."""
    cred = Credential(token=f"mycelium_at_SECRET{tail}")
    with pytest.raises(AuthRequired) as exc, authed_client("http://127.0.0.1:9/api", cred) as c:
        c.get("/tasks")
    assert exc.value.hint == "Run: mycelium auth login"
    assert "SECRET" not in str(exc.value)
    # Completion offers nothing, and does not print into the person's shell.
    assert completion._fetch_ids(Profile(base_url="http://127.0.0.1:9/api"), cred, "/tasks") == []


def test_an_address_is_shown_without_its_query() -> None:
    shown = http.address("https://host.example/api?key=hunter2#hunter2")
    assert shown == "https://host.example/api"


@pytest.mark.parametrize(
    "base_url",
    [
        "http://me:hunter2@host.example/api",
        "http://me:hunter2@host.example",
        "http://hunter2@host.example/api",
        "http://me:12/hunter2@host.example/api",
        "http://me:12?hunter2@host.example/api",
        "http://me:12#hunter2@host.example/api",
        "http://hunter2/x@host.example/api",
        "https://https://me:hunter2@host.example/api",
        "http://host.example/x@hunter2/api",
    ],
)
def test_an_address_with_a_user_in_it_is_refused_and_not_shown(base_url: str) -> None:
    """Seen failing on b1a072a4, where one whose password was not escaped was
    taken for an address and shown with what it held before a ``?`` or a
    ``#``, and on 43441f6e, where one with a user was taken and the server
    then answered 401: the token was never sent."""
    with pytest.raises(CLIError) as refused:
        http.address(base_url)
    assert "hunter2" not in f"{refused.value} {refused.value.hint}"
    assert "take out the user and the password" in str(refused.value.hint)


def test_a_refusal_is_shown_in_a_few_lines() -> None:
    """A proxy answers a page of its own, and all of it would be printed."""
    page = httpx.MockTransport(lambda _: httpx.Response(502, text="x" * 5000))
    with (
        httpx.Client(transport=page, base_url="https://host.example/api") as client,
        pytest.raises(CLIError) as refused,
    ):
        http.read_object(client, "/buildinfo")
    assert 0 < len(str(refused.value)) <= 300


def test_a_token_the_server_quotes_in_part_is_not_shown() -> None:
    """Seen failing on b1a072a4, which looked for the whole of it."""
    token = "mycelium_at_" + "S" * 40
    said = httpx.MockTransport(
        lambda _: httpx.Response(403, json={"detail": f"no token {token[:36]}..."})
    )
    with (
        httpx.Client(
            transport=said,
            base_url="https://host.example/api",
            headers={"Authorization": f"Bearer {token}"},
        ) as client,
        pytest.raises(CLIError) as refused,
    ):
        http.read_object(client, "/agent/self")
    assert "SSSS" not in str(refused.value)


def test_a_failure_is_words_and_not_markup(capsys: pytest.CaptureFixture[str]) -> None:
    """Every command ends in ``fail`` with what the server said. Seen failing
    on b1a072a4: a ``MarkupError`` in both forms, and a terminal's control
    characters printed as they came."""
    ui.fail("not on [/this] route \x1b[2J", hint="see [bold]")
    said = capsys.readouterr().err
    assert "[/this]" in said
    assert "[bold]" in said
    assert "\x1b[2J" not in said
    ui.set_json_mode(True)
    try:
        message = "not on [/this] route " + "word " * 60
        ui.fail(message)
    finally:
        ui.set_json_mode(False)
    assert json.loads(capsys.readouterr().err)["error"] == message
