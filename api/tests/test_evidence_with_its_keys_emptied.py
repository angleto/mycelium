"""Every surface reads the evidence of a task with every key it may lose
emptied (twelfth verification of task b871a510).

The keys of the tables of evidence that a delete empties rather than
follows (SET NULL, docs/adr/0104): a lease's state, user, principal and
worker; a check's states, checker, worker, decision and reopener; an
escalation's raiser, worker and resolver; a decision's person. A person's
edit of the workflow deletes a state, and the board answered 500 for the
whole workspace because ``LeaseOut.state_id`` was required; MCP printed
"None". Here each key is emptied as its foreign key would empty it, and the
REST routes, the MCP tools and the CLI's commands that read those rows are
asked for them.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import os
import uuid
from collections.abc import Iterator
from typing import Any

import httpx
import pytest
import sqlalchemy as sa
from httpx import ASGITransport, AsyncClient
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _Bridge,
    _cli_token,
    _owner,
    _station_workflow,
    _task,
    _to,
)
from tests_helpers import as_agent, rest_handoff
from typer.testing import CliRunner

from mycelium_api.main import app
from mycelium_cli.cmds import tasks as tasks_cmd

# Each key a delete empties, by table, as its foreign key empties it.
EMPTIED = {
    "task_leases": ("state_id", "holder_user_id", "holder_identity_id", "holder_worker_id"),
    "task_verifications": (
        "from_state_id",
        "into_state_id",
        "checker_identity_id",
        "worker_id",
        "decision_id",
        "reopened_by_identity_id",
    ),
    "task_escalations": ("raised_by_identity_id", "worker_id", "resolved_by_identity_id"),
    "person_decisions": ("decided_by_identity_id", "revoked_by_identity_id"),
    "task_moves": ("from_state_id", "into_state_id", "worker_id", "principal_identity_id"),
    "decision_requests": ("answered_by_identity_id", "created_by_identity_id"),
}


def _empty_every_key(org: str, task_id: str) -> None:
    """As the owner, with the triggers off: the rows a delete of a state, a
    user, an identity, a worker or a decision leaves, plus a resolved
    escalation with its answered request and a decision about the task, whose
    keys are emptied too."""
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        with engine.begin() as c:
            c.execute(sa.text("SET LOCAL session_replication_role = replica"))
            escalation = uuid.uuid4()
            c.execute(
                sa.text(
                    "INSERT INTO task_escalations (id, org_id, task_id, reason, detail, work_round,"
                    " resolved_at) VALUES (:e, :o, :t, 'spec', '{}', 0, now())"
                ),
                {"e": escalation, "o": org, "t": task_id},
            )
            c.execute(
                sa.text(
                    "INSERT INTO decision_requests (id, org_id, person_id, subject, escalation_id,"
                    " context, question, options, recommended_key, recommendation, admits_other,"
                    " digest, state, answer_key, answered_via, channel, answered_at,"
                    " created_by_kind) SELECT gen_random_uuid(), :o, i.user_id, 'escalation', :e,"
                    " 'The spec is ambiguous.', 'Which reading?', CAST(:options AS jsonb), 'a',"
                    " 'It is the smaller change.', false, repeat('0', 64), 'answered', 'a',"
                    " 'option', 'person_session', now(), 'mcp_token' FROM identities i"
                    " WHERE i.org_id = :o AND i.kind = 'user' LIMIT 1"
                ),
                {
                    "o": org,
                    "e": escalation,
                    "options": json.dumps(
                        [
                            {
                                "key": "a",
                                "kind": "answer",
                                "label": "Done with",
                                "consequence": "x",
                            },
                            {"key": "b", "kind": "answer", "label": "Not yet", "consequence": "y"},
                        ]
                    ),
                },
            )
            decision = uuid.uuid4()
            c.execute(
                sa.text(
                    "INSERT INTO person_decisions (id, org_id, kind, reason)"
                    " VALUES (:d, :o, 'wontfix', 'not needed')"
                ),
                {"d": decision, "o": org},
            )
            c.execute(
                sa.text(
                    "INSERT INTO person_decision_tasks (org_id, decision_id, task_id, work_round)"
                    " VALUES (:o, :d, :t, 0)"
                ),
                {"o": org, "d": decision, "t": task_id},
            )
            for table, keys in EMPTIED.items():
                where = {
                    "person_decisions": "id = :d",
                    "decision_requests": "escalation_id IN"
                    " (SELECT id FROM task_escalations WHERE task_id = :t)",
                }.get(table, "task_id = :t")
                c.execute(
                    sa.text(
                        f"UPDATE {table} SET {', '.join(f'{k} = NULL' for k in keys)}"  # noqa: S608
                        f" WHERE {where}"
                    ),
                    {"t": task_id, "d": decision},
                )
    finally:
        engine.dispose()


def _says_none(value: Any) -> bool:
    """Whether a key emptied is printed as the word, as MCP printed it."""
    if isinstance(value, dict):
        return any(_says_none(v) for v in value.values())
    if isinstance(value, list | tuple):
        return any(_says_none(v) for v in value)
    if hasattr(value, "model_dump"):
        return _says_none(value.model_dump())
    return value == "None"


@pytest.fixture
def _runner() -> Iterator[CliRunner]:
    yield CliRunner()


async def test_every_surface_reads_evidence_whose_keys_are_gone(
    monkeypatch: pytest.MonkeyPatch, _runner: CliRunner
) -> None:
    from mycelium_mcp import tools_tasks
    from mycelium_mcp.server import task_leases_list

    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        org = owner["X-Workspace-Id"]
        states = await _station_workflow(c, owner)
        agent = await _cli_token(c, owner)
        tid = await _task(c, owner)
        author = (await c.post("/tasks/workers", headers=agent, json={"label": "a"})).json()["id"]
        checker = (await c.post("/tasks/workers", headers=agent, json={"label": "c"})).json()["id"]
        assert (await _to(c, owner, tid, states["in_progress"]["id"])).status_code == 200
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": author})
        assert r.status_code == 200, r.text
        await rest_handoff(c, agent, tid, author)
        r = await _to(c, agent, tid, states["verify"]["id"], worker_id=author)
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{tid}/leases", headers=agent, json={"worker_id": checker})
        assert r.status_code == 200, r.text
        r = await _to(
            c, agent, tid, states["todo"]["id"], worker_id=checker, report={"cause": "gate"}
        )
        assert r.status_code == 200, r.text

        _empty_every_key(org, tid)

        reads = {
            "leases": ("/tasks/leases", {"include_released": "true"}),
            "last-handoff": ("/tasks/leases/last-handoff", {}),
            "task leases": (f"/tasks/{tid}/leases", {"include_released": "true"}),
            "checks": ("/tasks/checks", {"task_id": tid}),
            "escalations": ("/tasks/escalations", {"task_id": tid}),
            "decisions": ("/tasks/decisions", {"task_id": tid}),
            "waiting": ("/tasks/waiting-for-person", {}),
        }
        for name, (path, params) in reads.items():
            got = await c.get(path, headers=owner, params=params)
            assert got.status_code == 200, (name, got.text)
        history = (
            await c.get(f"/tasks/{tid}/leases", headers=owner, params={"include_released": "true"})
        ).json()
        assert history and all(x["state_id"] is None for x in history), history
        checks = (await c.get("/tasks/checks", headers=owner, params={"task_id": tid})).json()
        assert checks and checks[0]["checker_identity_id"] is None, checks

        raw = agent["Authorization"].split(" ", 1)[1]
        async with as_agent(raw):
            listed = await task_leases_list(token="", org_id="", task_id=tid, include_released=True)
            for tool in ("task_checks", "task_escalations", "task_decisions"):
                got_tool = await tools_tasks.TOOLS[tool](token="", org_id="", task_id=tid)
                assert not _says_none(got_tool), (tool, got_tool)
        assert listed["items"], listed
        assert all(x.get("state_id") is None for x in listed["items"]), listed
        assert not _says_none(listed), listed

        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(transport=_Bridge(loop, c), base_url="http://t", headers=owner) as sc:
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        for args in (["checks", tid], ["escalation", tid], ["decisions", tid], ["waiting"]):
            shown = await asyncio.to_thread(
                _runner.invoke, tasks_cmd.app, args, catch_exceptions=False
            )
            assert shown.exit_code == 0, (args, shown.output)
            assert "None" not in shown.stdout, (args, shown.stdout)
