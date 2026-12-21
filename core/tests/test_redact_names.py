"""Every spelling of a secret's name, in every form a name is assigned in
(docs/adr/0079, amendment of 2026-12-08; sixth round of task 7150f74f).

The rules that read a name share one list of words (``_SENSITIVE_NAME``), so a
spelling added for one form reaches the others. The table below is generated:
each word of the list in each of its spellings (``_``, ``-`` or nothing
between a key's two words, any letter case), with and without a prefix,
crossed with each form (shell, option, query parameter, JSON, YAML, INI,
HTTP header). One more spelling in the list and one more form here add a row
and a column, not a hand-written case.

The values are fixtures made up for this test and authenticate nothing;
each is built from pieces so no line of this file holds it whole.
"""

from __future__ import annotations

import itertools
import re

import pytest

from mycelium_cli import redact as cli_redact
from mycelium_core import redact as core_redact

V = "Zq7vR2mX" + "9kLp4TnW"
LETTERS = "abcdefgh" + "ijklmnop"

_REDACTORS = [core_redact.redact, cli_redact.redact]

_WORDS = ["secret", "token", "password", "passwd"] + [
    f"{first}{sep}key" for first in ("api", "private", "access") for sep in ("_", "-", "")
]
_PREFIXES = ["", "my_", "x-", "aws_"]
_NAMES = list(
    dict.fromkeys(
        spelled
        for word, prefix in itertools.product(_WORDS, _PREFIXES)
        for spelled in (prefix + word, (prefix + word).upper())
    )
)

# Each form takes a name and gives the text; the value is V, letters and
# digits, so every form must take it.
_FORMS = {
    "shell": lambda n: f"{n}={V}",
    "shell-quoted": lambda n: f"export {n}='{V}'",
    "option": lambda n: f"mytool --{n}={V} run",
    "query": lambda n: f"curl https://api.example.test/v1?{n}={V}&page=2",
    "json": lambda n: f'{{"{n}": "{V}"}}',
    "yaml": lambda n: f"{n}: {V}",
    "ini": lambda n: f"{n} = {V}",
    "header": lambda n: f"X-{n}: {V}",
}


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize("form", sorted(_FORMS))
@pytest.mark.parametrize("name", _NAMES)
def test_every_spelling_of_a_secret_name_is_taken_in_every_form(
    redact, form: str, name: str
) -> None:
    out = redact(_FORMS[form](name))
    assert V not in out, out


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize("name", _NAMES)
def test_a_quoted_json_value_of_letters_is_taken_under_every_spelling(redact, name: str) -> None:
    """Quotes are evidence enough in JSON, so a value of letters only is
    taken; it was under ``api_key`` and not under ``api-key`` (fifth
    verification)."""
    out = redact(f'{{"{name}": "{LETTERS}"}}')
    assert LETTERS not in out, out


def test_no_rule_spells_its_own_list_of_secret_words() -> None:
    """A rule that names a secret's words names them through the shared
    fragment; a second list is how ``api_?key`` outlived ``api[_-]?key``."""
    for module in (core_redact, cli_redact):
        fragment = module._SENSITIVE_NAME
        for pattern, _ in module._PATTERNS:
            source = pattern.pattern
            if re.search(r"(?i)passwd|api.{0,6}key", source) and "machine" not in source:
                assert fragment in source, source
