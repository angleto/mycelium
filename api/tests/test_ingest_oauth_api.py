"""An inbound connector reached over OAuth, over the real routes (docs/adr/0091).

The parties act in this order:

    a person in the settings        POST /oauth/clients {confidential: true}
    the client (a Zapier app)       GET  /oauth/authorize  scope=ingest:deliver
    the person on the consent page  GET  /oauth/consent, POST /oauth/consent/approve
                                    (choosing a connector, or naming a new one)
    the client, with the code       POST /oauth/token  (client secret + PKCE)
    the client, with the token      POST /api/v1/ingest
    the client, an hour later       POST /oauth/token  grant_type=refresh_token

and then the ways a grant must stop or must not start: a wrong secret, a
replayed refresh token, a revoked grant, a revoked connector, a removed
client, a refresh token presented by another client, a scope that mixes
ingest with anything else, an answer that does not fit the purpose.
"""

from __future__ import annotations

import base64
import datetime
import hashlib
import secrets
import uuid
from collections.abc import AsyncIterator
from typing import Any
from urllib.parse import parse_qs, urlsplit

import pytest
from httpx import AsyncClient, BasicAuth, Response
from tests_helpers import StepUpTransport, random_ula48

from mycelium_api.main import app
from mycelium_core.services import ingest_oauth

ISSUER = "https://mcp.example"
CALLBACK = "https://zapier.example/dashboard/auth/oauth/return/App1CLIAPI/"
SCOPE = "ingest:deliver"


@pytest.fixture
async def c() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        # Its own /48 per client, the bucket the per-origin bounds count by.
        transport=StepUpTransport(app, client=(f"{random_ula48()}::1", 123)),
        base_url="http://backend",
        headers={"X-Forwarded-Proto": "https", "X-Forwarded-Host": "mcp.example"},
    ) as client:
        yield client


def _pkce() -> tuple[str, str]:
    verifier = secrets.token_urlsafe(48)
    digest = hashlib.sha256(verifier.encode("ascii")).digest()
    return verifier, base64.urlsafe_b64encode(digest).rstrip(b"=").decode("ascii")


