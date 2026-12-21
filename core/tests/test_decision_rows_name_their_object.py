"""A row of the person's list of decisions says what it is about and who
asked (task 5f5e8241).

Found by the person on 2026-12-21: three rows of ``/decisions`` read
"Run this act: Ends a dependency, releasing the successor it holds back
from? Asked by assistant @..." word for word, so neither which dependency
each ended nor which of the sessions sharing one agent token proposed it
could be told; an escalation's row named no task. Each test below was
observed failing on f16e6ea5, before the fix:

- the two hold releases: their questions were the same sentence, naming
  neither task;
- the two workers: a row carried no ``worker`` (KeyError);
- the escalation: a row carried no ``task`` (KeyError);
- the wontfix of two tasks: its question named neither the count nor a
  title.
"""

from __future__ import annotations

import uuid
from typing import Any

from sqlalchemy import select
from test_decision_requests import _escalate  # type: ignore[import-not-found]
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core import operations as ops
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.notification import Notification
from mycelium_core.services import decision_requests as svc
from mycelium_core.services import dependencies as deps_svc
from mycelium_core.services import tasks as tasks_svc

__all__ = ["_embedder"]


async def _titled(o: _Org, title: str) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (await tasks_svc.create_task(s, org_id=o.org, actor_id=o.user, title=title)).id


async def _dependency(o: _Org, predecessor: uuid.UUID, successor: uuid.UUID) -> uuid.UUID:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return (
            await deps_svc.add_dependency(
                s,
                org_id=o.org,
                actor_id=o.user,
                predecessor_id=predecessor,
                successor_id=successor,
                type=DependencyType.FS,
                reason="the second needs the first",
            )
        ).id


async def _propose(
    o: _Org, operation: str, params: dict[str, Any], worker: uuid.UUID | None = None
) -> uuid.UUID:
    op = ops.get(operation)
    async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
        row = await svc.propose_act(
            s, org_id=o.org, actor_id=o.user, operation=op.id, params=op.parse(params)
        )
    return row.id


async def _listed(o: _Org) -> dict[str, dict[str, Any]]:
    """The person's list, as ``GET /decisions`` answers it, by request id."""
    op = ops.get("decisions.pending")
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        out = await op(ops.OpCtx(session=s, org_id=o.org, actor_id=o.user), op.parse({}))
    return {str(d["id"]): d for d in op.dump(out)["decisions"]}


async def test_two_hold_releases_are_two_rows_naming_their_tasks(_embedder: None) -> None:
    o = await _org()
    schema, importer = await _titled(o, "Design the schema"), await _titled(o, "Write the importer")
    tokens, login = await _titled(o, "Rotate the tokens"), await _titled(o, "Ship the login page")
    first = await _propose(
        o,
        "tasks.release_dependency_hold",
        {"dependency_id": str(await _dependency(o, schema, importer))},
    )
    second = await _propose(
        o,
        "tasks.release_dependency_hold",
        {"dependency_id": str(await _dependency(o, tokens, login))},
    )
    rows = await _listed(o)
    a, b = rows[str(first)]["question"], rows[str(second)]["question"]
    assert a != b
    for question, pred, succ in ((a, schema, importer), (b, tokens, login)):
        names = {
            schema: "Design the schema",
            importer: "Write the importer",
            tokens: "Rotate the tokens",
            login: "Ship the login page",
        }
        assert names[pred] in question and names[succ] in question, question
        assert f"@{str(pred)[:8]}" in question and f"@{str(succ)[:8]}" in question, question
        # The predecessor is read first: the arrow points to the task it releases.
        assert question.index(names[pred]) < question.index(names[succ]), question
    assert "Rotate" not in a and "Design" not in b


