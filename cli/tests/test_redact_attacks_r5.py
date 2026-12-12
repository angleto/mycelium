"""The redaction against the gaps the fourth verification of task 7150f74f
found (docs/adr/0079, amendment of 2026-12-08): a key name written with a
hyphen, as HTTP headers spell it (``X-Api-Key``), and the password of a
``.netrc`` file, which follows its keyword with a space and no sign.

The values are fixtures made up for this test and authenticate nothing;
each is built from pieces so no line of this file holds it whole.
"""

from __future__ import annotations

import pytest

from mycelium_cli import redact

V = "Zq7vR2mX" + "9kLp4TnW"
HEX = "4f9c3a36" + "e1b2d0aa" + "77c1"


@pytest.mark.parametrize(
    "text",
    [
        f"X-Api-Key: {V}",
        f"x-api-key: {HEX}",
        f"curl -H 'X-Api-Key: {V}' https://x.example.test",
        f'curl -H "X-API-KEY: {HEX}" https://x.example.test',
        f'{{"X-Api-Key": "{V}"}}',
        f"private-key: {V}",
        f"aws-access-key = {V}",
    ],
)
def test_a_key_name_with_a_hyphen_is_redacted(text: str) -> None:
    out = redact.redact(text)
    assert V not in out and HEX not in out, out


@pytest.mark.parametrize(
    "text",
    [
        f"machine api.example.test login alice password {V}",
        f"machine api.example.test\n  login alice\n  password {V}\n",
        f"default login bob password {V}",
        "machine x.example.test login alice password " + "s3cr" + "et\n",
        f"machine h login a passwd {V}",
        f"`machine h login a password {V}` in a note",
        f"machine h password {V} login alice",
        f"machine h\n  password {V}\n  login alice\n",
        f"default password {V}",
    ],
)
def test_the_password_of_a_netrc_file_is_redacted(text: str) -> None:
    out = redact.redact(text)
    assert V not in out and "s3cret" not in out, out
    assert "alice" in out or "bob" in out or "login a" in out or "default" in out


@pytest.mark.parametrize(
    "text",
    [
        "Reset your password from the settings page.",
        "the password field is required",
        "password\nreset is broken",
        "X-Api-Key-Header: required",
        "the api-key option names the variable",
        "Il login vuole password e TOTP.",
    ],
)
def test_prose_about_passwords_and_keys_stays_as_it_is(text: str) -> None:
    assert redact.redact(text) == text


def test_a_netrc_password_quoted_in_markdown_keeps_its_closing_backtick() -> None:
    out = redact.redact(f"`machine h login a password {V}` (`.netrc`)")
    assert out == "`machine h login a password [redacted]` (`.netrc`)"


def test_a_quoted_netrc_password_with_spaces_is_redacted_whole() -> None:
    out = redact.redact('machine h login a password "Zq7v R2mX 9kLp"')
    assert out == "machine h login a password [redacted]"
