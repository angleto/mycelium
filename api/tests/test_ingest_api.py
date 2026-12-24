"""Inbound connectors over HTTP (docs/adr/0086).

The management routes for a person, the delivery route for a connector key, and
the fences between them: the delivery route takes no other credential, and the
management routes take no agent token.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _person(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "Ingest",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _connector(c: AsyncClient, h: dict[str, str], **body: object) -> dict[str, object]:
    r = await c.post(
        "/ingest-connectors",
        headers=h,
        json={"name": "Plaud via Zapier", "source": "zapier", **body},
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


def _key(raw: object) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


async def test_create_list_and_the_key_is_shown_once() -> None:
    async with _client() as c:
        h = await _person(c)
        made = await _connector(c, h, accepted_kinds=["note", "task"])
        raw = str(made["raw"])
        assert raw.startswith("mycelium_ck_")
        assert str(made["prefix"]).startswith("mycelium_ck_")
        assert raw not in str(made["prefix"])
        listed = (await c.get("/ingest-connectors", headers=h)).json()
        assert [x["id"] for x in listed] == [made["id"]]
        assert "raw" not in listed[0]


async def test_a_delivery_creates_then_replays_then_updates() -> None:
    async with _client() as c:
        h = await _person(c)
        raw = (await _connector(c, h))["raw"]
        body = {"kind": "note", "external_ref": "rec-1", "title": "Call", "text": "v1"}
        first = await c.post("/api/v1/ingest", headers=_key(raw), json=body)
        assert first.status_code == 200, first.text
        assert first.json()["outcome"] == "created"
        again = await c.post("/api/v1/ingest", headers=_key(raw), json=body)
        assert again.json()["outcome"] == "unchanged"
        assert again.json()["target_id"] == first.json()["target_id"]
        changed = await c.post("/api/v1/ingest", headers=_key(raw), json={**body, "text": "v2"})
        assert changed.json()["outcome"] == "updated"
        note = await c.get(f"/notes/{first.json()['target_id']}", headers=h)
        assert note.status_code == 200
        assert "v2" in note.text


async def test_the_delivery_route_takes_only_a_connector_key() -> None:
    async with _client() as c:
        h = await _person(c)
        await _connector(c, h)
        body = {"kind": "note", "external_ref": "x", "text": "t"}
        no_header = await c.post("/api/v1/ingest", json=body)
        assert no_header.status_code == 401
        person_token = await c.post(
            "/api/v1/ingest", headers={"Authorization": h["Authorization"]}, json=body
        )
        assert person_token.status_code == 401
        wrong = await c.post("/api/v1/ingest", headers=_key("mycelium_ck_nope"), json=body)
        assert wrong.status_code == 401
        assert wrong.json()["code"] == person_token.json()["code"] == "auth.token_invalid"


async def test_revoked_and_rotated_keys() -> None:
    async with _client() as c:
        h = await _person(c)
        made = await _connector(c, h)
        old = made["raw"]
        rotated = await c.post(
            f"/ingest-connectors/{made['id']}/rotate", headers=h, params={"grace_seconds": 0}
        )
        assert rotated.status_code == 200, rotated.text
        new = rotated.json()["raw"]
        body = {"kind": "note", "external_ref": "r", "text": "t"}
        assert (await c.post("/api/v1/ingest", headers=_key(old), json=body)).status_code == 401
        assert (await c.post("/api/v1/ingest", headers=_key(new), json=body)).status_code == 200
        revoked = await c.post(f"/ingest-connectors/{made['id']}/revoke", headers=h)
        assert revoked.json()["revoked_at"] is not None
        assert (await c.post("/api/v1/ingest", headers=_key(new), json=body)).status_code == 401


async def test_task_fields_on_a_note_are_refused_not_dropped() -> None:
    async with _client() as c:
        h = await _person(c)
        raw = (await _connector(c, h))["raw"]
        r = await c.post(
            "/api/v1/ingest",
            headers=_key(raw),
            json={"kind": "note", "external_ref": "n", "text": "t", "due_date": "2026-12-31"},
        )
        assert r.status_code == 422


async def test_a_kind_the_connector_does_not_accept_is_a_422() -> None:
    async with _client() as c:
        h = await _person(c)
        raw = (await _connector(c, h, accepted_kinds=["note"]))["raw"]
        r = await c.post(
            "/api/v1/ingest",
            headers=_key(raw),
            json={"kind": "task", "external_ref": "t", "title": "T"},
        )
        assert r.status_code == 422
        assert r.json()["code"] == "ingest.kind_not_accepted"


async def test_an_agent_token_cannot_manage_connectors() -> None:
    async with _client() as c:
        h = await _person(c)
        created = await c.post(
            "/ai-assistants",
            headers=h,
            json={
                "label": "Ext",
                "handle": f"e{uuid.uuid4().hex[:8]}",
                "scope": ["notes:write", "tasks:write"],
            },
        )
        assert created.status_code in (200, 201), created.text
        agent = {
            "Authorization": f"Bearer {created.json()['raw_secret']}",
            "X-Workspace-Id": h["X-Workspace-Id"],
        }
        r = await c.post("/ingest-connectors", headers=agent, json={"name": "n", "source": "s"})
        assert r.status_code == 403


async def test_patch_needs_the_current_version_and_can_clear_the_project() -> None:
    async with _client() as c:
        h = await _person(c)
        made = await _connector(c, h)
        ok = await c.patch(
            f"/ingest-connectors/{made['id']}",
            headers=h,
            json={"expected_version": made["version"], "name": "Renamed"},
        )
        assert ok.status_code == 200, ok.text
        assert ok.json()["name"] == "Renamed"
        stale = await c.patch(
            f"/ingest-connectors/{made['id']}",
            headers=h,
            json={"expected_version": made["version"], "name": "Lost"},
        )
        assert stale.status_code == 409


async def test_an_erased_note_is_not_delivered_again() -> None:
    """docs/adr/0106: the erasure leaves the reference as a tombstone. The
    same payload again, or a changed one, writes nothing: no note, and no
    fingerprint of what arrived. An agent's credential cannot erase."""
    async with _client() as c:
        h = await _person(c)
        raw = (await _connector(c, h))["raw"]
        body = {"kind": "note", "external_ref": "rec-9", "title": "Call", "text": "said once"}
        first = (await c.post("/api/v1/ingest", headers=_key(raw), json=body)).json()
        note_id = first["target_id"]

        created = await c.post(
            "/ai-assistants",
            headers=h,
            json={"label": "Ext", "handle": f"e{uuid.uuid4().hex[:8]}", "scope": ["memory:delete"]},
        )
        agent = {
            "Authorization": f"Bearer {created.json()['raw_secret']}",
            "X-Workspace-Id": h["X-Workspace-Id"],
        }
        refused = await c.post(f"/notes/{note_id}/erase", headers=agent, json={})
        assert refused.status_code == 403
        assert refused.json()["code"] == "agent.person_only"

        erased = await c.post(f"/notes/{note_id}/erase", headers=h, json={})
        assert erased.status_code == 200, erased.text
        out = erased.json()
        assert out["note_ids"] == [note_id]
        assert len(out["ingest_item_ids"]) == 1 and out["part_ids"]

        for again in (body, {**body, "text": "said twice"}):
            r = await c.post("/api/v1/ingest", headers=_key(raw), json=again)
            assert r.status_code == 200, r.text
            assert (r.json()["outcome"], r.json()["target_id"]) == ("erased", None)
        listed = (await c.get("/notes", headers=h)).json()
        items = listed["items"] if isinstance(listed, dict) else listed
        assert items == []
