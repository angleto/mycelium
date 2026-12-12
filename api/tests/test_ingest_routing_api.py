"""Routing of an inbound connector over HTTP (docs/adr/0107).

The switch and the allowed projects are edited with the connector, the
delivery says the note is queued, and the note says what the router decided.
The decision itself is covered against the engine in
core/tests/test_ingest_routing.py; here, the surface.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
from _fake_embedder import FakeEmbedder
from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services import ingest_routing

PHISHING = "phishing campaign template awareness simulation lure landing click"


@pytest.fixture(autouse=True)
def _fake_embedder(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    # The router reads only vectors of a calibrated model (the production
    # model's thresholds, lent to the deterministic one).
    set_embedder_override(FakeEmbedder)
    monkeypatch.setitem(
        ingest_routing.CALIBRATIONS,
        FakeEmbedder.model_id,
        ingest_routing.Calibration(
            FakeEmbedder.model_id,
            min_score=ingest_routing.MIN_SCORE,
            min_margin=ingest_routing.MIN_MARGIN,
        ),
    )
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


async def _person(c: AsyncClient) -> dict[str, str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "Routing",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {a['token']}",
        "X-Workspace-Id": a["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _project(c: AsyncClient, h: dict[str, str], name: str) -> str:
    r = await c.post("/projects", headers=h, json={"name": name})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _patch(
    c: AsyncClient, h: dict[str, str], conn: dict[str, Any], **body: object
) -> tuple[int, dict[str, Any]]:
    r = await c.patch(
        f"/ingest-connectors/{conn['id']}",
        headers=h,
        json={"expected_version": conn["version"], **body},
    )
    return r.status_code, dict(r.json())


async def test_routing_is_edited_with_the_connector_and_answered_by_the_delivery() -> None:
    async with _client() as c:
        h = await _person(c)
        inbox = await _project(c, h, "Inbox")
        phishing = await _project(c, h, "Phishing")
        for i in range(3):
            r = await c.post(
                "/notes",
                headers=h,
                json={"kind": "text", "text": f"{PHISHING} {i}", "project_id": phishing},
            )
            assert r.status_code in (200, 201), r.text
        r = await c.post(
            "/ingest-connectors",
            headers=h,
            json={"name": "Plaud", "source": "zapier", "default_project_tag_id": inbox},
        )
        assert r.status_code == 200, r.text
        made = dict(r.json())
        assert (made["routing_enabled"], made["route_project_ids"]) == (False, [])

        status, body = await _patch(c, h, made, routing_enabled=True, route_project_ids=[phishing])
        assert status == 200, body
        assert (body["routing_enabled"], body["route_project_ids"]) == (True, [phishing])
        listed = (await c.get("/ingest-connectors", headers=h)).json()
        assert [x["route_project_ids"] for x in listed if x["id"] == made["id"]] == [[phishing]]

        r = await c.post(
            "/api/v1/ingest",
            headers={"Authorization": f"Bearer {made['raw']}"},
            json={"kind": "note", "external_ref": "rec-1", "text": PHISHING},
        )
        assert r.status_code == 200, r.text
        delivered = r.json()
        assert delivered["routing_state"] == "pending"
        assert delivered["project_tag_id"] == inbox

        note = (await c.get(f"/notes/{delivered['target_id']}", headers=h)).json()
        assert note["ingest_routing"]["state"] == "pending"
        assert note["ingest_routing"]["connector_name"] == "Plaud"

        assert await ingest_routing.run_due(limit=10_000) >= 1
        note = (await c.get(f"/notes/{delivered['target_id']}", headers=h)).json()
        assert note["project_id"] == phishing
        assert note["ingest_routing"]["state"] == "routed"
        assert note["ingest_routing"]["reason"] == "confident"
        assert note["ingest_routing"]["fallback_project_id"] == inbox

        # The replay of the same delivery says what happened since.
        r = await c.post(
            "/api/v1/ingest",
            headers={"Authorization": f"Bearer {made['raw']}"},
            json={"kind": "note", "external_ref": "rec-1", "text": PHISHING},
        )
        assert (r.json()["outcome"], r.json()["routing_state"]) == ("unchanged", "routed")


async def test_only_projects_can_be_allowed() -> None:
    async with _client() as c:
        h = await _person(c)
        tag = await c.post("/tags", headers=h, json={"kind": "generic", "name": "inbox"})
        r = await c.post("/ingest-connectors", headers=h, json={"name": "P", "source": "zapier"})
        status, body = await _patch(c, h, r.json(), route_project_ids=[tag.json()["id"]])
        assert status == 422
        assert body["code"] == "ingest_connector.route_not_project"


async def test_a_note_no_connector_delivered_has_no_routing() -> None:
    async with _client() as c:
        h = await _person(c)
        r = await c.post("/notes", headers=h, json={"kind": "text", "text": "hand written"})
        assert r.status_code in (200, 201), r.text
        note = (await c.get(f"/notes/{r.json()['id']}", headers=h)).json()
        assert note["ingest_routing"] is None
