"""Who a stdio MCP session is (task 6568cd4d, docs/adr/0066 amendment of
2026-12-08, rewritten on 2026-12-09).

An MCP client chooses every call it makes. Until 2026-12-08 stdio opened its
sessions as ``human_api`` with no subject, the person: a model decided,
revoked and closed unchecked as the person. From 2026-12-08 to 2026-12-09 it
opened them as ``human_stdio``, a model holding the person's session token;
the model could use that token on REST too. Since 2026-12-09 stdio calls with
an agent token, as HTTP does (``test_mcp_stdio_agent_token``), so its
sessions are ``mcp_token``. Asserted here, each against the place that
decides it:

* the Python classification and the database's (``caller_class()``,
  migration 0074) agree on every actor kind the schema admits, the
  ``human_stdio`` rows written before included;
* a session a stdio model opens is a model's to the database
  (``caller_is_model()``) and to the services, so a close and a decision are
  refused to it;
* every act reserved to a person is, on MCP, a tool that proposes it for the
  person to confirm as a decision request (``test_decision_requests`` and the
  API's confirmation tests cover the answer),
  and the registry refuses one that does not say what it touches;
* the stdio process lists every tool, the person's acts as proposals and the
  worker verbs included, measured on ``python -m mycelium_mcp.main``.

Mutants, each run against these tests and reverted:

* ``_tenant`` opening the session as ``human_api`` (2026-12-08, against the
  ``human_stdio`` session then): the session tests fail.
* ``human_stdio`` dropped from ``_MEDIATED_KINDS``, or from
  ``caller_class()``'s mediated branch in the database: the parity test
  fails.

Observed on 2026-12-09, on 2.6 at e67cb8cd before the correction of the
verification of 6568cd4d: the registry declared three acts with ids that
were not targets and ``whoami`` over stdio pointed at 'worker_open' and
'task_pull', and the two tests written for them failed there. With the
import check of ``operations.operation`` turned off and the target of
``workflows.set_project.workflow_id`` removed, the verification's
``test_every_object_an_act_names_is_shown_by_its_title`` fails; with the
target removed and the check on, the registry refuses to import.

The mutants of the proposal path are recorded in the API's confirmation tests.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from pydantic import BaseModel, Field
from sqlalchemy import text
from tests_helpers import live_api, stdio_agent, stdio_params

from mycelium_core import operations as ops
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.mcp_scopes import HUMAN_ONLY
from mycelium_core.models.person_decision import DecisionKind
from mycelium_core.services import caller as caller_svc
from mycelium_core.services import person_decisions as decisions_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import signup
from mycelium_mcp import server
from mycelium_mcp.op_tools import PROPOSE_NOTE, PROPOSE_SCOPE, TOOL_OPERATIONS
from mycelium_mcp.tool_scopes import TOOL_SCOPES

#: The acts reserved to a person, which MCP proposes instead of doing (task
#: 6568cd4d). Until 2026-12-08 they did the act over stdio, as the person.
PERSON_ACTS = frozenset(
    {
        "accept_suggestion",
        "reject_suggestion",
        "update_time_entry",
        "delete_time_entry",
        "create_workflow",
        "update_workflow",
        "delete_workflow",
        "set_default_workflow",
        "set_project_workflow",
        "gdpr_erase_note",
        "task_decide",
        "task_decide_and_close",
        "task_revoke_decision",
        "set_task_budget",
        "set_escalation_threshold",
        "set_escalation_deadlines",
        "mute_session",
        "set_session_alerts",
        "agent_order_write",
        "agent_order_withdraw",
        "agent_machine_stop",
        "agent_stop_all",
        "methods_activate",
        "methods_stop",
        "release_dependency_hold",
        "garden_review_approve",
        "garden_review_reject",
        "garden_review_remove",
        "garden_proposal_decide",
        "garden_proposal_reopen",
        "garden_delegated_revert",
        "choose_reference_target",
        "record_link_proposals_shown",
        "accept_link_proposal",
        "reject_link_proposal",
        "kg_review_approve",
        "kg_review_reject",
    }
)


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _person() -> tuple[str, str, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="STDIO",
        )
    assert r.token is not None
    return r.token, str(r.org_id), r.user_id


# ----- one classification, in Python and in the database -------------------


async def _kinds_the_schema_admits() -> list[str]:
    async with admin_session() as s:
        definition = (
            await s.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'ck_activity_log_actor_kind'"
                )
            )
        ).scalar_one()
    kinds = re.findall(r"'([a-z_]+)'", definition)
    assert "human_stdio" in kinds and "human_telegram" in kinds, definition
    return kinds


async def test_the_database_classifies_every_kind_as_python_does() -> None:
    """``caller_class()`` mirrors ``services.caller.classify`` by hand: two
    copies of one rule, so their agreement is measured over every kind the
    schema admits, with a subject and without one."""
    _, org, user = await _person()
    for kind in await _kinds_the_schema_admits():
        for subject in (None, str(uuid.uuid4())):
            async with tenant_session(
                org, str(user), actor_kind=kind, actor_subject_id=subject
            ) as s:
                db_class, db_model = (
                    await s.execute(text("SELECT caller_class(), caller_is_model()"))
                ).one()
            expected = caller_svc.classify(kind, subject)
            assert db_class == expected.cls.value, (kind, subject, db_class)
            assert db_model is expected.is_model, (kind, subject)


def test_stdio_is_mediated() -> None:
    assert caller_svc.classify("human_stdio", None).cls is caller_svc.CallerClass.mediated
    assert caller_svc.classify("human_api", None).cls is caller_svc.CallerClass.person


# ----- the session a stdio model opens --------------------------------------


async def test_a_stdio_session_is_a_models() -> None:
    token, org, _ = await _person()
    await stdio_agent(token, org)
    async with server._tenant(token, org) as (s, _org, _user):
        kind = (
            await s.execute(text("SELECT current_setting('app.current_actor_kind')"))
        ).scalar_one()
        is_model = (await s.execute(text("SELECT caller_is_model()"))).scalar_one()
        current = await caller_svc.current(s)
    assert kind == "mcp_token"
    assert is_model is True
    assert current.is_model


async def test_a_stdio_session_does_not_decide_for_the_person(_embedder: None) -> None:
    """The decision is the person's: refused to the stdio session, with words
    that send the model to the person, and recorded from the person's own."""
    token, org, user = await _person()
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        task = await tasks_svc.create_task(s, org_id=uuid.UUID(org), actor_id=user, title="t")
    await stdio_agent(token, org)
    with pytest.raises(ForbiddenError) as refused:
        async with server._tenant(token, org) as (s, o, u):
            await decisions_svc.decide(
                s,
                org_id=o,
                actor_id=u,
                kind=DecisionKind.wontfix,
                task_ids=[task.id],
                reason="a model's own",
            )
    assert refused.value.code == MessageCode.PERSON_DECISION_PERSON_ONLY
    assert "web app" in str(refused.value) and "mycelium auth unlock" in str(refused.value)
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        await decisions_svc.decide(
            s,
            org_id=uuid.UUID(org),
            actor_id=user,
            kind=DecisionKind.wontfix,
            task_ids=[task.id],
            reason="the person's",
        )


