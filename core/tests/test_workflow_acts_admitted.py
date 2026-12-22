"""A workflow act that would be refused is refused when it is proposed, with
the act's own code, and the person is asked nothing (task 7b159e99).

The page offered such an act as any other and the refusal came after the
person confirmed it. Each case is also run as the person, to show that the
proposal's refusal is the act's.

Observed failing on 51a3b41b, 2026-12-22: 15 of 15. The refusals were
written down as requests, and the swap met the unique name.
"""

from __future__ import annotations

import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import pytest
from sqlalchemy import text
from test_decision_requests import _request  # type: ignore[import-not-found]
from test_decision_rows_name_their_object import (  # type: ignore[import-not-found]
    _listed,
    _propose,
)
from test_verification_record import (  # type: ignore[import-not-found]
    AGENT,
    PERSON,
    _embedder,
    _Org,
    _org,
)

from mycelium_core import operations as ops
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.escalation import EscalationReason
from mycelium_core.services import escalations as esc_svc
from mycelium_core.services.decision_requests import ActIn, OptionIn

__all__ = ["_embedder"]


async def _run(o: _Org, op_id: str, raw: dict[str, Any]) -> Any:
    op = ops.get(op_id)
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        ctx = ops.OpCtx(session=s, org_id=o.org, actor_id=o.user)
        return op.dump(await op(ctx, op.parse(raw)))


async def _sql(o: _Org, stmt: str, **values: Any) -> list[Any]:
    async with o.session(PERSON) as s:  # type: ignore[attr-defined]
        return list((await s.execute(text(stmt), values)).all())


_STATES = [
    {"name": "queued", "ord": 0, "is_initial": True},
    {"name": "doing", "ord": 1},
    {"name": "over", "ord": 2, "is_terminal": True},
]
_PATH = [["queued", "doing"], ["doing", "over"]]


async def _workflow(o: _Org, name: str) -> tuple[str, dict[str, str]]:
    made = await _run(
        o, "workflows.create", {"name": name, "states": _STATES, "transitions": _PATH}
    )
    rows = await _sql(
        o, "SELECT name, id::text FROM workflow_states WHERE workflow_id = :w", w=made["id"]
    )
    return made["id"], {r[0]: r[1] for r in rows}


def _edit(wf: str, ids: dict[str, str], **over: Any) -> dict[str, Any]:
    return {
        "workflow_id": wf,
        "name": "Editorial",
        "states": [{**s, "id": ids[str(s["name"])]} for s in _STATES],
        "transitions": _PATH,
        **over,
    }


async def _default(o: _Org) -> str:
    return str((await _sql(o, "SELECT id FROM workflow_defs WHERE is_default"))[0][0])


async def _missing(o: _Org) -> tuple[str, dict[str, Any]]:
    _, ids = await _workflow(o, "Editorial")
    return "workflows.update", _edit(str(uuid.uuid4()), ids)


async def _dropped_in_use(o: _Org) -> tuple[str, dict[str, Any]]:
    """The state left out holds a task."""
    wf, ids = await _workflow(o, "Editorial")
    await _run(o, "workflows.set_default", {"workflow_id": wf})
    await o.task()  # born in ``queued``
    states = [
        {"id": ids["doing"], "name": "doing", "is_initial": True},
        {"id": ids["over"], "name": "over", "is_terminal": True},
    ]
    return "workflows.update", _edit(wf, ids, states=states, transitions=[["doing", "over"]])


async def _kept_flag(o: _Org) -> tuple[str, dict[str, Any]]:
    """What the state keeps contradicts the edit: ``doing`` closes the work,
    and the edit makes it a checking station."""
    wf, ids = await _workflow(o, "Editorial")
    closing = [
        {**s, "id": ids[str(s["name"])], **({"closes_work": True} if s["name"] == "doing" else {})}
        for s in _STATES
    ]
    await _run(o, "workflows.update", _edit(wf, ids, states=closing))
    states = _edit(wf, ids)["states"]
    states[1]["checks_work"] = True
    return "workflows.update", _edit(wf, ids, states=states)


async def _name_taken(o: _Org) -> tuple[str, dict[str, Any]]:
    await _workflow(o, "Press")
    wf, ids = await _workflow(o, "Editorial")
    return "workflows.update", _edit(wf, ids, name="Press")


async def _name_taken_new(o: _Org) -> tuple[str, dict[str, Any]]:
    await _workflow(o, "Press")
    return "workflows.create", {"name": "Press", "states": _STATES, "transitions": _PATH}


async def _same_state_twice(o: _Org) -> tuple[str, dict[str, Any]]:
    wf, ids = await _workflow(o, "Editorial")
    states = [*_edit(wf, ids)["states"], {"name": "doing", "ord": 3}]
    return "workflows.update", _edit(wf, ids, states=states)


async def _same_transition_twice(o: _Org) -> tuple[str, dict[str, Any]]:
    wf, ids = await _workflow(o, "Editorial")
    return "workflows.update", _edit(wf, ids, transitions=[*_PATH, _PATH[0]])


async def _delete_default(o: _Org) -> tuple[str, dict[str, Any]]:
    return "workflows.delete", {"workflow_id": await _default(o)}


async def _delete_in_use(o: _Org) -> tuple[str, dict[str, Any]]:
    was = await _default(o)
    wf, ids = await _workflow(o, "Editorial")
    task = await o.task()
    await _sql(
        o,
        "UPDATE tasks SET state_id = :s WHERE id = :t RETURNING id",
        s=ids["doing"],
        t=task,
    )
    assert wf != was
    return "workflows.delete", {"workflow_id": wf}


