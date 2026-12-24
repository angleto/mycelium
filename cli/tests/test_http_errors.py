"""How the CLI renders a refusal: which status sends the user to log in.

A 403 used to carry the hint "Run: mycelium auth login". Logging in again
stores the same kind of token, which the server refuses the same act, so
the hint sent the user in a circle. Only a 401, a credential the server does
not accept at all, is a login problem.
"""

from __future__ import annotations

import httpx
import pytest

from mycelium_cli import completion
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
