"""A capability is honoured only while the authority that minted it has
been live without a break since the mint (task 70138d5e, migration 0117).

Found by the independent verification of 2026-12-06 against 2.6.3: an
assistant deactivated, its own bearer refused with 401, and the
capabilities it had minted still opened what they named, because the
minter check in Python (``agent_tokens.minter_authority``) read the agent
token's revocation and expiry and nothing about the assistant behind it.
Deleting the assistant was worse: its tokens cascade away, the grant's
``minted_by_agent_token_id`` was emptied, and the grant then read as one a
person had made, so not even the route gate applied.

What is asserted here, each against the change that makes it true:

- a lapse takes down every grant made before it: the assistant
  deactivated, deleted or losing a scope key, the minting token revoked or
  expired, the person deactivated, removed from the workspace or made a
  guest;
- a lapse is not undone by its reversal: reactivation does not bring old
  grants back, a new grant works;
- every kind of capability follows the same rule, because the rule lives
  in the one function that authenticates them all;
- what does not narrow the authority (a label, a key added, a promotion)
  keeps the grants.

Observed against 8d8d3452 (2.6, before this change; the tests run on the
old services and schema): 23 of 24 failed. The deactivated assistant's
write and the narrowed assistant's write answered 200 and wrote, the
deactivated assistant's download answered 200, and ``authenticate``
returned a principal after every other lapse, revocation and expiry
included (those two the old route gate refused with 403, the rest nobody
refused). The deletion and the written-instant tests failed only on the
columns this change adds. The control on what does not narrow passed.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from tests_helpers import seed_ai_assistant_identity

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import AuthError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.membership import Role
from mycelium_core.services import agent_tokens as at_svc
from mycelium_core.services import capability_tokens as cap_svc
from mycelium_core.services.auth import signup

_SCOPE = [
    "notes:read",
    "notes:write",
    "tasks:read",
    "tasks:write",
    "attachments:read",
    "attachments:write",
]


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _owner(token: str, org: uuid.UUID) -> dict[str, str]:
    """A person's headers acting as the owner they are: an assistant is
    administered by its owner."""
    return {
        "Authorization": f"Bearer {token}",
        "X-Workspace-Id": str(org),
        "X-Workspace-Role": "owner",
    }


async def _workspace() -> tuple[uuid.UUID, uuid.UUID, str]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="CAPLIVE")
    assert r.token is not None
    return r.org_id, r.user_id, r.token


async def _assistant(
    org: uuid.UUID, user: uuid.UUID, scope: list[str] | None = None
) -> tuple[uuid.UUID, uuid.UUID, str]:
    """An assistant with ``scope`` and an agent token bound to it."""
    async with tenant_session(str(org), str(user)) as s:
        ident = await seed_ai_assistant_identity(
            s, org_id=org, user_id=user, label="claude", scope=scope or _SCOPE
        )
        assert ident.ai_assistant_id is not None
        minted = await at_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            name="agent",
            assistant_id=ident.ai_assistant_id,
            # Who may mint the credential is not what is tested here; a
            # member's agent is (the removal test).
            minimum_role=Role.member,
        )
    return ident.ai_assistant_id, minted.token.id, minted.raw


async def _grant(
    org: uuid.UUID,
    user: uuid.UUID,
    minter: uuid.UUID | None,
    *,
    action: str = cap_svc.ACTION_ATTACHMENT_READ,
    kind: str = cap_svc.RESOURCE_NOTE,
    resource: uuid.UUID | None = None,
) -> str:
    """Mint the way a request mints: an agent's publishes its token id as the
    actor subject, a person's publishes none."""
    async with tenant_session(
        str(org),
        str(user),
        actor_kind="human_api",
        actor_subject_id=str(minter) if minter is not None else None,
    ) as s:
        res = await cap_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            action=action,
            resource_kind=kind,
            resource_id=resource or uuid.uuid4(),
        )
    return res.raw


async def _usable(raw: str) -> bool:
    return await cap_svc.authenticate(raw) is not None


