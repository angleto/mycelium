"""``mycelium task list`` shows the open tasks of a workflow, whatever its
closing states are called.

Against the real server: which states close a task is written on the
workflow, and a stub would answer with whatever the test had assumed.

Seen failing on 21a98664 (the filter was a set of five names in the CLI):
    assert {'open one', 'no longer wanted', 'told twice'} == {'open one'}
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest
from cli.tests.reset_server import LiveServer, Person
from typer.testing import CliRunner

from mycelium_cli import ui
from mycelium_cli.main import app

runner = CliRunner()


async def _a_workflow_that_closes_in_words_of_its_own(p: Person) -> None:
    from mycelium_core.db import tenant_session
    from mycelium_core.services import tasks as tasks_svc
    from mycelium_core.services import workflow as wf_svc
    from mycelium_core.services.workflow import StateSpec

    async with tenant_session(str(p.org), str(p.user), actor_kind="human_api") as s:
        wf = await wf_svc.create_workflow(
            s,
            org_id=p.org,
            actor_id=p.user,
            name="Two ways out",
            states=[
                StateSpec("todo", 0, is_initial=True),
                StateSpec("wontfix", 1, is_terminal=True),
                StateSpec("duplicated", 2, is_terminal=True),
            ],
            transitions=[("todo", "wontfix"), ("todo", "duplicated")],
        )
        await wf_svc.set_default_workflow(s, org_id=p.org, actor_id=p.user, workflow_id=wf.id)
        states = {st.name: st.id for st in await wf_svc.get_states(s, wf.id)}
        for title, state in (
            ("open one", None),
            ("no longer wanted", "wontfix"),
            ("told twice", "duplicated"),
        ):
            t = await tasks_svc.create_task(s, org_id=p.org, actor_id=p.user, title=title)
            if state is not None:
                await tasks_svc.set_state(
                    s,
                    org_id=p.org,
                    actor_id=p.user,
                    task_id=t.id,
                    expected_version=t.version,
                    state_id=states[state],
                )


@pytest.fixture
def config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """The CLI's own directories, empty: never the ones of who runs the suite."""
    monkeypatch.setenv("MYCELIUM_CONFIG_DIR", str(tmp_path / "config"))
    monkeypatch.setenv("MYCELIUM_STATE_DIR", str(tmp_path / "state"))
    monkeypatch.setattr(ui, "_json_mode", False)
    return tmp_path / "config"


def _titles(*args: str) -> set[str]:
    res = runner.invoke(app, ["--json", "task", "list", *args])
    assert res.exit_code == 0, res.output
    return {str(t["title"]) for t in json.loads(res.stdout)}


def test_the_open_tasks_are_the_ones_the_workflow_leaves_open(
    live: LiveServer, config: Path
) -> None:
    p = live.person(config)
    live.run(_a_workflow_that_closes_in_words_of_its_own(p))
    assert _titles() == {"open one"}
    assert _titles("--all") == {"open one", "no longer wanted", "told twice"}
    assert _titles("--state", "wontfix") == {"no longer wanted"}