async def _person(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "Studio",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _confidential(c: AsyncClient, person: dict[str, str]) -> tuple[str, str]:
    r = await c.post(
        "/oauth/clients",
        headers=person,
        json={"client_name": "Zapier", "redirect_uris": [CALLBACK], "confidential": True},
    )
    assert r.status_code == 201, r.text
    body = r.json()
    assert body["confidential"] is True
    assert body["client_id"].startswith("mycelium_cc_")
    assert body["client_secret"].startswith("mycelium_cs_")
    return body["client_id"], body["client_secret"]


async def _connector(c: AsyncClient, person: dict[str, str], name: str = "Plaud") -> str:
    r = await c.post("/ingest-connectors", headers=person, json={"name": name, "source": "zapier"})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _authorize(
    c: AsyncClient, client_id: str, challenge: str, scope: str = SCOPE, **extra: str
) -> Response:
    return await c.get(
        "/oauth/authorize",
        params={
            "response_type": "code",
            "client_id": client_id,
            "redirect_uri": CALLBACK,
            "code_challenge": challenge,
            "code_challenge_method": "S256",
            "state": "st-1",
            "scope": scope,
            **extra,
        },
    )


def _request_id(resp: Response) -> str:
    assert resp.status_code == 302, resp.text
    loc = urlsplit(resp.headers["location"])
    assert loc.path == "/oauth/consent", resp.headers["location"]
    return parse_qs(loc.query)["request"][0]


async def _approve(c: AsyncClient, person: dict[str, str], rid: str, **answer: Any) -> Response:
    return await c.post("/oauth/consent/approve", headers=person, json={"request": rid, **answer})


def _code(resp: Response) -> str:
    assert resp.status_code == 200, resp.text
    target = urlsplit(resp.json()["redirect_url"])
    assert f"{target.scheme}://{target.netloc}{target.path}" == CALLBACK
    q = parse_qs(target.query)
    assert q["state"] == ["st-1"]
    return q["code"][0]


async def _exchange(
    c: AsyncClient, client_id: str, secret: str | None, code: str, verifier: str
) -> Response:
    form = {
        "grant_type": "authorization_code",
        "code": code,
        "redirect_uri": CALLBACK,
        "code_verifier": verifier,
    }
    if secret is None:
        return await c.post("/oauth/token", data={**form, "client_id": client_id})
    # HTTP Basic here; the refresh below uses the form body, so both of the
    # methods the metadata advertises are exercised.
    return await c.post("/oauth/token", data=form, auth=BasicAuth(client_id, secret))


async def _refresh(c: AsyncClient, client_id: str, secret: str | None, token: str) -> Response:
    form = {"grant_type": "refresh_token", "refresh_token": token, "client_id": client_id}
    if secret is not None:
        form["client_secret"] = secret
    return await c.post("/oauth/token", data=form)


async def _deliver(
    c: AsyncClient, access: str, ref: str = "plaud:2026-12-03T09:31:22Z"
) -> Response:
    return await c.post(
        "/api/v1/ingest",
        headers={"Authorization": f"Bearer {access}"},
        json={"kind": "note", "external_ref": ref, "title": "Call", "text": "summary"},
    )


async def _granted(
    c: AsyncClient, person: dict[str, str], client_id: str, secret: str | None, connector_id: str
) -> dict[str, Any]:
    verifier, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    code = _code(await _approve(c, person, rid, ingest_connector_id=connector_id))
    tok = await _exchange(c, client_id, secret, code, verifier)
    assert tok.status_code == 200, tok.text
    return dict(tok.json())


# ----- the whole flow ----------------------------------------------------------


async def test_the_ingest_scope_is_published_by_its_resource_only(c: AsyncClient) -> None:
    meta = (await c.get("/.well-known/oauth-authorization-server")).json()
    assert "refresh_token" in meta["grant_types_supported"]
    # Not in the catalogue MCP clients request whole: it cannot be combined,
    # so listing it there would refuse every one of them.
    assert SCOPE not in meta["scopes_supported"]
    resource = (await c.get("/.well-known/oauth-protected-resource/api/v1/ingest")).json()
    assert resource["resource"] == f"{ISSUER}/api/v1/ingest"
    assert resource["scopes_supported"] == [SCOPE]
    mcp = (await c.get("/.well-known/oauth-protected-resource/mcp")).json()
    assert "scopes_supported" not in mcp
    assert {"client_secret_basic", "client_secret_post"} <= set(
        meta["token_endpoint_auth_methods_supported"]
    )


async def test_a_confidential_client_delivers_and_refreshes(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)

    verifier, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    shown = (await c.get("/oauth/consent", headers=person, params={"request": rid})).json()
    assert shown["purpose"] == "ingest"
    assert shown["client_name"] == "Zapier"
    assert shown["redirect_target"] == "https://zapier.example"

    code = _code(await _approve(c, person, rid, ingest_connector_id=connector_id))
    tok = await _exchange(c, client_id, secret, code, verifier)
    assert tok.status_code == 200, tok.text
    body = tok.json()
    assert body["access_token"].startswith("mycelium_cat_")
    assert body["refresh_token"].startswith("mycelium_crt_")
    assert body["expires_in"] == int(ingest_oauth.ACCESS_TTL.total_seconds())
    assert body["scope"] == SCOPE
    assert tok.headers["cache-control"] == "no-store"

    first = await _deliver(c, body["access_token"])
    assert first.status_code == 200, first.text
    assert first.json()["outcome"] == "created"

    again = await _refresh(c, client_id, secret, body["refresh_token"])
    assert again.status_code == 200, again.text
    rotated = again.json()
    assert rotated["refresh_token"] != body["refresh_token"]
    assert rotated["access_token"] != body["access_token"]
    replay = await _deliver(c, rotated["access_token"])
    assert replay.status_code == 200, replay.text
    assert replay.json()["outcome"] == "unchanged"
    assert replay.json()["item_id"] == first.json()["item_id"]

    grants = (await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)).json()
    assert len(grants) == 1
    assert grants[0]["client_id"] == client_id
    assert grants[0]["redirect_target"] == "https://zapier.example"
    assert grants[0]["revoked_at"] is None
    assert grants[0]["last_used_at"] is not None


