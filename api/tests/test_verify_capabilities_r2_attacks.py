"""Second adversarial verification of task 70138d5e (round 2, on 73d75f6b).

Written by a verifier who did not author the change. Every test asserts the
secure behaviour; a red one is a finding.

a. The birth check (``capability_tokens_born_usable``) under concurrency:
   a mint racing a reactivation, a deactivation, a demotion or a user
   lapse, many interleavings, no deadlock and no grant that outlives a lapse.
   Whether the application role can make a grant outlive a lapse by writing
   the columns the rule compares against.
b. ``agent_tokens.authority_since``: every restart condition, and whether
   the application role can move it.
"""

from __future__ import annotations

import asyncio
import os
import random
import uuid
from typing import Any

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from test_verify_capabilities_attacks import (  # type: ignore[import-not-found]
    _assistant,
    _grant,
    _second_member,
    _sql,
    _usable,
    _workspace,
)

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.services import capability_tokens as cap_svc

_ROUNDS = 24
_SOURCES = ("assistant", "membership", "user")


def _is_deadlock(exc: BaseException) -> bool:
    seen: BaseException | None = exc
    while seen is not None:
        if "deadlock" in str(seen).lower() or "40P01" in str(seen):
            return True
        seen = seen.__cause__ or seen.__context__
    return False


async def _set_source(
    s: Any, source: str, live: bool, *, org: uuid.UUID, user: uuid.UUID, assistant: uuid.UUID
) -> None:
    if source == "assistant":
        await s.execute(
            text("UPDATE ai_assistants SET is_active = :v WHERE id = :a"),
            {"v": live, "a": assistant},
        )
    elif source == "membership":
        await s.execute(
            text(
                "UPDATE memberships SET role = CASE WHEN :v THEN 'member'::role "
                "ELSE 'guest'::role END WHERE org_id = :o AND user_id = :u"
            ),
            {"v": live, "o": org, "u": user},
        )
    else:
        await s.execute(
            text("UPDATE users SET is_active = :v WHERE id = :u"), {"v": live, "u": user}
        )


async def _round(source: str, *, lapse: bool, mint_first: bool, jitter: float) -> dict[str, Any]:
    """One interleaving. ``lapse``: the source goes off while the mint runs;
    otherwise it comes back. ``mint_first``: the mint's INSERT is issued
    before the change's UPDATE (both transactions already open)."""
    org, owner, _t = await _workspace()
    user = await _second_member(org)
    assistant, token_id, _b = await _assistant(org, user)
    if not lapse:
        async with tenant_session(str(org), str(owner)) as s:
            await _set_source(s, source, False, org=org, user=user, assistant=assistant)

    mint_open = asyncio.Event()
    change_open = asyncio.Event()
    first_done = asyncio.Event()
    out: dict[str, Any] = {"minted": None, "mint_error": None, "change_error": None}

    async def mint() -> None:
        try:
            async with tenant_session(
                str(org), str(user), actor_kind="human_api", actor_subject_id=str(token_id)
            ) as s:
                await s.execute(text("SELECT now()"))  # the mint's instant is fixed here
                mint_open.set()
                await change_open.wait()
                if not mint_first:
                    await first_done.wait()
                    await asyncio.sleep(jitter)
                res = await cap_svc.mint(
                    s,
                    org_id=org,
                    actor_id=user,
                    action=cap_svc.ACTION_ATTACHMENT_READ,
                    resource_kind=cap_svc.RESOURCE_NOTE,
                    resource_id=uuid.uuid4(),
                )
                if mint_first:
                    first_done.set()
                    await asyncio.sleep(jitter)
            out["minted"] = res.raw
        except Exception as exc:
            out["mint_error"] = exc
        finally:
            first_done.set()

    async def change() -> None:
        try:
            await mint_open.wait()
            async with tenant_session(str(org), str(owner)) as s:
                await s.execute(text("SELECT now()"))
                change_open.set()
                if mint_first:
                    await first_done.wait()
                    await asyncio.sleep(jitter / 2)
                await _set_source(s, source, not lapse, org=org, user=user, assistant=assistant)
                if not mint_first:
                    first_done.set()
                    await asyncio.sleep(jitter)
        except Exception as exc:
            out["change_error"] = exc
        finally:
            change_open.set()
            first_done.set()

    await asyncio.wait_for(asyncio.gather(mint(), change()), timeout=30)
    out.update(org=org, owner=owner, user=user, assistant=assistant)
    return out


