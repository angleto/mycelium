"""What theory/Capability.sym says of a capability and no other test holds
the code to (task fe7a2393).

Two of the three failed on 5d3e4e0e, on 2026-12-21: ``authority_since`` was
dated with ``now()``, the start of the transaction that restarts a source, so
a transaction that began before a mint and wrote after it dated the restart
before the grant, and the grant outlived it, which ADR-0108 says cannot
happen. The four triggers now date a restart with ``clock_timestamp()``.
"""

from __future__ import annotations

import pytest
from sqlalchemy import text
from test_capability_lives_on_minters_authority import (  # type: ignore[import-not-found]  # a sibling test module: pytest puts it on the path, mypy does not
    _assistant,
    _grant,
    _sql,
    _usable,
    _workspace,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import AuthError
from mycelium_core.services import capability_tokens as cap_svc

_OFF = "UPDATE ai_assistants SET is_active = false WHERE id = :a"
_ON = "UPDATE ai_assistants SET is_active = true WHERE id = :a"
_NARROW = "UPDATE ai_assistants SET scope = CAST('[\"notes:read\"]' AS jsonb) WHERE id = :a"


async def test_a_spend_reads_the_minter_again_after_the_bearer_was_accepted() -> None:
    """Capability.sym, ``EFFECT_PASSED_LIVE``: every effect went through a
    spend at which the minter was live, so a minter that lapses between the
    reading of the bearer and the spend stops the effect. Observed failing
    on 2026-12-21 with the spend's update conditioned on the grant's own
    columns instead of ``capability_usable``."""
    org, user, _human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    cap = await _grant(org, user, token_id, action=cap_svc.ACTION_ATTACHMENT_WRITE)
    princ = await cap_svc.authenticate(cap)
    assert princ is not None
    await _sql(org, user, _OFF, a=assistant)
    async with tenant_session(str(org), str(user)) as s:
        with pytest.raises(AuthError):
            await cap_svc.spend(s, token_id=princ.token_id)


async def test_a_reactivation_opened_before_the_mint_does_not_bring_the_grant_back() -> None:
    """Capability.sym, ``UNBROKEN_SINCE_MINT``, on the order of steps of
    ``START_STAMP_REVIVES``: the reactivation's transaction begins, the
    assistant mints, is deactivated, and the reactivation writes."""
    org, user, _human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    async with tenant_session(str(org), str(user)) as reactivation:
        await reactivation.execute(text("SELECT now()"))
        cap = await _grant(org, user, token_id)
        await _sql(org, user, _OFF, a=assistant)
        if await _usable(cap):
            pytest.fail("the deactivation did not take the grant down")
        await reactivation.execute(text(_ON), {"a": assistant})
    assert not await _usable(cap)


async def test_a_narrowing_opened_before_the_mint_takes_the_grant_down() -> None:
    """Capability.sym, ``RESTART_ENDS_GRANTS``, on the order of steps of
    ``START_STAMP_OUTLIVES_NARROWING``: the transaction that takes scope keys
    away begins, the assistant mints under the wider scope, and the
    narrowing writes."""
    org, user, _human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    async with tenant_session(str(org), str(user)) as narrowing:
        await narrowing.execute(text("SELECT now()"))
        cap = await _grant(org, user, token_id)
        if not await _usable(cap):
            pytest.fail("the grant was not usable before the narrowing")
        await narrowing.execute(text(_NARROW), {"a": assistant})
    assert not await _usable(cap)