async def test_a_stdio_session_does_not_close_work(_embedder: None) -> None:
    """Over the tool a client calls: ``set_task_state`` into a closing state,
    which a person's session reaches with no check and a model's only under a
    lease it took as its worker (task b871a510): without one the move is
    refused. The person's own session closes the same task."""
    from sqlalchemy import select

    from mycelium_core.models.workflow import WorkflowState
    from mycelium_core.services import workflow as wf_svc

    token, org, user = await _person()
    org_id = uuid.UUID(org)
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        w = await wf_svc.create_workflow(
            s,
            org_id=org_id,
            actor_id=user,
            name="stdio",
            states=[
                wf_svc.StateSpec(name="queued", ord=0, is_initial=True),
                wf_svc.StateSpec(name="working", ord=1),
                wf_svc.StateSpec(name="closed", ord=2, is_terminal=True),
            ],
            transitions=[("queued", "working"), ("working", "closed")],
        )
        await wf_svc.set_default_workflow(s, org_id=org_id, actor_id=user, workflow_id=w.id)
        states = {
            row.name: row.id
            for row in (
                await s.execute(select(WorkflowState).where(WorkflowState.workflow_id == w.id))
            ).scalars()
        }
        task = await tasks_svc.create_task(s, org_id=org_id, actor_id=user, title="t")
        version = await tasks_svc.set_state(
            s,
            org_id=org_id,
            actor_id=user,
            task_id=task.id,
            expected_version=task.version,
            state_id=states["working"],
        )
    await stdio_agent(token, org)
    with pytest.raises(ConflictError) as refused:
        await server.set_task_state(
            token=token,
            org_id=org,
            task_id=str(task.id),
            expected_version=version,
            state_id=str(states["closed"]),
        )
    assert refused.value.code == MessageCode.LEASE_REQUIRED, refused.value
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        await tasks_svc.set_state(
            s,
            org_id=org_id,
            actor_id=user,
            task_id=task.id,
            expected_version=version,
            state_id=states["closed"],
        )