async def test_a_a_mint_racing_a_lapse_never_leaves_a_live_grant() -> None:
    """Deactivation, demotion to guest, user lapse, each in flight while a
    mint runs, in both orders. A grant that got in must be dead once the
    lapse commits, and stay dead when the source comes back. No deadlock."""
    rng = random.Random(70138)  # noqa: S311 -- jitter, not a secret
    failures: list[str] = []
    for i in range(_ROUNDS):
        source = _SOURCES[i % 3]
        mint_first = rng.random() < 0.5
        r = await _round(source, lapse=True, mint_first=mint_first, jitter=rng.random() * 0.03)
        for key in ("mint_error", "change_error"):
            if r[key] is not None and _is_deadlock(r[key]):
                failures.append(f"round {i} {source}: deadlock in {key}: {r[key]!r}")
        if r["change_error"] is not None:
            failures.append(f"round {i} {source}: the lapse itself failed: {r['change_error']!r}")
            continue
        if r["minted"] is not None:
            if await _usable(r["minted"]):
                failures.append(f"round {i} {source} mint_first={mint_first}: live after lapse")
            async with tenant_session(str(r["org"]), str(r["owner"])) as s:
                await _set_source(
                    s, source, True, org=r["org"], user=r["user"], assistant=r["assistant"]
                )
            if await _usable(r["minted"]):
                failures.append(f"round {i} {source}: revived by the return")
    assert not failures, failures


async def test_a_a_mint_opened_while_off_is_refused_whatever_the_return_does() -> None:
    """The mint's transaction starts while the source is off; a return is in
    flight. Whatever the order, no grant may exist dated inside the lapse."""
    rng = random.Random(80237)  # noqa: S311 -- jitter, not a secret
    failures: list[str] = []
    for i in range(_ROUNDS):
        source = _SOURCES[i % 3]
        mint_first = rng.random() < 0.5
        r = await _round(source, lapse=False, mint_first=mint_first, jitter=rng.random() * 0.03)
        for key in ("mint_error", "change_error"):
            if r[key] is not None and _is_deadlock(r[key]):
                failures.append(f"round {i} {source}: deadlock in {key}: {r[key]!r}")
        if r["change_error"] is not None:
            failures.append(f"round {i} {source}: the return itself failed: {r['change_error']!r}")
        if r["minted"] is not None:
            failures.append(
                f"round {i} {source} mint_first={mint_first}: minted while off "
                f"(usable now: {await _usable(r['minted'])})"
            )
    assert not failures, failures


def _row_state(raw: str, assistant: uuid.UUID, token: uuid.UUID) -> Any:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.connect() as conn:
            return conn.execute(
                text(
                    "SELECT c.minted_by_agent, c.minted_by_agent_token_id, "
                    "(SELECT count(*) FROM ai_assistants WHERE id = :a) AS assistants, "
                    "(SELECT count(*) FROM agent_tokens WHERE id = :t) AS tokens "
                    "FROM capability_tokens c "
                    "WHERE c.token_hash = sha256(convert_to(:r, 'UTF8'))"
                ),
                {"r": raw, "a": assistant, "t": token},
            ).all()
    finally:
        engine.dispose()


async def _mint_racing(
    i: int,
    org: uuid.UUID,
    user: uuid.UUID,
    token: uuid.UUID,
    delay: float,
    minted: list[str],
    failures: list[str],
) -> None:
    await asyncio.sleep(delay)
    try:
        minted.append(await _grant(org, user, token))
    except Exception as exc:
        if _is_deadlock(exc):
            failures.append(f"round {i}: mint deadlock {exc!r}")