async def _sql(org: uuid.UUID, user: uuid.UUID, stmt: str, **params: Any) -> None:
    """A write as the application role, in the workspace: what any server
    path that changes these rows does, whichever service it goes through."""
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text(stmt), params)


async def _version(org: uuid.UUID, user: uuid.UUID, assistant: uuid.UUID) -> int:
    async with tenant_session(str(org), str(user)) as s:
        v = (
            await s.execute(
                text("SELECT version FROM ai_assistants WHERE id = :a"), {"a": assistant}
            )
        ).scalar_one()
    return int(v)


async def _patch_assistant(
    c: AsyncClient, h: dict[str, str], org: uuid.UUID, user: uuid.UUID, a: uuid.UUID, **body: Any
) -> None:
    r = await c.patch(
        f"/ai-assistants/{a}",
        headers=h,
        json={"expected_version": await _version(org, user, a), **body},
    )
    assert r.status_code == 200, r.text


async def _part(c: AsyncClient, h: dict[str, str]) -> tuple[str, str]:
    note = (await c.post("/notes", headers=h, json={"kind": "text", "text": "corpo"})).json()
    full = (await c.get(f"/notes/{note['id']}", headers=h)).json()
    return str(note["id"]), str(full["parts"][0]["id"])


# --- the assistant ------------------------------------------------------------


async def test_a_grant_minted_just_before_the_deactivation_is_refused_just_after() -> None:
    """The defect as measured: the deactivation is a person's PATCH through
    the API, the use the very next request, with a write capability.

    Capability.sym, ``ACCEPTED_MINTER_LIVE`` and
    ``OLD_CHECK_ADMITS_A_DEAD_MINTER``: observed failing on 2026-12-21 with
    the assistant taken out of ``agent_token_authority_since``."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        nid, pid = await _part(c, h)
        assistant, token_id, bearer = await _assistant(org, user)
        cap = await _grant(
            org,
            user,
            token_id,
            action=cap_svc.ACTION_NOTE_PART_BODY_WRITE,
            kind=cap_svc.RESOURCE_NOTE_PART,
            resource=uuid.UUID(pid),
        )

        await _patch_assistant(c, h, org, user, assistant, is_active=False)

        r = await c.put(
            f"/notes/{nid}/parts/{pid}/body/stream?expected_version=1",
            headers={"Authorization": f"Bearer {cap}", "Content-Type": "text/markdown"},
            content=b"scritto da un assistente disattivato",
        )
        assert r.status_code == 401, r.text
        assert r.json()["code"] == "capability_token.invalid", r.text
        # The bearer and its grant now agree.
        own = await c.get(
            "/notes", headers={"Authorization": f"Bearer {bearer}", "X-Workspace-Id": str(org)}
        )
        assert own.status_code == 401, own.text
        body = (await c.get(f"/notes/{nid}", headers=h)).json()["parts"][0]
        assert body["version"] == 1


async def test_reactivating_the_assistant_does_not_bring_its_old_grants_back() -> None:
    """Decided, not inherited: a grant lives at most an hour, and whoever
    reactivates an assistant cannot know which of its grants leaked while
    it was off. Minting a new one costs a tool call."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        assistant, token_id, bearer = await _assistant(org, user)
        old = await _grant(org, user, token_id)
        await _patch_assistant(c, h, org, user, assistant, is_active=False)
        await _patch_assistant(c, h, org, user, assistant, is_active=True)

        assert not await _usable(old)
        assert await _usable(await _grant(org, user, token_id))
        # The bearer itself is live again: only what it handed on stays gone.
        own = await c.get(
            "/notes", headers={"Authorization": f"Bearer {bearer}", "X-Workspace-Id": str(org)}
        )
        assert own.status_code == 200, own.text


async def test_a_written_instant_does_not_revive_an_old_grant() -> None:
    """``authority_since`` is derived by the trigger from the row, never
    taken from the statement: a session writing it back to an early instant
    leaves it where the reactivation put it."""
    org, user, _human = await _workspace()
    assistant, token_id, _bearer = await _assistant(org, user)
    old = await _grant(org, user, token_id)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = true WHERE id = :a", a=assistant)
    await _sql(
        org,
        user,
        "UPDATE ai_assistants SET authority_since = created_at WHERE id = :a",
        a=assistant,
    )
    assert not await _usable(old)


