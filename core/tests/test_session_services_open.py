"""Any service opens a session by declaring itself (task 693520a9, docs/adr/0121,
amendment of 2026-12-22), against Postgres.

On 2.6 at f8b09978 a service the server had not been released with could not
open one: an enum and the constraint of migration 0103 both refused its key.

Each guard was seen failing with its protection taken out (2026-12-22): the
reporter's filter in ``reconcile``, the reporter's condition on the arm, the
declaration kept when an opening leaves it out, "not declared" told from
"missing", the printable name, the reserved key.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from pathlib import Path
from typing import Any

import pytest
import sqlalchemy as sa
from pydantic import ValidationError
from sqlalchemy.exc import IntegrityError

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.agent_session import (
    AgentSession,
    HostCapability,
    SessionReporter,
    missing_capabilities,
)
from mycelium_core.operations.sessions import SessionOpenIn, SessionReconcileIn, session_row
from mycelium_core.services import agent_sessions as svc
from mycelium_core.services import session_resets as resets_svc
from mycelium_core.services.auth import signup

NEW = "a-service-nobody-named"
DRIVER = SessionReporter.ORCHESTRATOR
HOOKS = SessionReporter.HOOKS


async def _org() -> tuple[uuid.UUID, uuid.UUID]:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="SVC",
        )
    return r.org_id, r.user_id


def _token(org: uuid.UUID, user: uuid.UUID, token: str) -> Any:
    return tenant_session(str(org), str(user), actor_kind="mcp_token", actor_subject_id=token)


async def _open(org: uuid.UUID, user: uuid.UUID, token: str, **said: Any) -> uuid.UUID:
    """An opening as the operation makes it: checked by its input model."""
    p = SessionOpenIn(**{"agent": NEW, "host_ref": "r-1", "machine": "lab", **said})
    async with _token(org, user, token) as s:
        row, _, _ = await resets_svc.open_session(
            s,
            org_id=org,
            actor_id=user,
            agent=p.agent,
            agent_name=p.agent_name,
            capabilities=p.capabilities,
            reported_by=p.reported_by,
            host_ref=p.host_ref,
            project=p.project,
            machine=p.machine,
            accepts_messages=p.accepts_messages,
        )
        return row.id


async def _row(org: uuid.UUID, user: uuid.UUID, sid: uuid.UUID) -> Any:
    async with tenant_session(str(org), str(user)) as s:
        views = await svc.overview(s, org_id=org, actor_id=user)
        return next(session_row(v, is_person=True) for v in views if v.session_id == sid)


async def test_a_service_named_nowhere_opens_a_session_and_is_listed_as_it_declares() -> None:
    org, user = await _org()
    sid = await _open(
        org,
        user,
        str(uuid.uuid4()),
        agent_name="Nobody's <b>Agent</b>",
        capabilities=["resume", "permission_prompts", "messages_in_turn"],
        reported_by="orchestrator",
        accepts_messages=True,
    )
    row = await _row(org, user, sid)
    assert (row.agent, row.agent_name) == (NEW, "Nobody's <b>Agent</b>")
    assert row.reported_by is DRIVER
    assert row.missing_capabilities == [
        HostCapability.CONTEXT_INJECTION,
        HostCapability.WAKE,
        HostCapability.USAGE_EXPORT,
        HostCapability.HUB_SESSION_ID,
    ]


async def test_a_key_alone_opens_a_session_that_says_nothing_was_declared() -> None:
    """What a CLI released before the declaration sends."""
    org, user = await _org()
    token = str(uuid.uuid4())
    sid = await _open(org, user, token, agent="claude_code")
    row = await _row(org, user, sid)
    assert (row.agent_name, row.missing_capabilities) == (None, None)
    assert row.reported_by is HOOKS

    # Declared once, it is kept by a later opening with the key alone.
    assert sid == await _open(
        org, user, token, agent="claude_code", agent_name="Claude Code", capabilities=["wake"]
    )
    assert sid == await _open(org, user, token, agent="claude_code", accepts_messages=True)
    row = await _row(org, user, sid)
    assert row.agent_name == "Claude Code"
    assert HostCapability.WAKE not in row.missing_capabilities
    assert HostCapability.LIVE_REGISTRY in row.missing_capabilities


@pytest.mark.parametrize(
    "said",
    [
        {"capabilities": ["teleport"]},
        {"agent": "Claude Code"},
        {"agent": ""},
        {"agent": "a" * 33},
        {"agent": "x\n"},
        {"agent": "../x"},
        {"agent": "unknown"},
        {"agent_name": "\x1b[2Jgone"},
        {"agent_name": "abc\u202egnp"},
        {"agent_name": ""},
        {"agent_name": "n" * 65},
        {"reported_by": "somebody"},
    ],
)
def test_a_malformed_declaration_is_refused(said: dict[str, Any]) -> None:
    with pytest.raises(ValidationError):
        SessionOpenIn(**{"agent": NEW, "host_ref": "r", **said})
    if "agent" in said:
        with pytest.raises(ValidationError):
            SessionReconcileIn(agent=said["agent"], machine="lab", alive=[])


@pytest.mark.parametrize(
    "values",
    [
        {"agent": "Not A Key"},
        {"agent": "x\n"},
        {"agent": "unknown"},
        {"capabilities": ["wake", "teleport"]},
        {"reported_by": "somebody"},
    ],
)
async def test_the_database_refuses_what_the_input_would(values: dict[str, Any]) -> None:
    org, user = await _org()
    sid = await _open(org, user, str(uuid.uuid4()))
    with pytest.raises(IntegrityError):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(sa.update(AgentSession).where(AgentSession.id == sid).values(**values))


async def test_a_reconcile_closes_only_the_sessions_its_reporter_reports() -> None:
    """A host need not list what the orchestrator drives: with one key, token
    and machine, the hooks' empty list closed the driven session too."""
    org, user = await _org()
    token = str(uuid.uuid4())
    ids = {
        by: await _open(org, user, token, host_ref=f"r-{by}", reported_by=by.value)
        for by in SessionReporter
    }
    for by, other in ((HOOKS, DRIVER), (DRIVER, HOOKS)):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                sa.update(AgentSession)
                .where(AgentSession.id.in_(ids.values()))
                .values(
                    last_seen_at=dt.datetime.now(dt.UTC) - dt.timedelta(minutes=10),
                    closed_at=None,
                    closed_reason=None,
                )
            )
        async with _token(org, user, token) as s:
            done = await svc.reconcile(
                s,
                org_id=org,
                actor_id=user,
                agent=NEW,
                machine="lab",
                alive=[f"r-{other}"],
                reported_by=by,
            )
        assert (done.closed, done.confirmed) == ([ids[by]], [])


