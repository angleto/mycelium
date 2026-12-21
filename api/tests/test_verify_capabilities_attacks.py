"""Adversarial verification of tasks 70138d5e and e80237da (branch
capabilities-2.6, 292b75ff and b5f1a42b), written by a verifier who did not
author the change.

Each test states the property it attacks. Every one asserts the SECURE
behaviour, so a red test here is a defect or a declared limit observed; the
verification report says which is which.
"""

from __future__ import annotations

import asyncio
import uuid
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError, ProgrammingError
from test_capability_spent_once import _setup as _spent_once_setup  # type: ignore[import-not-found]
from tests_helpers import seed_ai_assistant_identity

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.errors import AuthError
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
_BURST = 8


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


async def _workspace() -> tuple[uuid.UUID, uuid.UUID, str]:
    async with admin_session() as s:
        r = await signup(s, email=_email(), password="pw-strong-123", org_name="VERIFY")
    assert r.token is not None
    return r.org_id, r.user_id, r.token


def _owner(token: str, org: uuid.UUID) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {token}",
        "X-Workspace-Id": str(org),
        "X-Workspace-Role": "owner",
    }


def _cap(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


async def _assistant(org: uuid.UUID, user: uuid.UUID) -> tuple[uuid.UUID, uuid.UUID, str]:
    async with tenant_session(str(org), str(user)) as s:
        ident = await seed_ai_assistant_identity(
            s, org_id=org, user_id=user, label="claude", scope=_SCOPE
        )
        assert ident.ai_assistant_id is not None
        minted = await at_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            name="agent",
            assistant_id=ident.ai_assistant_id,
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


async def _sql(org: uuid.UUID, user: uuid.UUID, stmt: str, **params: Any) -> Any:
    async with tenant_session(str(org), str(user)) as s:
        res = await s.execute(text(stmt), params)
        return res.first() if res.returns_rows else None


async def _second_member(org: uuid.UUID) -> uuid.UUID:
    async with admin_session() as s:
        other = await signup(s, email=_email(), password="pw-strong-123", org_name="ALTRO")
    async with admin_session() as s:
        await s.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
        await s.execute(
            text("INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"),
            {"o": str(org), "u": str(other.user_id)},
        )
    return other.user_id


# --- c. the authority_since trigger -------------------------------------------


async def test_c_an_insert_cannot_backdate_authority_since() -> None:
    """A membership inserted with an early instant gets the transaction's."""
    org, _owner_id, _t = await _workspace()
    async with admin_session() as s:
        other = await signup(s, email=_email(), password="pw-strong-123", org_name="X")
    async with admin_session() as s:
        await s.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
        row = (
            await s.execute(
                text(
                    "INSERT INTO memberships (org_id, user_id, role, authority_since) "
                    "VALUES (:o, :u, 'member', '2000-01-01') "
                    "RETURNING authority_since > now() - interval '1 minute'"
                ),
                {"o": str(org), "u": str(other.user_id)},
            )
        ).scalar_one()
    assert row is True


async def test_c_a_direct_update_cannot_backdate_a_user() -> None:
    org, user, _t = await _workspace()
    before = (await _sql(org, user, "SELECT authority_since FROM users WHERE id = :u", u=user))[0]
    await _sql(org, user, "UPDATE users SET authority_since = '2000-01-01' WHERE id = :u", u=user)
    after = (await _sql(org, user, "SELECT authority_since FROM users WHERE id = :u", u=user))[0]
    assert after == before


@pytest.mark.parametrize(
    "stmt",
    [
        "ALTER TABLE ai_assistants DISABLE TRIGGER trg_ai_assistants_authority_since",
        "ALTER TABLE memberships DISABLE TRIGGER USER",
        "SET LOCAL session_replication_role = replica",
        "DROP TRIGGER trg_users_authority_since ON users",
        "CREATE OR REPLACE FUNCTION public.capability_usable(c public.capability_tokens) "
        "RETURNS boolean LANGUAGE sql AS 'SELECT true'",
    ],
)
async def test_c_the_app_role_cannot_switch_the_rule_off(stmt: str) -> None:
    org, user, _t = await _workspace()
    with pytest.raises((ProgrammingError, DBAPIError)):
        await _sql(org, user, stmt)


async def _refused_or_written(mint: Any) -> str | None:
    """The property the two tests below protect: no grant minted while its
    authority is off is ever usable. Since 73d75f6b the database refuses such
    a mint (``capability_tokens_born_usable``, MW003, AuthError), the stronger
    outcome; a grant that got in anyway must be unusable. Round 1 asserted the
    second reading only, because on b5f1a42b the mint itself succeeded.
    Returns the raw grant if one was written, None if the mint was refused."""
    try:
        return await mint()  # type: ignore[no-any-return]
    except AuthError:
        return None


async def test_c_a_mint_at_the_instant_of_the_deactivation_is_refused() -> None:
    """Same transaction, same now(): deactivated then minted. The minter's
    instant is NULL, so no tie can let it through."""
    org, user, _t = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)

    async def mint() -> str:
        async with tenant_session(
            str(org), str(user), actor_kind="human_api", actor_subject_id=str(token_id)
        ) as s:
            await s.execute(
                text("UPDATE ai_assistants SET is_active = false WHERE id = :a"), {"a": assistant}
            )
            res = await cap_svc.mint(
                s,
                org_id=org,
                actor_id=user,
                action=cap_svc.ACTION_ATTACHMENT_READ,
                resource_kind=cap_svc.RESOURCE_NOTE,
                resource_id=uuid.uuid4(),
            )
        return res.raw

    raw = await _refused_or_written(mint)
    if raw is not None:
        assert not await _usable(raw)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = true WHERE id = :a", a=assistant)
    if raw is not None:
        assert not await _usable(raw)


