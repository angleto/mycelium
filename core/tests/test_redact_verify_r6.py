"""The redaction against the sixth verification of task 7150f74f
(docs/adr/0079, amendment of 2026-12-08), on 2.6 at 0e0ba799.

Two gaps in the end condition of the anchored ``.netrc`` rule, both asserted
on the server's pass and on the CLI's generated copy:

- the end of a line is read with ``$``, which in multiline mode stands only
  before ``\\n``. A line ending ``\\r\\n`` (a Windows ``_netrc``, a tool's
  output with CRLF) leaves ``\\r`` after the value, so the entry is not taken
  and its password stays in clear. The unanchored rule of the fifth round
  took it;
- an entry opened by a quote is meant to end at that quote, but the unquoted
  value is a greedy run that the quote does not stop: when the quote is the
  last character before the end of the line, ``$`` is tried first and the
  value swallows the quote and everything after it on the line (the ``"}``
  of a JSON line, the ``"),`` of a test's tuple).

The rest asserts what held, so a later change that breaks it goes red here:
the shared list of names under the decided spellings in forms and contexts
the generated test does not build, and the prose the anchor keeps.

The values are fixtures made up for this test and authenticate nothing;
each is built from pieces so no line of this file holds it whole.
"""

from __future__ import annotations

import json

import pytest

from mycelium_cli import redact as cli_redact
from mycelium_core import redact as core_redact

V = "Zq7vR2mX" + "9kLp4TnW"
LETTERS = "abcdefgh" + "ij"
M = core_redact.MARK

_REDACTORS = [core_redact.redact, cli_redact.redact]


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"machine h login u password {V}\r\n", f"machine h login u password {M}\r\n"),
        (f"default password {V}\r\n", f"default password {M}\r\n"),
        (
            f"machine h\r\n  login u\r\n  password {V}\r\nmachine k\r\n",
            f"machine h\r\n  login u\r\n  password {M}\r\nmachine k\r\n",
        ),
    ],
)
def test_a_netrc_entry_on_a_crlf_line_is_taken(redact, text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (
            json.dumps({"content": f"machine h login u password {V}"}),
            json.dumps({"content": f"machine h login u password {M}"}),
        ),
        (f'"machine h password {V}"', f'"machine h password {M}"'),
        (f"'default login u password {V}'", f"'default login u password {M}'"),
        (f'x = ("machine h password {V}", 1)', f'x = ("machine h password {M}", 1)'),
        (f'    ("machine h password {V}"),', f'    ("machine h password {M}"),'),
    ],
)
def test_an_entry_opened_by_a_quote_ends_at_that_quote(redact, text: str, expected: str) -> None:
    assert redact(text) == expected


_NAMES = [
    "x-api-key",
    "X-Api-Key",
    "api_key",
    "apikey",
    "API-KEY",
    "private-key",
    "access_key",
    "client-secret",
    "auth-token",
    "x-auth-token",
    "my_api_key",
    "api_key_2",
    "APIKEY_PROD",
]

# Contexts the generated test does not build: after a comma, a brace, a
# newline, a tab, inside a call, a flow mapping, a header given to curl.
_CONTEXTS = {
    "after-comma": lambda n: f"a=1,{n}={V}",
    "after-brace": lambda n: f"{{{n}={V}}}",
    "after-newline": lambda n: f"a=1\n{n}={V}",
    "after-tab": lambda n: f"\t{n}={V}",
    "after-ampersand": lambda n: f"https://h.example.test/p?a=1&{n}={V}",
    "call-keyword": lambda n: f'f(x, {n}="{V}")',
    "yaml-flow": lambda n: f"{{a: b, {n}: {V}}}",
    "yaml-indented": lambda n: f"a:\n  {n}: {V}",
    "curl-header": lambda n: f"curl -H '{n}: {V}' https://h.example.test",
    "toml-quoted": lambda n: f'{n} = "{V}"',
    "json-after-comma": lambda n: f'{{"a":"b","{n}":"{V}"}}',
}


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize("context", sorted(_CONTEXTS))
@pytest.mark.parametrize("name", _NAMES)
def test_a_decided_spelling_is_taken_in_every_context(redact, context: str, name: str) -> None:
    out = redact(_CONTEXTS[context](name))
    assert V not in out, out


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize("name", _NAMES)
def test_a_json_value_of_letters_after_a_comma_is_taken(redact, name: str) -> None:
    out = redact(f'{{\n  "a": "b",\n  "{name}": "{LETTERS}"\n}}')
    assert LETTERS not in out, out


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    "text",
    [
        "Default password is admin",
        "Default password is admin.",
        "the login password must be changed",
        "set machine password",
        "password policy",
        "| password | string |",
        "| default password | string |",
        json.dumps({"msg": "the login password is required"}),
        '"Default password is admin"',
        "Default password: admin",
        "- default password expiry",
        "Default password hashing algorithm",
        "default\npassword\nreset",
    ],
)
def test_prose_with_the_grammar_words_stays_as_it_is(redact, text: str) -> None:
    assert redact(text) == text


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    "text",
    [
        "Ask the operator for the default password today",
        "We rotate the default password nightly.",
        "Login on the build machine sandbox password expired",
        "Il tecnico cambia la default password domani",
    ],
)
def test_prose_ending_a_line_like_an_entry_is_kept_by_the_anchor(redact, text: str) -> None:
    """The end condition alone does not keep these: the value ends the line.
    Only the anchor (an entry begins a line or a quote) does, and no test of
    the sixth round goes red when the line anchor ``^[ \\t]*+`` is replaced
    by ``\\b``: every prose case there is kept by the end condition too."""
    assert redact(text) == text
