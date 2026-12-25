"""The id ``mycelium search`` prints is one the CLI can open.

Against the real server: the id travels from the index to the API's answer,
to the table, to ``task show`` and ``note show``, and a stub would supply the
first half of that road.

Seen failing on 21a98664: the only id was the index row's, so the table had
no ``kind`` and the answer no ``entity_id``, and ``task show`` of the id shown
answered "no task matches".
"""

from __future__ import annotations

import json
import uuid
from pathlib import Path
from typing import Any

import pytest
from cli.tests.reset_server import LiveServer, Person
from typer.testing import CliRunner

from mycelium_cli import ui
from mycelium_cli.main import app

runner = CliRunner()


async def _a_task_a_note_and_a_memory(p: Person) -> dict[str, uuid.UUID]:
    from mycelium_core.db import tenant_session
    from mycelium_core.models.memory_blob import Reach
    from mycelium_core.models.note import NoteKind
    from mycelium_core.services import memory as memory_svc
    from mycelium_core.services import notes as notes_svc
    from mycelium_core.services import tasks as tasks_svc

    async with tenant_session(str(p.org), str(p.user), actor_kind="human_api") as s:
        task = await tasks_svc.create_task(
            s, org_id=p.org, actor_id=p.user, title="Prune the quince"
        )
        note = await notes_svc.create_note(
            s,
            org_id=p.org,
            actor_id=p.user,
            kind=NoteKind.text,
            title="Orchard",
            text="The quince flowers late.",
        )
        # Written from the task, and still a memory of its own: opening the
        # task would not show these words. It shares none with the task,
        # because the search gives one hit for the two when both answer.
        blob = await memory_svc.write_blob(
            s,
            org_id=p.org,
            actor_id=p.user,
            project_id=None,
            text_body="A south wall keeps the frost off.",
            operation_id="w1",
            sources=[("task", str(task.id))],
            channel_key="agent",
            reach=Reach.project,
        )
        return {"task": task.id, "note": note.id, "memory": blob.id}


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The CLI's own directories, empty: never the ones of who runs the suite."""
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setenv("COLUMNS", "200")
    monkeypatch.setattr(ui, "_json_mode", False)
    return tmp_path / "config"


def _run(*args: str) -> str:
    res = runner.invoke(app, list(args))
    assert res.exit_code == 0, res.output
    return res.stdout


def _table(printed: str) -> list[dict[str, str]]:
    lines = [
        [cell.strip() for cell in line.replace("┃", "│").strip("│").split("│")]
        for line in printed.splitlines()
        if "│" in line or "┃" in line
    ]
    return [dict(zip(lines[0], row, strict=True)) for row in lines[1:]]


def test_a_result_opens_with_the_id_it_shows(live: LiveServer, config: Path) -> None:
    p = live.person(config)
    ids = live.run(_a_task_a_note_and_a_memory(p))

    hits: list[dict[str, Any]] = json.loads(_run("--json", "search", "quince"))
    named = {(h["entity_kind"], h["entity_id"]) for h in hits}
    assert {("task", str(ids["task"])), ("note", str(ids["note"]))} <= named
    ui.set_json_mode(False)

    shown = {row["kind"]: row for row in _table(_run("search", "quince"))}
    assert shown["task"]["id"] == str(ids["task"])[:8]
    assert shown["note"]["id"] == str(ids["note"])[:8]
    assert "Prune the quince" in _run("task", "show", shown["task"]["id"])
    assert "The quince flowers late." in _run("note", "show", shown["note"]["id"])
    # The index row's id is under neither column: nothing opens it.
    assert {shown[k]["memory"] for k in ("task", "note")} == {"-"}


def test_a_memory_written_from_a_task_is_not_shown_as_the_task(
    live: LiveServer, config: Path
) -> None:
    p = live.person(config)
    ids = live.run(_a_task_a_note_and_a_memory(p))

    # Words of the memory alone.
    [hit] = json.loads(_run("--json", "search", "south wall"))
    assert (hit["entity_kind"], hit["entity_id"]) == (None, None)
    ui.set_json_mode(False)
    [row] = _table(_run("search", "south wall"))
    # Its own id, the one ``memory reach`` takes, has a column of its own.
    assert (row["kind"], row["id"], row["memory"]) == ("memory", "-", str(ids["memory"])[:8])