async def test_deleting_the_assistant_takes_down_what_it_minted() -> None:
    """The delete cascades to the agent token and empties the grant's
    reference to it. The grant still knows an agent minted it, so it is
    refused rather than read as a person's.

    Capability.sym, ``ACCEPTED_MINTER_LIVE`` and
    ``OLD_CHECK_ADMITS_A_DEAD_MINTER``: observed failing on 2026-12-21 with
    ``capability_usable`` asking for the id where it asks for the flag."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        assistant, token_id, _bearer = await _assistant(org, user)
        cap = await _grant(org, user, token_id)
        assert await _usable(cap)

        r = await c.delete(f"/ai-assistants/{assistant}", headers=h)
        assert r.status_code == 204, r.text

    async with tenant_session(str(org), str(user)) as s:
        row = (
            await s.execute(
                text(
                    "SELECT minted_by_agent_token_id, minted_by_agent FROM capability_tokens "
                    "WHERE minted_by_agent ORDER BY created_at DESC LIMIT 1"
                )
            )
        ).one()
    assert tuple(row) == (None, True)
    assert not await _usable(cap)


async def test_a_scope_key_taken_away_takes_down_the_grants_made_before() -> None:
    """Even a key the grant does not need: what was minted under the wider
    scope does not outlive the narrowing. The route gate alone would have
    let this one through, as notes:write is still granted."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        nid, pid = await _part(c, h)
        assistant, token_id, _bearer = await _assistant(org, user)
        cap = await _grant(
            org,
            user,
            token_id,
            action=cap_svc.ACTION_NOTE_PART_BODY_WRITE,
            kind=cap_svc.RESOURCE_NOTE_PART,
            resource=uuid.UUID(pid),
        )
        await _patch_assistant(c, h, org, user, assistant, scope=["notes:read", "notes:write"])

        r = await c.put(
            f"/notes/{nid}/parts/{pid}/body/stream?expected_version=1",
            headers={"Authorization": f"Bearer {cap}", "Content-Type": "text/markdown"},
            content=b"scritto con uno scope ristretto dopo il conio",
        )
        assert r.status_code == 401, r.text