async def test_a_person_taking_a_driven_session_to_a_terminal_makes_the_hooks_report_it() -> None:
    org, user = await _org()
    token = str(uuid.uuid4())
    sid = await _open(org, user, token, reported_by="orchestrator")
    assert sid == await _open(org, user, token)
    assert (await _row(org, user, sid)).reported_by is HOOKS


async def test_a_driven_session_draws_no_arm_of_the_restart_experiment() -> None:
    org, user = await _org()
    async with tenant_session(str(org), str(user), actor_kind="human_api") as s:
        await resets_svc.authorize(s, org_id=org, actor_id=user, project="p")
    token = str(uuid.uuid4())
    arms = {}
    for by in SessionReporter:
        sid = await _open(org, user, token, host_ref=by, project="p", reported_by=by.value)
        async with tenant_session(str(org), str(user)) as s:
            arms[by] = await s.scalar(
                sa.select(AgentSession.reset_arm).where(AgentSession.id == sid)
            )
    assert arms[HOOKS] in ("A", "B")
    assert arms[DRIVER] is None


def test_every_capability_applies_to_some_reporter() -> None:
    lacking = {c for by in SessionReporter for c in missing_capabilities([], reported_by=by) or []}
    assert lacking == set(HostCapability)


def _alembic(step: str, revision: str) -> None:
    from alembic import command
    from alembic.config import Config

    getattr(command, step)(
        Config(str(Path(__file__).resolve().parents[1] / "alembic.ini")), revision
    )


@pytest.mark.usefixtures("own_migrated_database")
async def test_the_migration_keeps_every_row_with_the_name_and_gaps_it_showed() -> None:
    org, user = await _org()
    token = str(uuid.uuid4())
    keys = ("claude_code", "codex", "gemini_cli", "agy")
    old = {k: await _open(org, user, token, agent=k) for k in keys}
    new = await _open(org, user, token)
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    try:
        await asyncio.to_thread(_alembic, "downgrade", "0119")
        with engine.connect() as c:
            left = {
                r.id: r.agent for r in c.execute(sa.text("SELECT id, agent FROM agent_sessions"))
            }
        assert left == {sid: k for k, sid in old.items()}
        assert new not in left
        await asyncio.to_thread(_alembic, "upgrade", "head")
    finally:
        engine.dispose()
    rows = {k: await _row(org, user, sid) for k, sid in old.items()}
    assert {k: r.agent_name for k, r in rows.items()} == {
        "claude_code": "Claude Code",
        "codex": "Codex",
        "gemini_cli": "Gemini CLI",
        "agy": "Antigravity (agy)",
    }
    # As the server's own table had them at f8b09978, without a relay.
    assert {k: [c.value for c in r.missing_capabilities] for k, r in rows.items()} == {
        "claude_code": ["wake"],
        "codex": ["live_registry", "wake", "hub_session_id"],
        "gemini_cli": ["live_registry", "wake"],
        "agy": ["live_registry", "wake", "hub_session_id"],
    }
    assert {r.reported_by for r in rows.values()} == {HOOKS}
