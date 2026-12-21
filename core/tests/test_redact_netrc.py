"""The ``.netrc`` rule reads the file's grammar at both ends of an entry
(docs/adr/0079; sixth round of task 7150f74f): it begins a line or a quote,
and its password is followed by the end of the line, the end of the quote or
the next word of the grammar. Prose with the same words stays as it is.

The value is a fixture made up for this test and authenticates nothing.
"""

from __future__ import annotations

import pytest

from mycelium_cli import redact as cli_redact
from mycelium_core import redact as core_redact

V = "Zq7vR2mX" + "9kLp4TnW"
M = core_redact.MARK

_REDACTORS = [core_redact.redact, cli_redact.redact]


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    ("text", "expected"),
    [
        (f"machine h login u password {V}", f"machine h login u password {M}"),
        (f"  machine h\n  login u\n  password {V}\n", f"  machine h\n  login u\n  password {M}\n"),
        (f"machine h password {V} login u", f"machine h password {M} login u"),
        (f"machine h password {V}\nmachine k", f"machine h password {M}\nmachine k"),
        (f"default login anon password {V}", f"default login anon password {M}"),
        (f"\tdefault password {V}", f"\tdefault password {M}"),
        (
            f'echo "machine h login u password {V}" >> ~/.netrc',
            f'echo "machine h login u password {M}" >> ~/.netrc',
        ),
        (f"`machine h password {V}` in a span", f"`machine h password {M}` in a span"),
        (f"machine h password ab'{V}", f"machine h password {M}"),
        (f'machine h password "two {V}"', f"machine h password {M}"),
        (f"machine h passwd {V}", f"machine h passwd {M}"),
    ],
)
def test_a_netrc_entry_has_its_password_taken(redact, text: str, expected: str) -> None:
    assert redact(text) == expected


@pytest.mark.parametrize("redact", _REDACTORS, ids=["core", "cli"])
@pytest.mark.parametrize(
    "text",
    [
        "machine learning password managers are default now",
        "Machine translation password prompts are confusing",
        "default password is admin",
        "Default password reset emails are sent by default.",
        "On the build machine default password rotation runs nightly",
        '"the default password policy" is the setting',
        "'machine h password p\" is not closed by its own quote",
        "machine h password\nnot a value",
    ],
)
def test_prose_that_begins_like_an_entry_stays_as_it_is(redact, text: str) -> None:
    assert redact(text) == text