async def _delete_racing(
    i: int,
    org: uuid.UUID,
    user: uuid.UUID,
    assistant: uuid.UUID,
    delay: float,
    failures: list[str],
) -> None:
    await asyncio.sleep(delay)
    try:
        await _sql(org, user, "DELETE FROM ai_assistants WHERE id = :a", a=assistant)
    except Exception as exc:
        failures.append(f"round {i}: delete failed {exc!r}")


async def test_a_concurrent_mints_and_an_assistant_delete_leave_no_live_grant() -> None:
    """Four mints by one credential and the deletion of its assistant (which
    cascades to the token and SET NULLs the grants), twenty times: no
    deadlock, and no grant of the deleted assistant alive afterwards.

    Observed on 73d75f6b: no deadlock in 20 rounds; grants live, recorded
    with ``minted_by_agent`` false (a mint whose transaction ran after the
    delete resolved its subject to no token and wrote a person's grant)."""
    rng = random.Random(1)  # noqa: S311 -- interleaving jitter, not a secret
    failures: list[str] = []
    for i in range(20):
        org, user, _t = await _workspace()
        assistant, token_id, _b = await _assistant(org, user)
        minted: list[str] = []
        await asyncio.wait_for(
            asyncio.gather(
                *(
                    _mint_racing(i, org, user, token_id, rng.random() * 0.02, minted, failures)
                    for _ in range(4)
                ),
                _delete_racing(i, org, user, assistant, rng.random() * 0.02, failures),
            ),
            timeout=30,
        )
        for raw in minted:
            if await _usable(raw):
                state = await asyncio.to_thread(_row_state, raw, assistant, token_id)
                failures.append(f"round {i}: a grant of a deleted assistant is live: {state}")
    assert not failures, failures


async def test_a_an_account_wide_credential_minting_in_another_workspace_is_its_minter() -> None:
    """``capability_tokens._session_agent_token_id`` resolves the session's
    actor subject with a SELECT on ``agent_tokens``, which is under
    row-level security by workspace. An account-wide credential acting in a
    workspace other than the one it was minted in is invisible to that
    SELECT, so its grant is recorded as the person's: it outlives the
    assistant's deactivation, and no assistant scope confines its route.
    The session is opened as the REST door opens it for an agent bearer
    (``deps._tenant_scope``: org from X-Workspace-Id, subject the token)."""
    from tests_helpers import seed_ai_assistant_identity

    from mycelium_core.models.agent_token import WorkspaceBinding
    from mycelium_core.models.membership import Role
    from mycelium_core.services import agent_tokens as at_svc

    home, user, _t = await _workspace()
    other_org, _other_owner, _t2 = await _workspace()
    async with admin_session() as s:
        await s.execute(
            text("SELECT set_config('app.current_org', :o, true)"), {"o": str(other_org)}
        )
        await s.execute(
            text("INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"),
            {"o": str(other_org), "u": str(user)},
        )
    async with tenant_session(str(home), str(user)) as s:
        ident = await seed_ai_assistant_identity(
            s, org_id=home, user_id=user, label="claude", scope=["notes:read"]
        )
        assert ident.ai_assistant_id is not None
        minted = await at_svc.mint(
            s,
            org_id=home,
            actor_id=user,
            name="agent",
            assistant_id=ident.ai_assistant_id,
            workspace_binding=WorkspaceBinding.account,
            minimum_role=Role.member,
        )
    raw = await _grant(other_org, user, minted.token.id)
    princ = await cap_svc.authenticate(raw)
    assert princ is not None
    assert princ.minted_by_agent, "an agent's grant recorded as the person's"
    await _sql(
        home,
        user,
        "UPDATE ai_assistants SET is_active = false WHERE id = :a",
        a=ident.ai_assistant_id,
    )
    assert not await _usable(raw)