async def test_the_consent_page_can_create_the_connector(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    verifier, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    code = _code(await _approve(c, person, rid, new_ingest_connector={"name": "Plaud recordings"}))
    tok = await _exchange(c, client_id, secret, code, verifier)
    assert tok.status_code == 200, tok.text
    assert (await _deliver(c, tok.json()["access_token"])).status_code == 200

    connectors = (await c.get("/ingest-connectors", headers=person)).json()
    assert [x["name"] for x in connectors] == ["Plaud recordings"]
    assert connectors[0]["source"] == "Zapier"
    grants = (
        await c.get(f"/ingest-connectors/{connectors[0]['id']}/oauth-grants", headers=person)
    ).json()
    assert len(grants) == 1


async def test_a_public_client_refreshes_with_its_client_id_alone(c: AsyncClient) -> None:
    person = await _person(c)
    reg = await c.post("/oauth/register", json={"client_name": "n8n", "redirect_uris": [CALLBACK]})
    assert reg.status_code == 201, reg.text
    client_id = reg.json()["client_id"]
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, None, connector_id)
    again = await _refresh(c, client_id, None, body["refresh_token"])
    assert again.status_code == 200, again.text


# ----- the client must prove its secret ------------------------------------------


async def test_a_wrong_secret_is_refused_and_does_not_burn_the_code(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    verifier, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    code = _code(await _approve(c, person, rid, ingest_connector_id=connector_id))

    wrong = await _exchange(c, client_id, "mycelium_cs_not-it", code, verifier)
    assert wrong.status_code == 401, wrong.text
    assert wrong.json()["error"] == "invalid_client"
    missing = await c.post(
        "/oauth/token",
        data={
            "grant_type": "authorization_code",
            "code": code,
            "redirect_uri": CALLBACK,
            "code_verifier": verifier,
            "client_id": client_id,
        },
    )
    assert missing.status_code == 401, missing.text
    # The client is authenticated before its code is looked at.
    right = await _exchange(c, client_id, secret, code, verifier)
    assert right.status_code == 200, right.text


async def test_a_rotated_secret_stops_the_old_one_at_refresh(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    body = await _granted(c, person, client_id, secret, await _connector(c, person))
    rot = await c.post(f"/oauth/clients/{client_id}/rotate-secret", headers=person)
    assert rot.status_code == 200, rot.text
    new_secret = rot.json()["client_secret"]
    assert new_secret and new_secret != secret
    listed = (await c.get("/oauth/clients", headers=person)).json()
    assert all(x["client_secret"] is None for x in listed)

    old = await _refresh(c, client_id, secret, body["refresh_token"])
    assert old.status_code == 401, old.text
    new = await _refresh(c, client_id, new_secret, body["refresh_token"])
    assert new.status_code == 200, new.text


async def test_a_public_client_has_no_secret_to_rotate(c: AsyncClient) -> None:
    person = await _person(c)
    made = await c.post(
        "/oauth/clients",
        headers=person,
        json={"client_name": "Cursor", "redirect_uris": [CALLBACK]},
    )
    assert made.status_code == 201, made.text
    r = await c.post(f"/oauth/clients/{made.json()['client_id']}/rotate-secret", headers=person)
    assert r.status_code == 404, r.text


# ----- the refresh token ---------------------------------------------------------


async def test_a_replayed_refresh_token_revokes_the_whole_grant(
    c: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_oauth, "REFRESH_REUSE_GRACE", datetime.timedelta(0))
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)

    legit = await _refresh(c, client_id, secret, body["refresh_token"])
    assert legit.status_code == 200, legit.text
    stolen = await _refresh(c, client_id, secret, body["refresh_token"])
    assert stolen.status_code == 400, stolen.text
    assert stolen.json()["error"] == "invalid_grant"

    # Every generation dies with it: the legitimate client's new pair too.
    assert (await _deliver(c, legit.json()["access_token"])).status_code == 401
    assert (await _refresh(c, client_id, secret, legit.json()["refresh_token"])).status_code == 400
    grants = (await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)).json()
    assert grants[0]["revoked_reason"] == "refresh_reuse"


