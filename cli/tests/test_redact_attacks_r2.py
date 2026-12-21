"""Adversarial checks on the redaction, second round (docs/adr/0079,
amendment of 2026-12-08), written by a verifier who did not write it.

The values are fixtures made up for this test and authenticate nothing;
each is built from pieces so no line of this file holds it whole.
"""

from __future__ import annotations

import time

import pytest

from mycelium_cli import redact

V = "Zq7vR2mX" + "9kLp4TnW"
BASIC = "dXNlcjpw" + "YXNzd29yZA=="


@pytest.mark.parametrize(
    "text",
    [
        f"password: {V}",
        "password: " + "hunter2" + "hunter2",
        f"  - password: {V}",
        f"password : {V}",
        f"[db]\npassword={V}",
        f"  client-secret: {V}",
        f"spring.datasource.password={V}",
        f"aws_secret_access_key = {V}",
        f"curl -H 'Authorization: Basic {BASIC}' https://x.example.test",
        f"Authorization: Basic {BASIC}",
        f"Proxy-Authorization: Basic {BASIC}",
        f"https://x.example.test/cb?access_token={V}&x=1",
    ],
)
def test_a_secret_in_a_config_or_header_shape_is_redacted(text: str) -> None:
    out = redact.redact(text)
    assert V not in out and BASIC not in out and "hunter2hunter2" not in out


@pytest.mark.parametrize(
    "prose",
    [
        "The key: value pairs are stored in a dict.",
        "Note: password reset flows need a token: see docs.",
        "token: 2 per request, secret: none",
        "Use the password field: it is validated.",
        "Passwords: at least 12 characters, e.g. Abcdef12 style.",
        "The token = parse(input) step",
        "access_key: v2 of the API",
        "max_tokens: 4096",
        "token_count = 1500 tokens",
        "token_endpoint: https://auth.example.test/token",
        "token_type: Bearer2",
        "password_file: /etc/app/pw.txt",
    ],
)
def test_ordinary_text_with_a_colon_is_left_alone(prose: str) -> None:
    assert redact.redact(prose) == prose


def test_redacting_twice_is_redacting_once() -> None:
    text = f"password: {V}\nAuthorization: Basic {BASIC}\ntoken = '{V}'"
    once = redact.redact(text)
    assert redact.redact(once) == once


@pytest.mark.parametrize(
    "text",
    [
        # What a hook sends and the server redacts before it clips: an
        # answer quoting a long identifier, a minified line, a base64 blob.
        "x" * 4_000,
        # A run of names that each say "secret", with no value after them.
        "token_" * 200,
    ],
    ids=["one-long-word", "token-names"],
)
def test_the_redaction_is_linear_in_the_text(text: str) -> None:
    """Every report runs this on the server before the text is clipped, so
    its time must grow with the text, not with its square: a regular
    expression that backtracks over a run of name characters lets one
    request hold a server worker for minutes."""
    start = time.perf_counter()
    redact.redact(text)
    assert time.perf_counter() - start < 1.0