async def test_a_row_names_the_worker_that_proposed_it(_embedder: None) -> None:
    """Two sessions of one agent identity propose an act each: each row
    names its own session, by the label the server holds for the worker
    the call wrote as, not by anything the proposal says about itself."""
    o = await _org()
    alpha, beta = await o.worker("Claude (alpha)"), await o.worker("Claude (beta)")
    one, two = await _titled(o, "First"), await _titled(o, "Second")
    by_alpha = await _propose(
        o, "tasks.set_budget", {"task_id": str(one), "seconds": 60}, worker=alpha
    )
    by_beta = await _propose(
        o, "tasks.set_budget", {"task_id": str(two), "seconds": 60}, worker=beta
    )
    rows = await _listed(o)
    assert rows[str(by_alpha)]["asked_by"] == rows[str(by_beta)]["asked_by"]
    assert rows[str(by_alpha)]["worker"] == {"id": str(alpha), "label": "Claude (alpha)"}
    assert rows[str(by_beta)]["worker"] == {"id": str(beta), "label": "Claude (beta)"}


async def test_a_proposal_from_no_worker_names_none(_embedder: None) -> None:
    o = await _org()
    task_id = await _titled(o, "Alone")
    asked = await _propose(o, "tasks.set_budget", {"task_id": str(task_id), "seconds": 60})
    assert (await _listed(o))[str(asked)]["worker"] is None


async def test_an_escalation_row_names_its_task(_embedder: None) -> None:
    o = await _org()
    task_id = await _titled(o, "Parse the invoices")
    await _escalate(o, task_id)
    (row,) = (await _listed(o)).values()
    assert row["subject"] == "escalation"
    assert row["task"] == {"id": str(task_id), "title": "Parse the invoices"}


async def test_an_act_row_names_no_escalated_task(_embedder: None) -> None:
    o = await _org()
    task_id = await _titled(o, "Budgeted")
    asked = await _propose(o, "tasks.set_budget", {"task_id": str(task_id), "seconds": 60})
    assert (await _listed(o))[str(asked)]["task"] is None


async def test_a_wontfix_of_two_tasks_names_how_many_and_which(_embedder: None) -> None:
    o = await _org()
    one, two = await _titled(o, "Port the CLI"), await _titled(o, "Port the TUI")
    asked = await _propose(
        o,
        "tasks.decide",
        {"kind": "wontfix", "task_ids": [str(one), str(two)], "reason": "superseded"},
    )
    question = (await _listed(o))[str(asked)]["question"]
    assert "2 objects" in question, question
    assert "Port the CLI" in question and "Port the TUI" in question, question


async def test_the_object_is_written_in_the_persons_language(_embedder: None) -> None:
    from mycelium_core.db import admin_session
    from mycelium_core.models.user import User

    o = await _org()
    async with admin_session() as s:
        await s.execute(User.__table__.update().where(User.id == o.user).values(language="it"))
    one, two = await _titled(o, "Uno"), await _titled(o, "Due")
    asked = await _propose(
        o,
        "tasks.decide",
        {"kind": "wontfix", "task_ids": [str(one), str(two)], "reason": "superato"},
    )
    question = (await _listed(o))[str(asked)]["question"]
    assert question.startswith("Eseguire questo atto su 2 oggetti: "), question
    assert "Uno" in question and "Due" in question, question
    # The act too, whole: not the docstring's first line, English and cut.
    assert question.endswith(": Decidere che il lavoro non sarà fatto?"), question
    run = next(x for x in (await _listed(o))[str(asked)]["options"] if x["kind"] == "act")
    assert run["act"]["summary"] == "Decidere che il lavoro non sarà fatto"


async def test_a_long_list_of_objects_is_cut_and_says_how_many_are_left(
    _embedder: None,
) -> None:
    o = await _org()
    ids = [await _titled(o, f"Task number {i:02d}") for i in range(14)]
    asked = await _propose(
        o,
        "tasks.decide",
        {"kind": "wontfix", "task_ids": [str(i) for i in ids], "reason": "superseded"},
    )
    question = (await _listed(o))[str(asked)]["question"]
    assert "14 objects" in question and "and 4 more" in question, question
    assert sum(f"Task number {i:02d}" in question for i in range(14)) == 10, question
    # The message that tells the person carries the same sentence, whole.
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        bodies = (
            await s.execute(
                select(Notification.body).where(Notification.dedupe_key.contains(str(asked)))
            )
        ).scalars()
        sent = list(bodies)
    assert sent and all(question in (body or "") for body in sent), sent
