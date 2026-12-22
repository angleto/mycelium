"""Attacks of the non-author check of task fe7a2393, round 1 (theory slice
for capabilities), on 1306f069.

Capability.sym reads every expiry at the instant of the step: a source is
``LIVE n`` only while ``n < XAT``, and ``USABLE`` asks ``NOW < CEXP``. The
code compares both expiries with ``now()``, the start of the reading
transaction (``capability_usable``: ``c.expires_at <= now()``;
``agent_token_authority_since``: ``v_expires <= now()``), and theory/README.md
records the difference under what the model leaves out. It is the mirror of
the restart dated with ``now()`` that 1306f069 corrected: a transaction that
began before an expiry and reads after it sees a minter, or a grant, that is
no longer live as live.

Each test opens the reading transaction, lets the expiry pass on the wall
clock, and then spends or mints. On 1306f069 all three fail (the spend and
the mint are accepted); with both comparisons made against
``clock_timestamp()`` on the same database they pass.
"""

from __future__ import annotations

import asyncio

import pytest
from sqlalchemy import text
from test_capability_lives_on_minters_authority import (  # type: ignore[import-not-found]  # a sibling test module: pytest puts it on the path, mypy does not
    _assistant,
    _grant,
    _sql,
    _workspace,
)

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import AuthError
from mycelium_core.services import capability_tokens as cap_svc

_LAPSE_SECONDS = 2


async def _expire_token_soon(org: object, user: object, token_id: object) -> None:
    # An expiry brought in that has not passed is no restart: the trigger
    # keeps authority_since, so the grants stay usable until it passes.
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = clock_timestamp() + make_interval(secs => :s) "
        "WHERE id = :t",
        s=_LAPSE_SECONDS,
        t=token_id,
    )


async def test_a_spend_opened_before_the_minters_expiry_is_refused_after_it() -> None:
    """ACCEPTED_MINTER_LIVE at the spend: the credential that minted the
    grant has expired on the wall clock when the spend runs."""
    org, user, _human = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    cap = await _grant(org, user, token_id, action=cap_svc.ACTION_ATTACHMENT_WRITE)
    princ = await cap_svc.authenticate(cap)
    assert princ is not None
    await _expire_token_soon(org, user, token_id)
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SELECT now()"))
        await asyncio.sleep(_LAPSE_SECONDS + 1)
        expired = (
            await s.execute(
                text("SELECT expires_at <= clock_timestamp() FROM agent_tokens WHERE id = :t"),
                {"t": token_id},
            )
        ).scalar_one()
        assert expired, "the minter's credential did not expire"
        with pytest.raises(AuthError):
            await cap_svc.spend(s, token_id=princ.token_id)


async def test_a_mint_opened_before_the_minters_expiry_is_refused_after_it() -> None:
    """MINT_NEEDS_LIVE: the mint's trigger reads the credential as live
    because its transaction began before the expiry."""
    org, user, _human = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    await _expire_token_soon(org, user, token_id)
    async with tenant_session(
        str(org), str(user), actor_kind="human_api", actor_subject_id=str(token_id)
    ) as s:
        await s.execute(text("SELECT now()"))
        await asyncio.sleep(_LAPSE_SECONDS + 1)
        with pytest.raises(AuthError):
            await cap_svc.mint(
                s,
                org_id=org,
                actor_id=user,
                action=cap_svc.ACTION_ATTACHMENT_READ,
                resource_kind=cap_svc.RESOURCE_NOTE,
                resource_id=user,
            )


async def test_a_spend_opened_before_the_grants_expiry_is_refused_after_it() -> None:
    """USABLE at the spend asks NOW < CEXP: the grant itself has expired on
    the wall clock when the spend runs."""
    org, user, _human = await _workspace()
    cap = await _grant(org, user, None, action=cap_svc.ACTION_ATTACHMENT_WRITE)
    princ = await cap_svc.authenticate(cap)
    assert princ is not None
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET expires_at = clock_timestamp() + make_interval(secs => :s) "
        "WHERE id = :c",
        s=_LAPSE_SECONDS,
        c=princ.token_id,
    )
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SELECT now()"))
        await asyncio.sleep(_LAPSE_SECONDS + 1)
        with pytest.raises(AuthError):
            await cap_svc.spend(s, token_id=princ.token_id)


# UNBROKEN_SINCE_MINT is quantified over every source a grant rests on, and
# 1306f069 changed four triggers; test_capability_theory.py drives only the
# assistant's. With the users, memberships and agent_tokens triggers put back
# to now() on this database, every capability test still passed (103 passed,
# measured 2026-12-22). These three fail under exactly that reversion.
_RESTARTS = {
    "person": (
        "UPDATE users SET is_active = false WHERE id = :user",
        "UPDATE users SET is_active = true WHERE id = :user",
    ),
    "membership": (
        "UPDATE memberships SET role = 'guest' WHERE user_id = :user",
        "UPDATE memberships SET role = 'owner' WHERE user_id = :user",
    ),
    "token": (
        "UPDATE agent_tokens SET revoked_at = clock_timestamp() WHERE id = :token",
        "UPDATE agent_tokens SET revoked_at = NULL WHERE id = :token",
    ),
}


@pytest.mark.parametrize("source", sorted(_RESTARTS))
async def test_a_source_back_by_a_transaction_older_than_the_mint_does_not_revive_it(
    source: str,
) -> None:
    org, user, _human = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    off, on = _RESTARTS[source]
    params = {"user": user, "token": token_id}

    async def _write(stmt: str) -> None:
        async with admin_session() as w:
            await w.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
            await w.execute(text(stmt), params)

    async with admin_session() as reviving:
        await reviving.execute(
            text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)}
        )
        await reviving.execute(text("SELECT now()"))
        cap = await _grant(org, user, token_id)
        await _write(off)
        assert await cap_svc.authenticate(cap) is None, "the lapse did not take the grant down"
        await reviving.execute(text(on), params)
    assert await cap_svc.authenticate(cap) is None
