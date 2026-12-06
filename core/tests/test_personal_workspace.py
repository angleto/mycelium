"""A personal workspace has one member, and no account-wide credential
reaches it (docs/adr/0101, migration 0059).

Real PostgreSQL throughout: the rules are the database's (two triggers and
``credential_reaches_workspace``), so a test that stubbed the session would
be testing the service's pre-check and nothing else. Each guard is driven
twice where it has two layers: through the service, which must refuse with
a ``MessageCode``, and around it, by SQL that skips the service, which the
trigger must still refuse.

Seen failing on 2026-12-06: with ``_admit_credential`` removed from
``tenant_session`` the two credential-door tests fail; with the two
triggers disabled, the trigger test and the marking test fail.
"""

from __future__ import annotations

import os
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.agent_token import WorkspaceBinding
from mycelium_core.models.note import NoteKind
from mycelium_core.services import agent_tokens, capability_tokens
from mycelium_core.services import memberships as mem_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.auth import (
    create_org_for_user,
    delete_org_for_user,
    set_workspace_personal,
    signup,
)


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _person(name: str = "Home") -> tuple[uuid.UUID, uuid.UUID, str]:
    email = _email()
    async with admin_session() as s:
        r = await signup(s, email=email, password="pw-strong-123", org_name=name)
    return r.org_id, r.user_id, email


async def _mark(org: uuid.UUID, user: uuid.UUID, personal: bool = True) -> None:
    async with admin_session() as s:
        await set_workspace_personal(s, user_id=user, org_id=org, personal=personal)


# --- only the owner is a member ---------------------------------------------


async def test_the_service_refuses_a_second_member_of_a_personal_workspace() -> None:
    org, owner, _ = await _person()
    _, _, other_email = await _person("Other")
    await _mark(org, owner)
    for role in ("member", "guest"):
        with pytest.raises(DomainError) as e:
            async with tenant_session(str(org), str(owner)) as s:
                await mem_svc.add_member(
                    s, org_id=org, actor_id=owner, email=other_email, role=role
                )
        assert e.value.code is MessageCode.WORKSPACE_PERSONAL_MEMBERS_REFUSED


async def test_the_trigger_refuses_a_second_member_when_the_service_is_skipped() -> None:
    """The SECURITY DEFINER ``add_org_member`` and a plain INSERT, both of
    which a future code path could reach without the service's check."""
    org, owner, _ = await _person()
    _, other, other_email = await _person("Other")
    await _mark(org, owner)
    with pytest.raises(DBAPIError, match=r"workspace\.personal_members_refused"):
        async with tenant_session(str(org), str(owner)) as s:
            await s.execute(
                text("SELECT add_org_member(:o, :a, :e, 'guest')"),
                {"o": str(org), "a": str(owner), "e": other_email},
            )
    with pytest.raises(DBAPIError, match=r"workspace\.personal_members_refused"):
        async with tenant_session(str(org), str(owner)) as s:
            await s.execute(
                text("INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"),
                {"o": str(org), "u": str(other)},
            )


async def test_marking_is_refused_while_someone_else_is_a_member() -> None:
    org, owner, _ = await _person()
    _, other, other_email = await _person("Other")
    async with tenant_session(str(org), str(owner)) as s:
        await mem_svc.add_member(s, org_id=org, actor_id=owner, email=other_email, role="guest")

    with pytest.raises(DomainError) as e:
        await _mark(org, owner)
    assert e.value.code is MessageCode.WORKSPACE_PERSONAL_NOT_SOLE

    # The trigger refuses it as well when the service is skipped.
    with pytest.raises(DBAPIError, match=r"workspace\.personal_not_sole"):
        async with admin_session() as s:
            await s.execute(
                text("SELECT set_organization_personal(:o, :u, true)"),
                {"o": str(org), "u": str(owner)},
            )

    # The guest cannot mark it either, and is told it is the owner's act.
    with pytest.raises(ForbiddenError) as f:
        await _mark(org, other)
    assert f.value.code is MessageCode.WORKSPACE_NOT_OWNER

    # Once the owner removes the guest, marking goes through.
    async with tenant_session(str(org), str(owner)) as s:
        await mem_svc.remove_member(s, org_id=org, actor_id=owner, target_user_id=other)
    await _mark(org, owner)


async def test_unmarking_lets_members_in_again() -> None:
    org, owner, _ = await _person()
    _, _, other_email = await _person("Other")
    await _mark(org, owner)
    await _mark(org, owner, personal=False)
    async with tenant_session(str(org), str(owner)) as s:
        await mem_svc.add_member(s, org_id=org, actor_id=owner, email=other_email, role="member")


# --- account-wide credentials -------------------------------------------------


async def _mint(org: uuid.UUID, user: uuid.UUID, binding: WorkspaceBinding) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        m = await agent_tokens.mint(
            s, org_id=org, actor_id=user, name="t", workspace_binding=binding
        )
        return m.token.id


async def test_an_account_credential_is_refused_at_the_door_of_a_personal_workspace() -> None:
    """``tenant_session`` is the door every surface passes through, so the
    refusal is asserted there; the REST and MCP tests drive it end to end."""
    org, owner, _ = await _person()
    token = await _mint(org, owner, WorkspaceBinding.account)
    confined = await _mint(org, owner, WorkspaceBinding.workspace)

    # Ordinary workspace: both reach it.
    for t in (token, confined):
        async with tenant_session(str(org), str(owner), actor_subject_id=str(t)):
            pass

    await _mark(org, owner)
    with pytest.raises(ForbiddenError) as e:
        async with tenant_session(str(org), str(owner), actor_subject_id=str(token)):
            pass
    assert e.value.code is MessageCode.AGENT_PERSONAL_WORKSPACE
    # The credential minted for this workspace keeps working, and so does
    # the person's own session (no subject).
    async with tenant_session(str(org), str(owner), actor_subject_id=str(confined)):
        pass
    async with tenant_session(str(org), str(owner)):
        pass