async def test_what_does_not_narrow_the_authority_keeps_the_grants() -> None:
    """The control that keeps the rule from being an outage: a key added, a
    new label, a person promoted, a person's profile edited."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        assistant, token_id, _bearer = await _assistant(org, user, ["notes:read"])
        cap = await _grant(org, user, token_id)
        await _patch_assistant(c, h, org, user, assistant, scope=["notes:read", "notes:write"])
        await _patch_assistant(c, h, org, user, assistant, label="renamed")
    await _sql(org, user, "UPDATE users SET timezone = 'Europe/Rome' WHERE id = :u", u=user)
    await _sql(org, user, "UPDATE memberships SET role = 'admin' WHERE user_id = :u", u=user)
    assert await _usable(cap)


async def test_a_revoked_or_expired_minter_lends_nothing() -> None:
    org, user, _human = await _workspace()
    _a, revoked, _b = await _assistant(org, user)
    _a2, expired, _b2 = await _assistant(org, user)
    by_revoked = await _grant(org, user, revoked)
    by_expired = await _grant(org, user, expired)
    await _sql(org, user, "UPDATE agent_tokens SET revoked_at = now() WHERE id = :t", t=revoked)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() - interval '1 second' WHERE id = :t",
        t=expired,
    )
    assert not await _usable(by_revoked)
    assert not await _usable(by_expired)


# --- the person -----------------------------------------------------------------


async def _second_member(org: uuid.UUID) -> uuid.UUID:
    """Somebody else, a member of ``org``: the owner cannot be removed."""
    async with admin_session() as s:
        other = await signup(s, email=_email(), password="pw-strong-123", org_name="ALTRO")
    async with admin_session() as s:
        await s.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
        await s.execute(
            text("INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"),
            {"o": str(org), "u": str(other.user_id)},
        )
    return other.user_id


async def test_removing_the_person_from_the_workspace_takes_down_their_grants() -> None:
    """Both kinds: what they minted with their own bearer and what their
    agent minted. The redemption opened the workspace as a member without
    asking whether they still were one."""
    org, owner, _human = await _workspace()
    member = await _second_member(org)
    _a, token_id, _bearer = await _assistant(org, member)
    by_person = await _grant(org, member, None)
    by_agent = await _grant(org, member, token_id)
    assert await _usable(by_person) and await _usable(by_agent)

    await _sql(org, owner, "DELETE FROM memberships WHERE user_id = :u", u=member)

    assert not await _usable(by_person)
    assert not await _usable(by_agent)


async def test_a_member_made_guest_and_back_does_not_get_their_grants_back() -> None:
    """A guest may not mint; a grant made as a member does not survive the
    demotion, and the promotion that follows is a new start."""
    org, owner, _human = await _workspace()
    member = await _second_member(org)
    cap = await _grant(org, member, None)
    await _sql(org, owner, "UPDATE memberships SET role = 'guest' WHERE user_id = :u", u=member)
    assert not await _usable(cap)
    await _sql(org, owner, "UPDATE memberships SET role = 'member' WHERE user_id = :u", u=member)
    assert not await _usable(cap)
    assert await _usable(await _grant(org, member, None))


async def test_a_person_deactivated_and_reactivated_does_not_get_their_grants_back() -> None:
    org, user, _human = await _workspace()
    cap = await _grant(org, user, None)
    async with admin_session() as s:
        await s.execute(text("UPDATE users SET is_active = false WHERE id = :u"), {"u": user})
    assert not await _usable(cap)
    async with admin_session() as s:
        await s.execute(text("UPDATE users SET is_active = true WHERE id = :u"), {"u": user})
    assert not await _usable(cap)
    assert await _usable(await _grant(org, user, None))


# --- every kind -------------------------------------------------------------------

_KINDS: list[tuple[str, str]] = [
    (cap_svc.ACTION_ATTACHMENT_READ, cap_svc.RESOURCE_NOTE),
    (cap_svc.ACTION_ATTACHMENT_READ, cap_svc.RESOURCE_TASK),
    (cap_svc.ACTION_ATTACHMENT_WRITE, cap_svc.RESOURCE_NOTE),
    (cap_svc.ACTION_ATTACHMENT_WRITE, cap_svc.RESOURCE_TASK),
    *(
        (cap_svc.text_block_action(kind, verb), cap_svc.text_block_resource_kind(kind))
        for kind in cap_svc.TEXT_BLOCK_KINDS
        for verb in cap_svc.TEXT_BLOCK_VERBS
    ),
]


@pytest.mark.parametrize(("action", "kind"), _KINDS)
async def test_every_kind_of_capability_follows_its_minter(action: str, kind: str) -> None:
    """One rule for every kind, because it lives in the one function every
    redemption authenticates through. A kind added later with its own
    authenticator would fail here only if it is listed; the list is built
    from the service's constants so a new text block is."""
    org, user, _human = await _workspace()
    assistant, token_id, _bearer = await _assistant(org, user)
    cap = await _grant(org, user, token_id, action=action, kind=kind)
    assert await _usable(cap)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    assert not await _usable(cap)