async def test_c_a_grant_minted_while_a_reactivation_is_in_flight_does_not_survive_it() -> None:
    """The instant is the reactivating transaction's START (now()). A mint
    whose bearer authenticated before the deactivation and whose INSERT lands
    after the reactivation began but before it committed was made while the
    assistant was off: it is refused, or dead once the reactivation commits."""
    org, user, _t = await _workspace()
    assistant, token_id, bearer = await _assistant(org, user)
    # The request's bearer authenticates while the assistant is live.
    assert await at_svc.authenticate(bearer) is not None
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    async with tenant_session(str(org), str(user)) as reactivation:
        await reactivation.execute(text("SELECT now()"))  # the transaction has started
        await asyncio.sleep(0.05)
        # The mint lands now: the assistant is inactive in every committed view.
        cap = await _refused_or_written(lambda: _grant(org, user, token_id))
        if cap is not None:
            assert not await _usable(cap)
        await reactivation.execute(
            text("UPDATE ai_assistants SET is_active = true WHERE id = :a"), {"a": assistant}
        )
    if cap is not None:
        assert not await _usable(cap)


async def test_c_a_mint_requires_its_minter_live_in_its_own_transaction() -> None:
    """ADR-0108, Limits, rests on "the mint itself needs the authority live".
    The mint's own transaction does not ask: only the bearer's authentication,
    in another transaction before it, does."""
    org, user, _t = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    await _sql(org, user, "UPDATE ai_assistants SET is_active = false WHERE id = :a", a=assistant)
    with pytest.raises(Exception):  # noqa: B017 -- any refusal; a minted token is the failure
        await _grant(org, user, token_id)


# --- b. lapse conditions the delivery did not test ----------------------------


async def test_b_membership_removed_and_given_back_does_not_revive_grants() -> None:
    org, owner, _t = await _workspace()
    member = await _second_member(org)
    _a, token_id, _b = await _assistant(org, member)
    by_person = await _grant(org, member, None)
    by_agent = await _grant(org, member, token_id)
    await _sql(org, owner, "DELETE FROM memberships WHERE user_id = :u", u=member)
    async with admin_session() as s:
        await s.execute(text("SELECT set_config('app.current_org', :o, true)"), {"o": str(org)})
        await s.execute(
            text("INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"),
            {"o": str(org), "u": str(member)},
        )
    assert not await _usable(by_person)
    assert not await _usable(by_agent)


async def test_b_rotating_the_assistant_secret_takes_down_the_old_tokens_grants() -> None:
    org, user, human = await _workspace()
    assistant, token_id, _b = await _assistant(org, user)
    cap = await _grant(org, user, token_id)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(f"/ai-assistants/{assistant}/rotate", headers=_owner(human, org))
        assert r.status_code == 200, r.text
    assert not await _usable(cap)


async def test_b_deleting_the_agent_token_row_takes_down_its_grants() -> None:
    org, user, _t = await _workspace()
    _a, token_id, _b = await _assistant(org, user)
    cap = await _grant(org, user, token_id)
    await _sql(org, user, "DELETE FROM agent_tokens WHERE id = :t", t=token_id)
    assert not await _usable(cap)


