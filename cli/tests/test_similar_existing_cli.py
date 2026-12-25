"""The CLI says what a new task or note resembles, as the server gave it
(task afcfc1b2, offline)."""

from __future__ import annotations

import json
from typing import Any

import httpx
import pytest
from typer.testing import CliRunner

from mycelium_cli.cmds import notes as notes_cmd
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.main import app

_NEAR = {"id": "afcfc1b2-3c70-4507-8b42-c6a73d2cda0e", "title": "count [/x] drops", "state": "done"}


def _run(
    monkeypatch: pytest.MonkeyPatch, args: list[str], similar: list[dict[str, Any]] | None
) -> str:
    made = {"id": "11111111-0000-0000-0000-000000000000", "title": "x", "version": 1}

    def client(**_: Any) -> httpx.Client:
        return httpx.Client(
            transport=httpx.MockTransport(
                lambda _r: httpx.Response(200, json={**made, "similar_existing": similar})
            ),
            base_url="http://t",
        )

    monkeypatch.setattr(tasks_cmd, "client", client)
    monkeypatch.setattr(notes_cmd, "client", client)
    got = CliRunner().invoke(app, args)
    assert got.exit_code == 0, got.output
    return got.stdout


@pytest.mark.parametrize(
    "args", [["task", "add", "x", "--no-editor"], ["note", "add", "--title", "x", "--text", "y"]]
)
def test_the_nearest_are_printed_with_their_id_and_their_words_as_they_are(
    monkeypatch: pytest.MonkeyPatch, args: list[str]
) -> None:
    out = _run(monkeypatch, args, [_NEAR])
    # ``[/x]`` in a title is words, not markup.
    assert "afcfc1b2  count [/x] drops [done]" in out


@pytest.mark.parametrize("similar", [[], None])
def test_nothing_near_prints_nothing(
    monkeypatch: pytest.MonkeyPatch, similar: list[dict[str, Any]] | None
) -> None:
    assert "exist" not in _run(monkeypatch, ["task", "add", "x", "--no-editor"], similar)


def test_json_carries_the_answer_whole(monkeypatch: pytest.MonkeyPatch) -> None:
    out = _run(monkeypatch, ["--json", "task", "add", "x", "--no-editor"], [_NEAR])
    assert json.loads(out)["similar_existing"] == [_NEAR]
