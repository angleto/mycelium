"""``mycelium task escalation`` says an undeclared cost is unknown, never 0
(task dbd0d3df, docs/adr/0104). The API is stubbed; what it answers is
asserted in ``api/tests/test_unknown_spend_surfaces.py``.

Observed failing on 2026-12-24. On 062028bc, before the change, all of them:
the spend read ``tokens: None of 1000``. On be5fda39, which has the first
version of it, seven: the six where an agent still holds the task, whose
declared part was not said to be a part, and the server that says nothing of
the budget, which was a ``KeyError``.
"""

from __future__ import annotations

import contextlib
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.main import app

_TASK = "33333333-3333-3333-3333-333333333333"
_NONE = {"tokens": None, "credits": None, "seconds": None}


def _says(monkeypatch: pytest.MonkeyPatch, **parts: Any) -> str:
    """What the command prints when the server answers this."""
    answer = {"waiting": False, "failures": 0, "threshold": 3, "escalations": [], **parts}

    @contextlib.contextmanager
    def client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
        served = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
        with httpx.Client(transport=served, base_url="http://test") as c:
            yield c

    monkeypatch.setattr(tasks_cmd, "client", client)
    res = CliRunner().invoke(app, ["task", "escalation", _TASK], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output or repr(res.exception)
    return res.output


_HOLDS = "an agent holds the task and declares its cost when it ends"


@pytest.mark.parametrize("kind", ["tokens", "credits"])
@pytest.mark.parametrize(
    ("amount", "undeclared", "held", "check", "said"),
    [
        (None, 1, False, "unknown", "unknown (possessions with no declared cost: 1 of 2)"),
        (600, 1, False, "unknown", "at least 600 (possessions with no declared cost: 1 of 2)"),
        (None, 0, True, "unknown", f"not declared yet ({_HOLDS})"),
        (600, 0, True, "unknown", f"at least 600 ({_HOLDS})"),
        (
            600,
            1,
            True,
            "unknown",
            f"at least 600 (possessions with no declared cost: 1 of 2; {_HOLDS})",
        ),
        (0, 0, False, "within", "0"),
    ],
)
def test_the_spend_is_said_as_it_is_known(
    monkeypatch: pytest.MonkeyPatch,
    kind: str,
    amount: int | None,
    undeclared: int,
    held: bool,
    check: str,
    said: str,
) -> None:
    out = _says(
        monkeypatch,
        budget={**_NONE, kind: 1000, "seconds": 60},
        budget_check={**_NONE, kind: check, "seconds": "within"},
        spent={
            **_NONE,
            kind: amount,
            "seconds": 5,
            "possessions": 2,
            "held": held,
            "tokens_undeclared": 2,
            "credits_undeclared": 2,
            f"{kind}_undeclared": undeclared,
        },
    )
    assert f"{kind}: {said} of 1000: {check}\n" in out
    # The server measures the time: nobody has to declare it.
    assert "seconds: 5 of 60: within\n" in out


def test_a_server_that_says_nothing_of_the_budget_leaves_it_not_known(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The command is installed apart from the server, and one older than it
    answers no ``budget_check`` and a 0 for a cost nobody declared."""
    old = {"spent": {"tokens": 0, "credits": "0", "seconds": 5}}
    out = _says(monkeypatch, budget={**_NONE, "tokens": 1000, "seconds": 60}, **old)
    unsaid = "not known (this server is older than the command and does not say)"
    assert f"tokens: 0 declared of 1000: {unsaid}\n" in out
    assert f"seconds: 5 of 60: {unsaid}\n" in out
    assert "send-backs 0 of 3" in _says(monkeypatch, budget=_NONE, **old)