async def test_an_attachment_capability_of_a_deactivated_assistant_opens_nothing() -> None:
    """The two attachment routes over HTTP: the multi-use download, which is
    never spent and so lived for its whole TTL, and the buffered upload."""
    org, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h = _owner(human, org)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        att = (
            await c.post(
                f"/tasks/{tid}/attachments",
                headers=h,
                files={"file": ("a.txt", b"ciao", "text/plain")},
            )
        ).json()
        assistant, token_id, _bearer = await _assistant(org, user)
        read = await _grant(
            org, user, token_id, kind=cap_svc.RESOURCE_TASK, resource=uuid.UUID(tid)
        )
        write = await _grant(
            org,
            user,
            token_id,
            action=cap_svc.ACTION_ATTACHMENT_WRITE,
            kind=cap_svc.RESOURCE_TASK,
            resource=uuid.UUID(tid),
        )
        got = await c.get(
            f"/attachments/{att['id']}/download", headers={"Authorization": f"Bearer {read}"}
        )
        assert got.status_code == 200, got.text

        await _patch_assistant(c, h, org, user, assistant, is_active=False)

        got = await c.get(
            f"/attachments/{att['id']}/download", headers={"Authorization": f"Bearer {read}"}
        )
        assert got.status_code == 401, got.text
        up = await c.post(
            f"/tasks/{tid}/attachments",
            headers={"Authorization": f"Bearer {write}"},
            files={"file": ("b.txt", b"ciao", "text/plain")},
        )
        assert up.status_code == 401, up.text
        assert len((await c.get(f"/tasks/{tid}/attachments", headers=h)).json()) == 1


# --- the agent token's own instant ------------------------------------------------
#
# Found by the verification of 2026-12-08: the token had no instant of its
# own and was dated by its ``created_at``, so a revocation cleared or an
# expiry pushed out by a write revived every grant minted before it
# (test_verify_capabilities_attacks.test_b_an_unrevoked_minter_does_not_
# bring_back_its_grants: red on b5f1a42b, green with this change).


async def test_a_written_instant_does_not_date_an_agent_token() -> None:
    org, user, _human = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    read = "SELECT authority_since FROM agent_tokens WHERE id = :t"
    async with tenant_session(str(org), str(user)) as s:
        before = (await s.execute(text(read), {"t": token_id})).scalar_one()
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET authority_since = '2000-01-01' WHERE id = :t",
        t=token_id,
    )
    async with tenant_session(str(org), str(user)) as s:
        after = (await s.execute(text(read), {"t": token_id})).scalar_one()
    assert before is not None
    assert after == before


async def test_pushing_out_an_expiry_that_has_not_passed_keeps_the_grants() -> None:
    """No lapse, no restart: the control on the expiry clause."""
    org, user, _human = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() + interval '1 hour' WHERE id = :t",
        t=token_id,
    )
    cap = await _grant(org, user, token_id)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() + interval '1 day' WHERE id = :t",
        t=token_id,
    )
    assert await _usable(cap)


# --- the mint ---------------------------------------------------------------------
#
# Found by the verification of 2026-12-08: the mint's own transaction did
# not ask whether its minter was live, only the bearer's authentication did,
# earlier. A grant could be written while its assistant was off, and one
# written while a reactivation was open outlived it, the reactivation being
# dated by the start of its transaction
# (test_verify_capabilities_attacks.test_c_a_mint_requires_its_minter_live_
# in_its_own_transaction: red on b5f1a42b, green with this change).
#
# Each test below observed failing on 2026-12-08 with one piece taken out:
# the check (the verifier's test), the SQLSTATE mapping (the refusal was a
# raw database error), and each of the four FOR SHARE locks (the mint did
# not wait, and its parametrised case failed; without the assistant's, the
# reactivation case failed too, the mint refused instead of waiting). The
# same for the token's instant above: the unrevoke clause, the expiry
# clause, dating by created_at (the verifier's test), a written instant
# honoured, and a restart on any expiry change (the control).


async def test_a_mint_by_a_minter_that_is_off_is_the_credentials_refusal() -> None:
    """Capability.sym, ``MINT_NEEDS_LIVE``. Observed failing on 2026-12-21
    with the check taken out of ``capability_tokens_born_usable``."""
    org, user, _human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    with pytest.raises(AuthError) as refused:
        await _grant(org, user, token_id)
    assert refused.value.code == MessageCode.AUTH_TOKEN_INVALID


_IN_FLIGHT = {
    "assistant": "UPDATE ai_assistants SET is_active = false WHERE id = :assistant",
    "token": "UPDATE agent_tokens SET revoked_at = now() WHERE id = :token",
    "person": "UPDATE users SET is_active = false WHERE id = :user",
    "membership": "UPDATE memberships SET role = 'guest' WHERE user_id = :user",
}


