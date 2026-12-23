"""``mycelium task escalation`` says an undeclared cost is unknown, never 0
(task dbd0d3df, docs/adr/0104). The API is stubbed; what it answers is
asserted in ``api/tests/test_unknown_spend_surfaces.py``."""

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


@pytest.mark.parametrize(
    ("tokens", "undeclared", "check", "said"),
    [
        (
            None,
            1,
            "unknown",
            "unknown (possessions with no declared cost: 1 of 1) of 1000: unknown",
        ),
        (600, 1, "unknown", "at least 600 (possessions with no declared cost: 1 of 1) of 1000"),
        (None, 0, "unknown", "not declared yet (an agent holds the task) of 1000: unknown"),
        (0, 0, "within", "0 of 1000: within"),
    ],
)
def test_the_spend_is_said_as_it_is_known(
    monkeypatch: pytest.MonkeyPatch, tokens: int | None, undeclared: int, check: str, said: str
) -> None:
    answer: dict[str, Any] = {
        "waiting": False,
        "failures": 0,
        "threshold": 3,
        "escalations": [],
        "budget": {"tokens": 1000, "credits": None, "seconds": None},
        "budget_check": {"tokens": check, "credits": None, "seconds": None},
        "spent": {
            "tokens": tokens,
            "credits": None,
            "seconds": 5,
            "possessions": 1,
            "held": tokens is None and not undeclared,
            "tokens_undeclared": undeclared,
            "credits_undeclared": 1,
        },
    }

    @contextlib.contextmanager
    def client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
        served = httpx.MockTransport(lambda _: httpx.Response(200, json=answer))
        with httpx.Client(transport=served, base_url="http://test") as c:
            yield c

    monkeypatch.setattr(tasks_cmd, "client", client)
    res = CliRunner().invoke(app, ["task", "escalation", _TASK], env={"COLUMNS": "200"})
    assert res.exit_code == 0, res.output
    assert f"tokens: {said}" in res.output