async def test_b_an_assistant_handed_to_another_person_takes_down_its_grants() -> None:
    org, user, _t = await _workspace()
    other = await _second_member(org)
    assistant, token_id, _b = await _assistant(org, user)
    cap = await _grant(org, user, token_id)
    await _sql(
        org, user, "UPDATE ai_assistants SET user_id = :o WHERE id = :a", o=other, a=assistant
    )
    assert not await _usable(cap)


async def test_b_an_unrevoked_minter_does_not_bring_back_its_grants() -> None:
    """The person and the assistant restart their instant when they come
    back; the agent token has no instant of its own, so a revocation or an
    expiry undone by a write revives every grant minted before it."""
    org, user, _t = await _workspace()
    _a, revoked, _b = await _assistant(org, user)
    _a2, expired, _b2 = await _assistant(org, user)
    by_revoked = await _grant(org, user, revoked)
    by_expired = await _grant(org, user, expired)
    await _sql(org, user, "UPDATE agent_tokens SET revoked_at = now() WHERE id = :t", t=revoked)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() - interval '1s' WHERE id = :t",
        t=expired,
    )
    assert not await _usable(by_revoked) and not await _usable(by_expired)
    await _sql(org, user, "UPDATE agent_tokens SET revoked_at = NULL WHERE id = :t", t=revoked)
    await _sql(
        org,
        user,
        "UPDATE agent_tokens SET expires_at = now() + interval '1 day' WHERE id = :t",
        t=expired,
    )
    assert not await _usable(by_revoked)
    assert not await _usable(by_expired)


# --- d. spend, reuse, workspace -------------------------------------------------


async def _note_with_attachment(c: AsyncClient, h: dict[str, str]) -> tuple[str, str]:
    nid = (await c.post("/notes", headers=h, json={"kind": "text", "text": "n"})).json()["id"]
    up = await c.post(
        f"/notes/{nid}/attachments",
        headers=h,
        files={"file": ("a.txt", b"contenuto", "text/plain")},
    )
    assert up.status_code == 200, up.text
    return str(nid), str(up.json()["id"])


async def test_d_a_multi_use_read_works_twice_then_dies_with_the_person() -> None:
    """Capability.sym, ``ACCEPTED_MINTER_LIVE``, for a read that spends
    nothing: each use reads the minter."""
    org, owner, human = await _workspace()
    member = await _second_member(org)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        nid, aid = await _note_with_attachment(c, _owner(human, org))
        raw = await _grant(org, member, None, resource=uuid.UUID(nid))
        for _ in range(2):
            r = await c.get(f"/attachments/{aid}/download", headers=_cap(raw))
            assert r.status_code == 200, r.text
        await _sql(org, owner, "UPDATE memberships SET role = 'guest' WHERE user_id = :u", u=member)
        r = await c.get(f"/attachments/{aid}/download", headers=_cap(raw))
        assert r.status_code == 401, r.text


async def test_d_a_capability_ignores_the_workspace_header_and_reaches_only_its_own() -> None:
    """Workspace B's header on workspace A's capability: A's resource is
    served (the token carries its org), and a capability minted in A naming
    B's resource reaches nothing, the person being owner of both."""
    org_a, user, human = await _workspace()
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        ws_b = await c.post("/workspaces", headers=_owner(human, org_a), json={"name": "B"})
        assert ws_b.status_code in (200, 201), ws_b.text
        org_b = uuid.UUID(ws_b.json()["id"])
        nid_a, aid_a = await _note_with_attachment(c, _owner(human, org_a))
        nid_b, aid_b = await _note_with_attachment(c, _owner(human, org_b))
        cap_a = await _grant(org_a, user, None, resource=uuid.UUID(nid_a))
        r = await c.get(
            f"/attachments/{aid_a}/download",
            headers={**_cap(cap_a), "X-Workspace-Id": str(org_b)},
        )
        assert r.status_code == 200, r.text
        r = await c.get(
            f"/attachments/{aid_b}/download",
            headers={**_cap(cap_a), "X-Workspace-Id": str(org_b)},
        )
        assert r.status_code in (403, 404), r.text
        cross = await _grant(org_a, user, None, resource=uuid.UUID(nid_b))
        r = await c.get(f"/attachments/{aid_b}/download", headers=_cap(cross))
        assert r.status_code in (403, 404), r.text


async def _burst(c: AsyncClient, fire: Any) -> list[int]:
    return sorted(r.status_code for r in await asyncio.gather(*(fire() for _ in range(_BURST))))