async def _comes_to_wait(mint: asyncio.Task[str], blocker: AsyncSession) -> bool:
    """Whether the mint waits on a lock the transaction of ``blocker`` holds, as
    PostgreSQL tells it. False when it ended without. Half a second was given to
    it instead, until the suite of 2026-12-25 ran at a load of 120 on 8 cores:
    the lapse was committed before the mint had reached the row, and the test
    judged a mint that had met no lapse in flight."""
    pid = await blocker.scalar(text("SELECT pg_backend_pid()"))
    blocked = text(
        "SELECT count(*) FROM pg_stat_activity "
        "WHERE wait_event_type = 'Lock' AND :pid = ANY(pg_blocking_pids(pid))"
    )
    # Not how long a mint may take: what ends the test if it hangs elsewhere.
    async with asyncio.timeout(120):
        while not mint.done():
            async with admin_session() as s:
                if await s.scalar(blocked, {"pid": pid}):
                    return True
            await asyncio.sleep(0.02)
    return False


@pytest.mark.parametrize("source", sorted(_IN_FLIGHT))
async def test_a_mint_waits_for_a_lapse_in_flight_and_is_refused_by_it(source: str) -> None:
    """The lapse is written and not committed when the mint starts: the mint
    waits for it on the row it locks, then judges the committed lapse.
    Without the lock it judged the version about to be replaced, and handed
    out a grant dead on arrival."""
    org, owner, _human = await _workspace()
    member = await _second_member(org)
    assistant, token_id, _b = await _assistant(org, member)
    async with tenant_session(str(org), str(owner)) as lapse:
        await lapse.execute(
            text(_IN_FLIGHT[source]),
            {"assistant": assistant, "token": token_id, "user": member},
        )
        mint = asyncio.create_task(_grant(org, member, token_id))
        waited = await _comes_to_wait(mint, lapse)
    [outcome] = await asyncio.gather(mint, return_exceptions=True)
    assert waited, f"the mint did not wait for the lapse in flight: {outcome!r}"
    assert isinstance(outcome, AuthError), outcome


async def test_a_mint_waits_for_a_reactivation_in_flight_and_lives_after_it() -> None:
    """The other direction of the same lock: the reactivation is written and
    not committed when the mint starts. The mint waits, sees the assistant
    live since an instant before its own, and its grant works."""
    org, user, _human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    async with tenant_session(str(org), str(user)) as reactivation:
        await reactivation.execute(
            text("UPDATE ai_assistants SET is_active = true WHERE id = :a"), {"a": assistant}
        )
        mint = asyncio.create_task(_grant(org, user, token_id))
        waited = await _comes_to_wait(mint, reactivation)
    [outcome] = await asyncio.gather(mint, return_exceptions=True)
    assert waited, f"the mint did not wait for the reactivation in flight: {outcome!r}"
    assert isinstance(outcome, str), outcome
    assert await _usable(outcome)


# --- What a grant is does not change after the mint ---------------------------
#
# The verification of 2026-12-08 dated a grant in the future, cleared the flag
# that says an agent minted it, and moved ``created_at`` forward, each by SQL
# as the application role, and each grant outlived its assistant: the column
# on the other side of the comparison ``authority_since`` is protected for was
# not. Those three are its tests (``test_verify_capabilities_r2_attacks.py``);
# these are the rest of what the update trigger keeps, and the session the
# insert trigger reads its minter from.


async def _authenticated(raw: str) -> cap_svc.AuthenticatedCapability:
    princ = await cap_svc.authenticate(raw)
    assert princ is not None
    return princ