# ----- every act reserved to a person is a proposal on MCP -----------------


async def test_every_persons_act_is_a_proposal_on_mcp() -> None:
    """Listed, described as a proposal, and costing ``person:propose``: a
    scope list without it reaches none of them."""
    tools = {t.name: t for t in await server.mcp.list_tools()}
    for name in sorted(PERSON_ACTS):
        assert name in tools, name
        assert (tools[name].description or "").startswith(PROPOSE_NOTE), name
        assert TOOL_SCOPES[name] == PROPOSE_SCOPE, name
    token = server._PRINCIPAL_SCOPE.set(["tasks:write", "notes:write", "time:write"])
    try:
        assert not [n for n in PERSON_ACTS if server._scope_permits(n)]
    finally:
        server._PRINCIPAL_SCOPE.reset(token)


def test_every_operation_reserved_to_a_person_is_proposed_by_one_tool() -> None:
    human_only = {
        o.id for o in ops.load_all().values() if o.access is HUMAN_ONLY and o.only != "rest"
    }
    bound = {op_id for op_id in TOOL_OPERATIONS.values()}
    assert human_only == {TOOL_OPERATIONS[n] for n in PERSON_ACTS}
    assert human_only <= bound
    assert not [n for n, k in TOOL_SCOPES.items() if k is HUMAN_ONLY]
    for op_id in ("decisions.answer", "decisions.show", "decisions.pending"):
        assert ops.get(op_id).only == "rest", op_id
        assert op_id not in bound, op_id


def test_the_registry_refuses_a_persons_act_that_names_nothing_it_touches() -> None:
    class _In(BaseModel):
        task_id: uuid.UUID

    async def fn(_ctx: ops.OpCtx, _p: _In) -> None:
        return None

    with pytest.raises(ValueError, match="names the objects it touches"):
        ops.operation(
            "tasks._probe_person_act",
            domain="tasks",
            kind=ops.Kind.WRITE,
            access=HUMAN_ONLY,
            params=_In,
            result=None,
        )(fn)
    with pytest.raises(ValueError, match="is not an argument"):
        ops.operation(
            "tasks._probe_person_act",
            domain="tasks",
            kind=ops.Kind.WRITE,
            access=HUMAN_ONLY,
            params=_In,
            result=None,
            targets=(ops.Target("tasks", "note_id"),),
        )(fn)
    assert "tasks._probe_person_act" not in ops.REGISTRY