async def test_a_replay_within_the_grace_is_a_retry_not_a_theft(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)
    first = await _refresh(c, client_id, secret, body["refresh_token"])
    retry = await _refresh(c, client_id, secret, body["refresh_token"])
    assert first.status_code == 200, first.text
    assert retry.status_code == 200, retry.text
    assert (await _deliver(c, first.json()["access_token"])).status_code == 200
    grants = (await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)).json()
    assert grants[0]["revoked_at"] is None


async def test_another_clients_refresh_token_is_refused_without_revoking(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    other_id, other_secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)
    r = await _refresh(c, other_id, other_secret, body["refresh_token"])
    assert r.status_code == 400, r.text
    assert r.json()["error"] == "invalid_grant"
    assert (await _refresh(c, client_id, secret, body["refresh_token"])).status_code == 200


async def test_an_access_token_is_not_a_refresh_token(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    body = await _granted(c, person, client_id, secret, await _connector(c, person))
    r = await _refresh(c, client_id, secret, body["access_token"])
    assert r.status_code == 400, r.text


# ----- what stops a grant --------------------------------------------------------


async def test_revoking_the_grant_stops_delivery_and_refresh(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)
    grant_id = (
        await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)
    ).json()[0]["id"]
    r = await c.post(
        f"/ingest-connectors/{connector_id}/oauth-grants/{grant_id}/revoke", headers=person
    )
    assert r.status_code == 200, r.text
    assert r.json()["revoked_reason"] == "person"
    assert (await _deliver(c, body["access_token"])).status_code == 401
    assert (await _refresh(c, client_id, secret, body["refresh_token"])).status_code == 400
    # Idempotent, and the first reason stays.
    again = await c.post(
        f"/ingest-connectors/{connector_id}/oauth-grants/{grant_id}/revoke", headers=person
    )
    assert again.status_code == 200 and again.json()["revoked_reason"] == "person"


async def test_revoking_the_connector_stops_its_grants(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)
    r = await c.post(f"/ingest-connectors/{connector_id}/revoke", headers=person)
    assert r.status_code == 200, r.text
    assert (await _deliver(c, body["access_token"])).status_code == 401
    assert (await _refresh(c, client_id, secret, body["refresh_token"])).status_code == 400


async def test_removing_the_client_revokes_its_grants(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    body = await _granted(c, person, client_id, secret, connector_id)
    r = await c.delete(f"/oauth/clients/{client_id}", headers=person)
    assert r.status_code == 204, r.text
    assert (await _deliver(c, body["access_token"])).status_code == 401
    grants = (await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)).json()
    assert grants[0]["revoked_reason"] == "client_removed"