async def test_a_spend_or_a_revocation_is_not_undone_by_a_write() -> None:
    """Capability.sym, ``KSTEP_KEEPS``: no step takes a spend back, a
    revocation included. Observed failing on 2026-12-21 with ``consumed_at``
    taken out of ``capability_tokens_keep_identity``."""
    org, user, _human = await _workspace()
    # The column names are two literals of this test, never input.
    for column in ("consumed_at", "revoked_at"):
        raw = await _grant(org, user, None)
        princ = await _authenticated(raw)
        await _sql(
            org,
            user,
            f"UPDATE capability_tokens SET {column} = now() WHERE id = :i",  # noqa: S608
            i=princ.token_id,
        )
        assert not await _usable(raw)
        await _sql(
            org,
            user,
            f"UPDATE capability_tokens SET {column} = NULL WHERE id = :i",  # noqa: S608
            i=princ.token_id,
        )
        assert not await _usable(raw), f"clearing {column} brought the grant back"


async def test_an_expiry_can_be_brought_forward_and_never_pushed_out() -> None:
    org, user, _human = await _workspace()
    raw = await _grant(org, user, None)
    princ = await _authenticated(raw)
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET expires_at = now() + interval '30 days' WHERE id = :i",
        i=princ.token_id,
    )
    async with tenant_session(str(org), str(user)) as s:
        left = (
            await s.execute(
                text("SELECT expires_at - now() FROM capability_tokens WHERE id = :i"),
                {"i": princ.token_id},
            )
        ).scalar_one()
    assert left.total_seconds() <= cap_svc.MAX_TTL_SECONDS
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET expires_at = now() - interval '1 minute' WHERE id = :i",
        i=princ.token_id,
    )
    assert not await _usable(raw)


async def test_what_a_grant_names_does_not_change_after_the_mint() -> None:
    org, user, _human = await _workspace()
    resource = uuid.uuid4()
    raw = await _grant(org, user, None, resource=resource)
    princ = await _authenticated(raw)
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET resource_id = :r, action = :a WHERE id = :i",
        r=uuid.uuid4(),
        a=cap_svc.ACTION_NOTE_PART_BODY_WRITE,
        i=princ.token_id,
    )
    after = await _authenticated(raw)
    assert (after.resource_id, after.action) == (resource, cap_svc.ACTION_ATTACHMENT_READ)


async def test_the_worker_a_grant_writes_as_does_not_change_after_the_mint() -> None:
    """A redemption writes as the worker on the row, so a row that could be
    given another worker would sign work with a session that did not do it.
    Observed failing with the line that keeps ``worker_id`` taken out of
    ``capability_tokens_keep_identity``."""
    org, user, _ = await _workspace()
    raw = await _grant(org, user, None)
    before = await _authenticated(raw)
    await _sql(
        org,
        user,
        "UPDATE capability_tokens SET worker_id = :w WHERE id = :i",
        w=uuid.uuid4(),
        i=before.token_id,
    )
    async with tenant_session(str(org), str(user)) as s:
        stored = (
            await s.execute(
                text("SELECT worker_id FROM capability_tokens WHERE id = :i"),
                {"i": before.token_id},
            )
        ).scalar_one()
    assert stored is None


async def test_a_capability_being_redeemed_cannot_mint() -> None:
    """The redemption publishes the capability's id as the actor subject. It
    is no agent token, and it is not a person either: a capability delegates
    one action, never the power to delegate."""
    org, user, _human = await _workspace()
    princ = await _authenticated(await _grant(org, user, None))
    with pytest.raises(AuthError) as refused:
        async with tenant_session(
            str(org), str(user), actor_kind="mcp_token", actor_subject_id=str(princ.token_id)
        ) as s:
            await cap_svc.mint(
                s,
                org_id=org,
                actor_id=user,
                action=cap_svc.ACTION_ATTACHMENT_READ,
                resource_kind=cap_svc.RESOURCE_NOTE,
                resource_id=uuid.uuid4(),
            )
    assert refused.value.code == MessageCode.AUTH_TOKEN_INVALID


async def test_a_persons_own_session_mints_a_persons_grant() -> None:
    """The control: no agent credential in the session, none on the grant,
    and the grant does not depend on any assistant."""
    org, user, _human = await _workspace()
    raw = await _grant(org, user, None)
    princ = await _authenticated(raw)
    assert not princ.minted_by_agent
    assert princ.minter_scope is None
