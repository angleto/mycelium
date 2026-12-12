"""The redaction against the fifth verification of task 7150f74f
(docs/adr/0079, amendment of 2026-12-08), on 2.6 at a3342f05.

Two gaps, both asserted on the server's pass and on the CLI's generated copy:

- the fix spelled the hyphenated names (``api[_-]?key``) in the
  configuration rule only. The shell rule and the JSON rule still spell
  ``API_?KEY``, so ``--api-key=v`` and ``?api-key=v`` pass in clear while
  ``--auth-token=v`` and ``--api_key=v`` are taken, and a JSON value
  without a digit is taken under ``"api_key"`` but not under ``"api-key"``;
- the ``.netrc`` rule opens on ``default`` or ``machine <word>`` anywhere,
  so English and Italian prose (``set the default password on the build
  machine``) loses the word after ``password``.

The values are fixtures made up for this test and authenticate nothing;
each is built from pieces so no line of this file holds it whole.
"""

from __future__ import annotations

import pytest

from mycelium_cli import redact as cli_redact
from mycelium_core import redact as core_redact

V = "Zq7vR2mX" + "9kLp4TnW"
LETTERS = "abcdefgh" + "ijklmnop"

_REDACTORS = [core_redact.redact, cli_redact.redact]


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    "text",
    [
        f"mytool --api-key={V} run",
        f"curl https://api.example.test/v1?api-key={V}",
        f"curl https://api.example.test/v1?x-api-key={V}&page=2",
        f"curl -d api-key={V} https://api.example.test",
        f"x-api-key={V}",
        f"mytool --private-key={V}",
        f"mytool --access-key={V}",
    ],
)
def test_a_hyphenated_key_name_with_an_equals_sign_is_redacted(redact, text: str) -> None:
    """The same shapes with ``auth-token`` or ``api_key`` are taken today."""
    out = redact(text)
    assert V not in out, out


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize("name", ["api-key", "private-key", "access_key", "access-key"])
def test_a_json_key_name_is_taken_as_its_underscore_twin_is(redact, name: str) -> None:
    """``{"api_key": "<letters>"}`` and ``{"private_key": "<letters>"}`` are
    redacted; the hyphenated spelling, and ``access_key`` in any spelling,
    must be too."""
    assert LETTERS not in redact(f'{{"api_key": "{LETTERS}"}}')
    out = redact(f'{{"{name}": "{LETTERS}"}}')
    assert LETTERS not in out, out


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    "text",
    [
        "set the default password on the build machine",
        "Default password is admin",
        "the default password for the machine is printed on the label",
        "By default password reset emails are sent.",
        "If you use the default password policy, the machine locks.",
        "Imposta la default password nella configurazione.",
        "machine learning password managers are default now",
        "Lavora sulla machine docker login root password prima di tutto",
        "default passwd file is /etc/passwd",
    ],
)
def test_prose_with_default_or_machine_before_password_stays_as_it_is(redact, text: str) -> None:
    assert redact(text) == text