async def test_an_expired_access_token_is_refused(
    c: AsyncClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(ingest_oauth, "ACCESS_TTL", datetime.timedelta(seconds=-1))
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    body = await _granted(c, person, client_id, secret, await _connector(c, person))
    assert (await _deliver(c, body["access_token"])).status_code == 401


# ----- what a consent may and may not be ------------------------------------------


async def test_ingest_cannot_be_mixed_with_other_scopes(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, _ = await _confidential(c, person)
    _, challenge = _pkce()
    r = await _authorize(c, client_id, challenge, scope=f"{SCOPE} tasks:read")
    assert r.status_code == 302, r.text
    q = parse_qs(urlsplit(r.headers["location"]).query)
    assert q["error"] == ["invalid_scope"]


async def test_the_resource_must_be_the_delivery_endpoint(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, _ = await _confidential(c, person)
    _, challenge = _pkce()
    wrong = await _authorize(c, client_id, challenge, resource=f"{ISSUER}/mcp")
    assert parse_qs(urlsplit(wrong.headers["location"]).query)["error"] == ["invalid_target"]
    right = await _authorize(c, client_id, challenge, resource=f"{ISSUER}/api/v1/ingest")
    _request_id(right)


async def test_the_answer_must_fit_the_purpose(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, _ = await _confidential(c, person)
    connector_id = await _connector(c, person)
    _, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    neither = await _approve(c, person, rid, label="x", scope=["tasks:read"])
    assert neither.status_code == 422, neither.text
    both = await _approve(
        c, person, rid, ingest_connector_id=connector_id, new_ingest_connector={"name": "n"}
    )
    assert both.status_code == 422, both.text
    # Still answerable: a refused answer claims nothing.
    assert _code(await _approve(c, person, rid, ingest_connector_id=connector_id))

    _, challenge = _pkce()
    assistant_rid = _request_id(await _authorize(c, client_id, challenge, scope="tasks:read"))
    no_label = await _approve(c, person, assistant_rid, ingest_connector_id=connector_id)
    assert no_label.status_code == 422, no_label.text


async def test_a_revoked_connector_cannot_be_granted(c: AsyncClient) -> None:
    person = await _person(c)
    client_id, _ = await _confidential(c, person)
    connector_id = await _connector(c, person)
    await c.post(f"/ingest-connectors/{connector_id}/revoke", headers=person)
    _, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    r = await _approve(c, person, rid, ingest_connector_id=connector_id)
    assert r.status_code == 409, r.text


async def test_another_workspaces_connector_reads_as_absent(c: AsyncClient) -> None:
    person = await _person(c)
    stranger = await _person(c)
    client_id, _ = await _confidential(c, person)
    theirs = await _connector(c, stranger)
    _, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    r = await _approve(c, person, rid, ingest_connector_id=theirs)
    assert r.status_code == 404, r.text


# ----- the delivery route ----------------------------------------------------------


async def test_the_delivery_route_authenticates_before_it_validates(c: AsyncClient) -> None:
    """The Zapier app tests its connection with an empty body: a valid token
    must get the validation error (nothing written), an invalid one a 401."""
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    body = await _granted(c, person, client_id, secret, await _connector(c, person))
    ok = await c.post(
        "/api/v1/ingest", headers={"Authorization": f"Bearer {body['access_token']}"}, json={}
    )
    assert ok.status_code == 422, ok.text
    bad = await c.post(
        "/api/v1/ingest", headers={"Authorization": "Bearer mycelium_cat_nope"}, json={}
    )
    assert bad.status_code == 401, bad.text


async def test_a_connector_revoked_before_the_exchange_issues_nothing(c: AsyncClient) -> None:
    """The issuer re-reads the connector at the exchange: an approval given
    while it was live is not honoured once it is revoked."""
    person = await _person(c)
    client_id, secret = await _confidential(c, person)
    connector_id = await _connector(c, person)
    verifier, challenge = _pkce()
    rid = _request_id(await _authorize(c, client_id, challenge))
    code = _code(await _approve(c, person, rid, ingest_connector_id=connector_id))
    await c.post(f"/ingest-connectors/{connector_id}/revoke", headers=person)
    tok = await _exchange(c, client_id, secret, code, verifier)
    assert tok.status_code == 400, tok.text
    assert tok.json()["error"] == "invalid_grant"
    grants = (await c.get(f"/ingest-connectors/{connector_id}/oauth-grants", headers=person)).json()
    assert grants == []