async def _default_missing(o: _Org) -> tuple[str, dict[str, Any]]:
    return "workflows.set_default", {"workflow_id": str(uuid.uuid4())}


async def _project(o: _Org) -> tuple[str, int]:
    await o.task()
    tag, version = (await _sql(o, "SELECT tag_id::text, version FROM project_profile LIMIT 1"))[0]
    return tag, version


async def _project_missing(o: _Org) -> tuple[str, dict[str, Any]]:
    tag, version = await _project(o)
    return "workflows.set_project", {
        "project_tag_id": tag,
        "expected_version": version,
        "workflow_id": str(uuid.uuid4()),
    }


async def _project_stale(o: _Org) -> tuple[str, dict[str, Any]]:
    tag, version = await _project(o)
    return "workflows.set_project", {"project_tag_id": tag, "expected_version": version + 1}


async def _member(o: _Org) -> tuple[str, dict[str, Any]]:
    """A person whose role writes no workflow."""
    wf, ids = await _workflow(o, "Editorial")
    await _sql(o, "UPDATE memberships SET role = 'member' WHERE user_id = :u RETURNING 1", u=o.user)
    return "workflows.update", _edit(wf, ids)


_REFUSED: list[tuple[Callable[[_Org], Awaitable[tuple[str, dict[str, Any]]]], MessageCode]] = [
    (_missing, MessageCode.WORKFLOW_NOT_FOUND),
    (_dropped_in_use, MessageCode.WORKFLOW_IN_USE),
    (_kept_flag, MessageCode.WORKFLOW_INVALID),
    (_name_taken, MessageCode.WORKFLOW_INVALID),
    (_name_taken_new, MessageCode.DOMAIN_ERROR),
    (_same_state_twice, MessageCode.WORKFLOW_INVALID),
    (_same_transition_twice, MessageCode.WORKFLOW_INVALID),
    (_delete_default, MessageCode.WORKFLOW_IN_USE),
    (_delete_in_use, MessageCode.WORKFLOW_IN_USE),
    (_default_missing, MessageCode.WORKFLOW_NOT_FOUND),
    (_project_missing, MessageCode.WORKFLOW_NOT_FOUND),
    (_project_stale, MessageCode.CONFLICT_STALE_VERSION),
    (_member, MessageCode.RBAC_ROLE_INSUFFICIENT),
]


@pytest.mark.parametrize(("case", "code"), _REFUSED, ids=[c.__name__[1:] for c, _ in _REFUSED])
async def test_what_the_act_refuses_is_not_proposed(
    case: Callable[[_Org], Awaitable[tuple[str, dict[str, Any]]]],
    code: MessageCode,
    _embedder: None,
) -> None:
    o = await _org()
    op_id, raw = await case(o)
    with pytest.raises(DomainError) as proposed:
        await _propose(o, op_id, raw)
    assert proposed.value.code is code
    assert await _listed(o) == {}
    with pytest.raises(DomainError) as run:
        await _run(o, op_id, raw)
    assert run.value.code is code


async def test_an_escalation_does_not_offer_it_either(_embedder: None) -> None:
    """An act reaches a person by an escalation's option too: ``admit`` was
    asked only where a tool proposes one."""
    o = await _org()
    op_id, raw = await _delete_default(o)
    request = _request(
        options=[
            OptionIn(
                label="Delete the workflow",
                consequence="It is gone.",
                act=ActIn(operation=op_id, params=raw),
            ),
            OptionIn(label="Keep it", consequence="Nothing changes."),
        ],
        recommended="Keep it",
    )
    task, worker = await o.task(), await o.worker("w")
    await o.move(PERSON, task, "working")
    await o.take(task, worker)
    with pytest.raises(DomainError) as refused:
        async with o.session(AGENT, worker) as s:  # type: ignore[attr-defined]
            await esc_svc.escalate(
                s,
                org_id=o.org,
                actor_id=o.user,
                task_id=task,
                reason=EscalationReason.spec,
                request=request,
                worker_id=worker,
            )
    assert refused.value.code is MessageCode.WORKFLOW_IN_USE
    assert await _listed(o) == {}


async def test_two_states_that_swap_names_are_written(_embedder: None) -> None:
    """A valid edit, offered as one: the write met the unique name halfway
    and refused it after the person confirmed."""
    o = await _org()
    wf, ids = await _workflow(o, "Editorial")
    states = [
        {"id": ids["queued"], "name": "doing", "ord": 0, "is_initial": True},
        {"id": ids["doing"], "name": "queued", "ord": 1},
        {"id": ids["over"], "name": "over", "ord": 2, "is_terminal": True},
    ]
    raw = _edit(wf, ids, states=states, transitions=[["doing", "queued"], ["queued", "over"]])
    asked = str(await _propose(o, "workflows.update", raw))
    shown = await _run(o, "decisions.show", {"decision_id": asked})
    key = next(x["key"] for x in shown["options"] if x["act"])
    await _run(o, "decisions.answer", {"decision_id": asked, "digest": shown["digest"], "key": key})
    rows = await _sql(o, "SELECT id::text, name FROM workflow_states WHERE workflow_id = :w", w=wf)
    assert {r[0]: r[1] for r in rows} == {
        ids["queued"]: "doing",
        ids["doing"]: "queued",
        ids["over"]: "over",
    }