@pytest.mark.parametrize("parent", ["note", "task"])
async def test_d_eight_buffered_uploads_with_one_token_land_once(parent: str) -> None:
    org, user, human = await _workspace()
    h = _owner(human, org)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        if parent == "note":
            pid = (await c.post("/notes", headers=h, json={"kind": "text", "text": "n"})).json()[
                "id"
            ]
            kind = cap_svc.RESOURCE_NOTE
        else:
            pid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
            kind = cap_svc.RESOURCE_TASK
        raw = await _grant(
            org,
            user,
            None,
            action=cap_svc.ACTION_ATTACHMENT_WRITE,
            kind=kind,
            resource=uuid.UUID(pid),
        )

        async def fire() -> httpx.Response:
            return await c.post(
                f"/{parent}s/{pid}/attachments",
                headers=_cap(raw),
                files={"file": ("a.txt", b"x" * 4096, "text/plain")},
            )

        assert await _burst(c, fire) == [200] + [401] * (_BURST - 1)
        listed = (await c.get(f"/{parent}s/{pid}/attachments", headers=h)).json()
        assert len(listed) == 1


@pytest.fixture
def _streaming_store() -> Any:
    from _fake_attachment_store import FakeAttachmentStore

    from mycelium_core.attachment_store import set_attachment_store_override

    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


async def test_d_eight_streamed_uploads_with_one_token_land_once(_streaming_store: Any) -> None:
    org, user, human = await _workspace()
    h = _owner(human, org)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        nid = (await c.post("/notes", headers=h, json={"kind": "text", "text": "n"})).json()["id"]
        raw = await _grant(
            org,
            user,
            None,
            action=cap_svc.ACTION_ATTACHMENT_WRITE,
            kind=cap_svc.RESOURCE_NOTE,
            resource=uuid.UUID(nid),
        )

        async def fire() -> httpx.Response:
            return await c.post(
                f"/attachments/stream?filename=a.mp3&note_id={nid}",
                headers={**_cap(raw), "Content-Type": "audio/mpeg"},
                content=b"ID3\x04\x00" + b"\xff\xfb\x90\x00" * 40_000,
            )

        codes = await _burst(c, fire)
        assert codes == [201] + [401] * (_BURST - 1), codes
        assert len((await c.get(f"/notes/{nid}/attachments", headers=h)).json()) == 1


_TEXT_ROUTES = [f"{b}:{v}" for b in cap_svc.TEXT_BLOCK_KINDS for v in cap_svc.TEXT_BLOCK_VERBS]


@pytest.mark.parametrize("kind", _TEXT_ROUTES)
async def test_d_eight_text_block_redemptions_with_one_token_are_served_once(kind: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        a = (
            await c.post("/auth/signup", json={"email": _email(), "password": "pw-strong-123"})
        ).json()
        h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
        org, user = uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])
        raw, fire, _effects = await _spent_once_setup(c, h, org, user, kind)
        codes = await _burst(c, lambda: fire(c, raw))
        assert codes == [200] + [401] * (_BURST - 1), codes


async def test_d_a_spend_rolled_back_leaves_the_token_whole() -> None:
    """The spend runs in the route's transaction: a route that fails after
    it (a stale version here) leaves the token usable exactly once more."""
    org, user, human = await _workspace()
    h = _owner(human, org)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        nid = (await c.post("/notes", headers=h, json={"kind": "text", "text": "base"})).json()[
            "id"
        ]
        pid = (await c.get(f"/notes/{nid}", headers=h)).json()["parts"][0]["id"]
        raw = await _grant(
            org,
            user,
            None,
            action=cap_svc.ACTION_NOTE_PART_BODY_WRITE,
            kind=cap_svc.RESOURCE_NOTE_PART,
            resource=uuid.UUID(pid),
        )
        url = f"/notes/{nid}/parts/{pid}/body/stream"
        stale = await c.put(url, headers=_cap(raw), params={"expected_version": 99}, content=b"x")
        assert stale.status_code == 409, stale.text
        ok = await c.put(url, headers=_cap(raw), params={"expected_version": 1}, content=b"y")
        assert ok.status_code == 200, ok.text
        again = await c.put(url, headers=_cap(raw), params={"expected_version": 2}, content=b"z")
        assert again.status_code == 401, again.text


# --- e. guest ---------------------------------------------------------------------


async def test_e_a_guest_cannot_mint() -> None:
    org, owner, _human = await _workspace()
    member = await _second_member(org)
    await _sql(org, owner, "UPDATE memberships SET role = 'guest' WHERE user_id = :u", u=member)
    with pytest.raises(Exception):  # noqa: B017 -- any refusal; a token is the failure
        await _grant(org, member, None)
