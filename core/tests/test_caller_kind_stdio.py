"""The MCP stdio transport is a model holding a person's session token
(task 6568cd4d, docs/adr/0066 amendment of 2026-12-08).

An MCP client chooses every call it makes, and nothing on stdio shows that
the person chose one. The session used to open as ``human_api`` with no
subject, which every guard reads as the person: a model decided, revoked and
closed unchecked as the person. Asserted here, each against the place that
decides it:

* the Python classification and the database's (``caller_class()``,
  migration 0074) agree on every actor kind the schema admits;
* a session opened by the stdio transport is a model's to the database
  (``caller_is_model()``) and to the services, so a close and a decision are
  refused to it;
* every act reserved to a person is, on MCP, a tool that proposes it for the
  person to confirm (``test_person_confirmations`` covers the confirmation),
  and the registry refuses one that does not say what it touches;
* the stdio surface does not list the tools that need a credential of the
  model's own, measured on the real ``python -m mycelium_mcp.main`` process
  speaking the protocol.

Mutants, each run against these tests on 2026-12-08 and reverted:

* ``_tenant`` opening stdio as ``human_api`` again: the four session tests
  fail (the session is a person, ``caller_is_model()`` is false, the
  decision is recorded, the close goes through, a worker opens), and so
  does ``test_f4_mcp`` (the timer starts).
* ``human_stdio`` dropped from ``_MEDIATED_KINDS``: ``classify`` answers
  agent, and the parity test and ``test_stdio_is_mediated`` fail. The
  session tests pass: an agent is a model too, so the guards still hold.
* ``human_stdio`` dropped from ``caller_class()``'s mediated branch, in the
  database: the parity test fails (the database says agent, Python says
  mediated).
* ``stdio_surface`` removing nothing: the subprocess test fails, listing
  ``start_timer``, ``stop_timer``, ``task_lease_*``, ``task_pull``.

Observed on 2026-12-09, on 2.6 at e67cb8cd before the correction of the
verification of 6568cd4d: the registry declared three acts with ids that
were not targets and ``whoami`` over stdio pointed at 'worker_open' and
'task_pull', and the two tests written for them failed there. With the
import check of ``operations.operation`` turned off and the target of
``workflows.set_project.workflow_id`` removed, the verification's
``test_every_object_an_act_names_is_shown_by_its_title`` fails; with the
target removed and the check on, the registry refuses to import.

The mutants of the proposal path are recorded in ``test_person_confirmations``.
"""

from __future__ import annotations

import os
import re
import sys
import uuid
from collections.abc import Iterator

import pytest
from _fake_embedder import FakeEmbedder
from pydantic import BaseModel
from sqlalchemy import text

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
from mycelium_mcp.tool_scopes import NEEDS_OWN_CREDENTIAL, TOOL_SCOPES