async def test_a_capability_inherits_the_reach_of_the_token_that_minted_it() -> None:
    org, owner, _ = await _person()
    token = await _mint(org, owner, WorkspaceBinding.account)
    async with tenant_session(str(org), str(owner), actor_subject_id=str(token)) as s:
        cap = await capability_tokens.mint(
            s,
            org_id=org,
            actor_id=owner,
            action="attachment_upload",
            resource_kind="note",
            resource_id=uuid.uuid4(),
        )
    # The capability branch of the part-body stream opens its session with
    # the capability's own id as the subject.
    async with tenant_session(str(org), str(owner), actor_subject_id=str(cap.token_id)):
        pass
    await _mark(org, owner)
    with pytest.raises(ForbiddenError) as e:
        async with tenant_session(str(org), str(owner), actor_subject_id=str(cap.token_id)):
            pass
    assert e.value.code is MessageCode.AGENT_PERSONAL_WORKSPACE


async def test_no_account_credential_is_minted_in_a_personal_workspace() -> None:
    org, owner, _ = await _person()
    await _mark(org, owner)
    with pytest.raises(DomainError) as e:
        await _mint(org, owner, WorkspaceBinding.account)
    assert e.value.code is MessageCode.AGENT_ACCOUNT_BINDING_PERSONAL
    # A credential for this workspace alone is how the owner's own
    # connector reaches it.
    await _mint(org, owner, WorkspaceBinding.workspace)


async def test_a_device_login_is_not_approved_from_a_personal_workspace() -> None:
    from mycelium_core.services import device_authorization as device_svc

    org, owner, _ = await _person()
    await _mark(org, owner)
    async with admin_session() as s:
        opened = await device_svc.open_request(s, client="extension", origin_ip="203.0.113.7")
    with pytest.raises(DomainError) as e:
        async with tenant_session(str(org), str(owner)) as s:
            await device_svc.approve(s, user_code=opened.user_code, approver_id=owner, org_id=org)
    assert e.value.code is MessageCode.AGENT_ACCOUNT_BINDING_PERSONAL


# --- erasure ------------------------------------------------------------------

_ERASED = ("notes", "tasks", "memory_blobs", "kg_entity", "attachments", "memberships")


def _owner_engine() -> sa.Engine:
    # The owner connection sees every tenant, so the count below is of the
    # rows that exist, not of the rows a tenant session is allowed to see.
    return sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)


def _count(org: uuid.UUID) -> dict[str, int]:
    engine = _owner_engine()
    try:
        with engine.connect() as conn:
            return {
                t: conn.execute(
                    sa.text(f"SELECT count(*) FROM {t} WHERE org_id = :o"),  # noqa: S608 (table names are the literal tuple above)
                    {"o": org},
                ).scalar_one()
                for t in _ERASED
            }
    finally:
        engine.dispose()


async def test_deleting_a_personal_workspace_erases_its_rows() -> None:
    """Retention is until the owner erases it, and erasing is deleting the
    workspace: every org-scoped row goes with it by cascade."""
    _, owner, _ = await _person("Work")
    async with admin_session() as s:
        org = await create_org_for_user(s, user_id=owner, name="Me")
    await _mark(org, owner)
    async with tenant_session(str(org), str(owner)) as s:
        note = await notes_svc.create_note(
            s, org_id=org, actor_id=owner, kind=NoteKind.text, title="sleep", text="7h"
        )
        await tasks_svc.create_task(s, org_id=org, actor_id=owner, title="checkup")
        await s.execute(
            text("INSERT INTO memory_blobs (org_id, text) VALUES (:o, 'resting hr 52')"),
            {"o": org},
        )
        await s.execute(
            text(
                "INSERT INTO kg_entity (org_id, entity_type, name, normalized_name) "
                "VALUES (:o, 'concept', 'Resting HR', 'resting hr')"
            ),
            {"o": org},
        )
        await s.execute(
            text(
                "INSERT INTO attachments (org_id, note_id, filename, mime_type, size_bytes, "
                "data, uploaded_by) VALUES (:o, :n, 'ecg.pdf', 'application/pdf', 3, "
                "'abc', :u)"
            ),
            {"o": org, "n": note.id, "u": owner},
        )
    before = _count(org)
    assert all(before[t] >= 1 for t in _ERASED), before

    async with admin_session() as s:
        await delete_org_for_user(s, user_id=owner, org_id=org)
    assert _count(org) == dict.fromkeys(_ERASED, 0)


async def test_the_person_cannot_be_removed_before_their_personal_workspace() -> None:
    """``ON DELETE NO ACTION``: deleting the user row is refused while their
    personal workspace exists, instead of quietly un-personalising it."""
    org, owner, _ = await _person()
    await _mark(org, owner)
    engine = _owner_engine()
    try:
        with (
            pytest.raises(sa.exc.IntegrityError, match="fk_organizations_personal_owner_id_users"),
            engine.begin() as conn,
        ):
            conn.execute(sa.text("DELETE FROM users WHERE id = :u"), {"u": owner})
    finally:
        engine.dispose()