def test_the_registry_refuses_a_persons_act_with_an_id_that_is_not_a_target() -> None:
    """Every id an act reserved to a person takes names an object the person
    must read by its title, and whose change must refuse the confirmation.
    An optional id or a list of ids is one too. Before 6568cd4d's
    correction, ``workflows.set_project.workflow_id``,
    ``garden.references.choose.target_id`` and ``time.entry.update``'s
    ``task_id`` and ``note_id`` were bare ids on the page; with this check
    removed the three declarations import again without their targets."""

    class _In(BaseModel):
        task_id: uuid.UUID
        note_id: uuid.UUID | None = None
        tag_ids: list[uuid.UUID] = []

    async def fn(_ctx: ops.OpCtx, _p: _In) -> None:
        return None

    for declared, missing in (
        ((ops.Target("tasks", "task_id"),), "note_id"),
        ((ops.Target("tasks", "task_id"), ops.Target("notes", "note_id")), "tag_ids"),
    ):
        with pytest.raises(ValueError, match=f"'{missing}'"):
            ops.operation(
                "tasks._probe_person_act",
                domain="tasks",
                kind=ops.Kind.WRITE,
                access=HUMAN_ONLY,
                params=_In,
                result=None,
                targets=declared,
            )(fn)
    assert "tasks._probe_person_act" not in ops.REGISTRY


def test_the_registry_refuses_a_persons_act_with_a_null_it_does_not_explain() -> None:
    """A person reads an act before it runs. A null that removes a value
    and one that leaves it as it is look the same in the arguments, and
    the page shows only the first (``person_acts.describe``): an optional
    argument that does not say which it is would be shown wrong one way or
    the other. Declared, the act registers."""

    class _In(BaseModel):
        task_id: uuid.UUID
        memo: str | None = None
        limit: int | None = Field(None, json_schema_extra=ops.null(ops.NullMeans.clears))

    async def fn(_ctx: ops.OpCtx, _p: _In) -> None:
        return None

    with pytest.raises(ValueError, match=r"\['memo'\] may be null"):
        ops.operation(
            "tasks._probe_person_act",
            domain="tasks",
            kind=ops.Kind.WRITE,
            access=HUMAN_ONLY,
            params=_In,
            result=None,
            targets=(ops.Target("tasks", "task_id"),),
        )(fn)
    assert "tasks._probe_person_act" not in ops.REGISTRY

    class _Declared(_In):
        memo: str | None = Field(None, json_schema_extra=ops.null(ops.NullMeans.keeps))

    try:
        ops.operation(
            "tasks._probe_person_act",
            domain="tasks",
            kind=ops.Kind.WRITE,
            access=HUMAN_ONLY,
            params=_Declared,
            result=None,
            targets=(ops.Target("tasks", "task_id"),),
        )(fn)
        assert ops.REGISTRY["tasks._probe_person_act"].params is _Declared
    finally:
        ops.REGISTRY.pop("tasks._probe_person_act", None)


# ----- what the stdio process lists ----------------------------------------


async def test_the_stdio_process_proposes_a_persons_act_and_lists_the_worker_tools() -> None:
    """The real entry point, spoken to over the protocol: what a client of
    ``python -m mycelium_mcp.main`` is offered. With a credential of its own
    a model on stdio opens a worker and takes a task, which it could not
    while it carried the person's session token."""
    from mcp import ClientSession
    from mcp.client.stdio import stdio_client

    from mycelium_core.services import agent_tokens as agent_tokens_svc

    _, org, user = await _person()
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        raw = (
            await agent_tokens_svc.mint(s, org_id=uuid.UUID(org), actor_id=user, name="stdio")
        ).raw
    # stdio is a client of a real server since docs/adr/0117.
    async with (
        live_api() as origin,
        stdio_client(stdio_params(raw, origin)) as (read, write),
        ClientSession(read, write) as session,
    ):
        await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
        opened = await session.call_tool("worker_open", {})
    assert "create_task" in listed and "add_time_entry" in listed
    assert PERSON_ACTS <= listed, sorted(PERSON_ACTS - listed)
    assert "decision_status" in listed
    worker_tools = {"worker_open", "task_pull", "task_lease_acquire", "start_timer"}
    assert worker_tools <= listed, sorted(worker_tools - listed)
    assert not opened.isError, opened.content