#: The acts reserved to a person, which MCP proposes instead of doing (task
#: 6568cd4d). Until 2026-12-08 they did the act over stdio, as the person.
PERSON_ACTS = frozenset(
    {
        "accept_suggestion",
        "reject_suggestion",
        "pause_timer",
        "resume_timer",
        "update_time_entry",
        "delete_time_entry",
        "create_workflow",
        "update_workflow",
        "delete_workflow",
        "set_default_workflow",
        "set_project_workflow",
        "gdpr_erase_note",
        "task_decide",
        "task_revoke_decision",
        "resolve_escalation",
        "set_task_budget",
        "set_escalation_threshold",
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


# ----- the session the stdio transport opens -------------------------------


async def test_a_stdio_session_is_a_models() -> None:
    token, org, _ = await _person()
    async with server._tenant(token, org) as (s, _org, _user):
        kind = (
            await s.execute(text("SELECT current_setting('app.current_actor_kind')"))
        ).scalar_one()
        is_model = (await s.execute(text("SELECT caller_is_model()"))).scalar_one()
        current = await caller_svc.current(s)
    assert kind == "human_stdio"
    assert is_model is True
    assert current.is_model


async def test_a_stdio_session_does_not_decide_for_the_person(_embedder: None) -> None:
    """The decision is the person's: refused to the stdio session, with words
    that send the model to the person, and recorded from the person's own."""
    token, org, user = await _person()
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        task = await tasks_svc.create_task(s, org_id=uuid.UUID(org), actor_id=user, title="t")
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
    lease, which a model with no credential of its own cannot take (task
    b871a510). The person's own session closes the same task."""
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
    with pytest.raises(ConflictError) as refused:
        await server.set_task_state(
            token=token,
            org_id=org,
            task_id=str(task.id),
            expected_version=version,
            state_id=str(states["closed"]),
        )
    assert refused.value.params == {"missing": "lease"}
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
    for op_id in ("confirmations.confirm", "confirmations.decline", "confirmations.show"):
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


# ----- what the stdio process lists ----------------------------------------


async def test_whoami_over_stdio_points_at_no_tool_stdio_lacks(_embedder: None) -> None:
    """``whoami`` is what a session reads first. Over stdio it pointed at
    'worker_open' and 'task_pull', which stdio does not list; the HTTP
    surface keeps the pointer (``test_task_possession``)."""
    token, org, _ = await _person()
    me = await server.whoami(token=token, org_id=org)
    pointers = " ".join(str(v) for v in me["pointers"].values())
    named = set(re.findall(r"'([a-z_]+)'", pointers))
    assert not named & NEEDS_OWN_CREDENTIAL, sorted(named & NEEDS_OWN_CREDENTIAL)


async def test_a_stdio_model_has_no_worker() -> None:
    token, org, _ = await _person()
    with pytest.raises(ForbiddenError) as refused:
        await server.worker_open(token=token, org_id=org)
    assert refused.value.code == MessageCode.WORKER_NEEDS_CREDENTIAL


async def test_every_tool_that_needs_a_credential_of_its_own_is_refused_over_stdio(
    _embedder: None,
) -> None:
    """``NEEDS_OWN_CREDENTIAL`` is written by hand: each of its tools is
    called here over stdio, borrowing the worker an agent token of the same
    person opened and holds the task with, and each is refused: that worker
    is not the stdio session's (``worker.not_found``), and the session can
    open none (``worker.needs_credential``, ``time.worker_required``).
    Measured without the lease held, ``task_lease_release`` answers
    ``released: false``, a no-op rather than a refusal; held, as here, it is
    refused. A tool added to the set that stdio can use fails here; one
    missing from it is the limit the ADR states."""
    from tests_helpers import as_agent

    from mycelium_core.errors import DomainError
    from mycelium_core.services import agent_tokens as tokens_svc

    token, org, user = await _person()
    async with tenant_session(org, str(user), actor_kind="human_api") as s:
        raw = (await tokens_svc.mint(s, org_id=uuid.UUID(org), actor_id=user, name="a")).raw
        task = await tasks_svc.create_task(s, org_id=uuid.UUID(org), actor_id=user, title="t")
        state = str(task.state_id)
    tid = str(task.id)
    async with as_agent(raw):
        borrowed = (await server.worker_open(token="", org_id=""))["worker_id"]
        await server.task_lease_acquire(token="", org_id="", task_id=tid, worker_id=borrowed)
    calls = {
        "worker_open": lambda: server.worker_open(token=token, org_id=org),
        "worker_close": lambda: server.worker_close(token=token, org_id=org, worker_id=borrowed),
        "task_pull": lambda: server.task_pull(
            token=token, org_id=org, state_id=state, worker_id=borrowed
        ),
        "task_lease_acquire": lambda: server.task_lease_acquire(
            token=token, org_id=org, task_id=tid, worker_id=borrowed
        ),
        "task_lease_renew": lambda: server.task_lease_renew(
            token=token, org_id=org, task_id=tid, worker_id=borrowed
        ),
        "task_lease_release": lambda: server.task_lease_release(
            token=token, org_id=org, task_id=tid, worker_id=borrowed
        ),
        "start_timer": lambda: server.start_timer(token=token, org_id=org, task_id=tid),
        "stop_timer": lambda: server.stop_timer(token=token, org_id=org, task_id=tid),
    }
    assert set(calls) == NEEDS_OWN_CREDENTIAL
    codes: dict[str, object] = {}
    for name, call in calls.items():
        try:
            codes[name] = await call()
        except DomainError as refused:
            codes[name] = refused.code.value
    assert set(map(str, codes.values())) <= {
        "worker.needs_credential",
        "worker.not_found",
        "task.lease.needs_worker",
        "time.worker_required",
    }, codes


async def test_the_stdio_process_proposes_a_persons_act_and_lists_no_worker_tool() -> None:
    """The real entry point, spoken to over the protocol: what a client of
    ``python -m mycelium_mcp.main`` is offered."""
    from mcp import ClientSession, StdioServerParameters
    from mcp.client.stdio import stdio_client

    params = StdioServerParameters(
        command=sys.executable, args=["-m", "mycelium_mcp.main"], env=dict(os.environ)
    )
    async with stdio_client(params) as (read, write), ClientSession(read, write) as session:
        await session.initialize()
        listed = {t.name for t in (await session.list_tools()).tools}
    assert "create_task" in listed and "add_time_entry" in listed
    assert PERSON_ACTS <= listed, sorted(PERSON_ACTS - listed)
    assert "confirmation_status" in listed
    assert not listed & NEEDS_OWN_CREDENTIAL, sorted(listed & NEEDS_OWN_CREDENTIAL)