async def test_a_a_mint_whose_credential_was_deleted_in_flight_is_not_a_persons() -> None:
    """Deterministic form of the race the concurrency test above meets: the
    bearer authenticated, then its assistant (and by cascade the token) is
    deleted, then the mint's transaction runs. The subject resolves to no
    token, the grant is written as the person's, and it is live."""
    org, user, _t = await _workspace()
    assistant, token_id, bearer = await _assistant(org, user)
    from mycelium_core.services import agent_tokens as at_svc

    assert await at_svc.authenticate(bearer) is not None
    await _sql(org, user, "DELETE FROM ai_assistants WHERE id = :a", a=assistant)
    try:
        raw = await _grant(org, user, token_id)
    except Exception:  # a refusal is the secure outcome
        return
    assert not await _usable(raw)


# --- a. what the application role can write -----------------------------------


async def test_a_moving_created_at_forward_does_not_let_a_grant_outlive_a_lapse() -> None:
    """authority_since is protected from the application role; created_at,
    the other side of the same comparison, must be too."""
    org, user, _t = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    raw = await _grant(org, user, token_id)
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET created_at = now() + interval '50 minutes' "
        "WHERE minted_by_agent_token_id = :t",
        t=token_id,
    )
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = true WHERE id = :a", a=assistant)
    assert not await _usable(raw)


async def test_a_clearing_the_minter_flag_does_not_turn_an_agent_grant_into_a_persons() -> None:
    org, user, _t = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    raw = await _grant(org, user, token_id)
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET minted_by_agent = false, minted_by_agent_token_id = NULL "
        "WHERE minted_by_agent_token_id = :t",
        t=token_id,
    )
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    assert not await _usable(raw)


async def test_a_an_insert_dated_in_the_future_does_not_outlive_a_lapse() -> None:
    """Capability.sym, ``KSTEP_KEEPS`` (no grant is dated after the clock).
    Observed failing on 2026-12-21 with ``created_at`` left to the statement
    in ``capability_tokens_born_usable``."""
    org, user, _t = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    raw = f"{cap_svc.RAW_PREFIX}{uuid.uuid4().hex}"
    await _sql(
        org,
        user,
        "INSERT INTO capability_tokens (org_id, user_id, token_hash, prefix, action, "
        "resource_kind, resource_id, expires_at, minted_by_agent_token_id, minted_by_agent, "
        "created_at) VALUES (:o, :u, sha256(convert_to(:r, 'UTF8')), 'x', :act, :kind, :res, "
        "now() + interval '1 hour', :t, true, now() + interval '50 minutes')",
        o=org,
        u=user,
        r=raw,
        act=cap_svc.ACTION_ATTACHMENT_READ,
        kind=cap_svc.RESOURCE_NOTE,
        res=uuid.uuid4(),
        t=token_id,
    )
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = true WHERE id = :a", a=assistant)
    assert not await _usable(raw)


@pytest.mark.parametrize(
    "stmt",
    [
        "ALTER TABLE capability_tokens DISABLE TRIGGER trg_capability_tokens_born_usable",
        "ALTER TABLE capability_tokens DISABLE TRIGGER ALL",
        "DROP TRIGGER trg_capability_tokens_born_usable ON capability_tokens",
        "CREATE OR REPLACE FUNCTION public.capability_tokens_born_usable() RETURNS trigger "
        "LANGUAGE plpgsql AS 'BEGIN RETURN NEW; END'",
        "ALTER TABLE agent_tokens DISABLE TRIGGER trg_agent_tokens_authority_since",
    ],
)
async def test_a_the_app_role_cannot_switch_the_birth_check_off(stmt: str) -> None:
    org, user, _t = await _workspace()
    with pytest.raises((ProgrammingError, DBAPIError)):
        await _sql(org, user, stmt)


# --- b. agent_tokens.authority_since --------------------------------------------


async def _token_since(org: uuid.UUID, user: uuid.UUID, token: uuid.UUID) -> Any:
    return (
        await _sql(org, user, "SELECT authority_since FROM agent_tokens WHERE id = :t", t=token)
    )[0]


async def test_b_a_token_cannot_be_backdated_by_update() -> None:
    org, user, _t = await _workspace()
    _a, token, _b = await _assistant(org, user)
    before = await _token_since(org, user, token)
    await _sql(
        org, user, "UPDATE agent_tokens SET authority_since = '2000-01-01' WHERE id = :t", t=token
    )
    assert await _token_since(org, user, token) == before


async def test_b_extending_an_expiry_that_has_not_passed_keeps_the_grants() -> None:
    """The conservative direction must not over-kill: no lapse, no restart."""
    org, user, _t = await _workspace()
    _a, token, _b = await _assistant(org, user)
    raw = await _grant(org, user, token)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() + interval '1 day' WHERE id = :t",
        t=token,
    )
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() + interval '2 days' WHERE id = :t",
        t=token,
    )
    assert await _usable(raw)


@pytest.mark.parametrize("column", ["scope", "workspace_binding", "assistant_id", "user_id"])
async def test_b_a_token_given_another_authority_takes_down_its_grants(column: str) -> None:
    org, owner, _t = await _workspace()
    other = await _second_member(org)
    _a, token, _b = await _assistant(org, owner)
    raw = await _grant(org, owner, token)
    if column == "scope":
        stmt, params = "UPDATE agent_tokens SET scope = 'read' WHERE id = :t", {}
        cur = (await _sql(org, owner, "SELECT scope FROM agent_tokens WHERE id = :t", t=token))[0]
        if cur == "read":
            stmt = "UPDATE agent_tokens SET scope = 'write' WHERE id = :t"
    elif column == "workspace_binding":
        stmt = (
            "UPDATE agent_tokens SET workspace_binding = CASE workspace_binding "
            "WHEN 'workspace' THEN 'account'::text ELSE 'workspace'::text END"
            "::workspace_binding WHERE id = :t"
        )
        params = {}
    elif column == "assistant_id":
        a2, _t2, _b2 = await _assistant(org, owner)
        stmt, params = "UPDATE agent_tokens SET assistant_id = :x WHERE id = :t", {"x": a2}
    else:
        stmt, params = "UPDATE agent_tokens SET user_id = :x WHERE id = :t", {"x": other}
    await _sql(org, owner, stmt, t=token, **params)
    assert not await _usable(raw)


async def test_b_a_token_moved_to_another_workspace_takes_down_its_grants() -> None:
    org, user, _t = await _workspace()
    org2, _u2, _t2 = await _workspace()
    _a, token, _b = await _assistant(org, user)
    raw = await _grant(org, user, token)
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        with engine.begin() as conn:
            conn.execute(
                text("UPDATE agent_tokens SET org_id = :o, assistant_id = NULL WHERE id = :t"),
                {"o": org2, "t": token},
            )
            conn.execute(
                text("UPDATE agent_tokens SET org_id = :o WHERE id = :t"), {"o": org, "t": token}
            )
    finally:
        engine.dispose()
    assert not await _usable(raw)


async def test_b_an_expiry_that_passes_inside_the_extending_transaction_is_a_lapse() -> None:
    """The lapse test compares the old expiry with now(), the START of the
    extending transaction. A token that expires while that transaction is
    open was dead (its grants refused) and is then extended with its old
    instant kept: the grants minted before the lapse come back."""
    org, user, _t = await _workspace()
    _a, token, _b = await _assistant(org, user)
    raw = await _grant(org, user, token)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = clock_timestamp() + interval '1.5 seconds' "
        "WHERE id = :t",
        t=token,
    )
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SELECT now()"))
        await asyncio.sleep(2.0)
        dead_meanwhile = not await _usable(raw)
        await s.execute(
            text("UPDATE agent_tokens SET expires_at = now() + interval '1 day' WHERE id = :t"),
            {"t": token},
        )
    assert dead_meanwhile
    assert not await _usable(raw)


async def test_b_admin_session_reads_the_token_instant_unchanged_by_last_used() -> None:
    """The bearer's own authentication writes last_used_at at most once a
    minute; that write must keep the instant (else every grant would die a
    minute after its mint)."""
    org, user, _t = await _workspace()
    _a, token, _b = await _assistant(org, user)
    raw = await _grant(org, user, token)
    async with admin_session() as s:
        await s.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
        await s.execute(
            text("UPDATE agent_tokens SET last_used_at = now() WHERE id = :t"), {"t": token}
        )
    assert await _usable(raw)
