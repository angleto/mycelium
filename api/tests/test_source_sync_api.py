"""Pull connectors over HTTP (docs/adr/0097), end to end.

A person connects a recorder (docs/adr/0095), creates a pull connector on it,
presses "Sync now"; the worker's own entry point (``mycelium_worker.source_sync
.run_once``) claims and runs the sync against ``_fake_mcp_source_server``
through the real address check; the person sees the note and the outcome.
"""

from __future__ import annotations

import datetime
import uuid
from collections.abc import AsyncIterator, Iterator
from urllib.parse import parse_qs, urlsplit

import httpx
import pytest
from _fake_attachment_store import FakeAttachmentStore
from _fake_mcp_auth_server import SERVER_URL
from _fake_mcp_source_server import FakeMcpSourceServer, FakeRecording
from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app
from mycelium_api.routers import mcp_connections as router_mod
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.outbound_http import PublicOnlyTransport
from mycelium_core.services import source_sync
from mycelium_core.services.source_session import SourceNetwork
from mycelium_worker import source_sync as worker

T0 = (datetime.datetime.now(datetime.UTC) - datetime.timedelta(days=2)).replace(microsecond=0)


@pytest.fixture
def fake() -> Iterator[FakeMcpSourceServer]:
    server = FakeMcpSourceServer(allowed_redirect_prefix="http://t/")

    async def _http() -> AsyncIterator[httpx.AsyncClient]:
        async with httpx.AsyncClient(
            transport=PublicOnlyTransport(server.transport(), resolve=server.resolver),
            timeout=5.0,
            follow_redirects=False,
        ) as client:
            yield client

    app.dependency_overrides[router_mod.mcp_http] = _http
    source_sync.set_network_override(
        SourceNetwork(inner=server.transport(), resolve=server.resolver)
    )
    store = FakeAttachmentStore()
    set_attachment_store_override(lambda: store)
    try:
        yield server
    finally:
        app.dependency_overrides.pop(router_mod.mcp_http, None)
        source_sync.set_network_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


async def _connected(c: AsyncClient, fake: FakeMcpSourceServer) -> tuple[dict[str, str], str]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "Recordings",
            },
        )
    ).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    made = (
        await c.post(
            "/mcp-connections", headers=h, json={"name": "Recorder", "server_url": SERVER_URL}
        )
    ).json()
    code, state = fake.consent(made["authorize_url"])
    r = await c.get("/oauth/mcp/callback", params={"code": code, "state": state})
    assert parse_qs(urlsplit(r.headers["location"]).query)["mcp"] == ["connected"]
    return h, made["connection"]["id"]


async def test_sync_now_through_the_route_and_the_worker(fake: FakeMcpSourceServer) -> None:
    fake.add(
        FakeRecording(
            "r1",
            "Standup",
            T0,
            90_000,
            transcript=[("Speaker 1", 0, "Hello."), ("Speaker 2", 3000, "Hi.")],
            summary="## Summary\n\nAll good.",
        )
    )
    async with _client() as c:
        h, connection_id = await _connected(c, fake)
        adapters = (await c.get("/source-adapters", headers=h)).json()
        assert {"name": "plaud", "label": "Plaud"} in adapters

        made = await c.post(
            "/ingest-connectors/pull",
            headers=h,
            json={
                "name": "Recorder",
                "adapter": "plaud",
                "mcp_connection_id": connection_id,
                "sync_interval": "daily",
            },
        )
        assert made.status_code == 200, made.text
        row = made.json()
        assert row["mode"] == "pull" and row["prefix"] is None and row["expires_at"] is None
        assert row["sync_requested_at"] is not None  # the first sync is queued

        asked = await c.post(f"/ingest-connectors/{row['id']}/sync", headers=h)
        assert asked.status_code == 200
        assert asked.json()["state"] == "queued"

        # The worker's own tick: claims what is due across workspaces, runs it.
        assert await worker.run_once() >= 1

        [listed] = [
            x for x in (await c.get("/ingest-connectors", headers=h)).json() if x["id"] == row["id"]
        ]
        assert listed["last_sync_outcome"] == "ok", listed["last_sync_error"]
        assert listed["last_sync_counts"]["created"] == 1
        assert listed["sync_running"] is False
        assert listed["next_sync_at"] is not None

        found = await c.get("/notes", headers=h, params={"kind": "voice"})
        assert found.status_code == 200, found.text
        titles = [n["title"] for n in found.json()["items"]]
        assert "Standup" in titles

        # The switch for automatic categorisation and a new interval preset
        # are part of the connector's configuration.
        assert listed["type_from_speakers"] is True
        edited = await c.patch(
            f"/ingest-connectors/{row['id']}",
            headers=h,
            json={
                "expected_version": listed["version"],
                "type_from_speakers": False,
                "sync_interval": "15m",
            },
        )
        assert edited.status_code == 200, edited.text
        assert edited.json()["type_from_speakers"] is False
        assert edited.json()["sync_interval"] == "15m"

        # Rotating a key it does not have is refused, plainly.
        rot = await c.post(f"/ingest-connectors/{row['id']}/rotate", headers=h)
        assert rot.status_code == 422
        assert rot.json()["code"] == "ingest_connector.not_push"


async def test_a_pull_connector_on_someone_elses_connection_is_refused(
    fake: FakeMcpSourceServer,
) -> None:
    async with _client() as c:
        _, connection_id = await _connected(c, fake)
        other, _ = await _connected(c, fake)
        r = await c.post(
            "/ingest-connectors/pull",
            headers=other,
            json={"name": "X", "adapter": "plaud", "mcp_connection_id": connection_id},
        )
        assert r.status_code == 422
        assert r.json()["code"] == "ingest_connector.source_not_active"


async def test_a_pull_connector_takes_over_a_zap_over_http(fake: FakeMcpSourceServer) -> None:
    """The switch from a zap as a person makes it: the zap delivered a
    recording, the pull connector is created replacing the zap's connector,
    the worker syncs, and the recording is still one note, now with audio."""
    fake.add(FakeRecording("r1", "Standup", T0, 90_000, summary="## Summary\n\nAll good."))
    async with _client() as c:
        h, connection_id = await _connected(c, fake)
        zap = (
            await c.post("/ingest-connectors", headers=h, json={"name": "Zap", "source": "zapier"})
        ).json()
        delivered = await c.post(
            "/api/v1/ingest",
            headers={"Authorization": f"Bearer {zap['raw']}"},
            json={
                "kind": "note",
                "external_ref": f"plaud:{int(T0.timestamp())}",
                "title": "Standup",
                "text": "From the zap.",
                "note_kind": "voice",
            },
        )
        assert delivered.status_code == 200, delivered.text
        note_id = delivered.json()["target_id"]

        made = await c.post(
            "/ingest-connectors/pull",
            headers=h,
            json={
                "name": "Recorder",
                "adapter": "plaud",
                "mcp_connection_id": connection_id,
                "takes_over_connector_id": zap["id"],
            },
        )
        assert made.status_code == 200, made.text
        assert made.json()["takes_over_connector_id"] == zap["id"]
        assert await worker.run_once() >= 1

        [listed] = [
            x
            for x in (await c.get("/ingest-connectors", headers=h)).json()
            if x["id"] == made.json()["id"]
        ]
        assert listed["last_sync_outcome"] == "ok", listed["last_sync_error"]
        assert listed["last_sync_counts"]["adopted"] == 1
        assert listed["last_sync_counts"]["created"] == 0
        assert listed["takeover"] == {"adopted": 1, "not_adopted": 0, "leftovers": []}
        # The next run's counters move on; where the takeover stands does not.
        assert (await c.post(f"/ingest-connectors/{listed['id']}/sync", headers=h)).is_success
        assert await worker.run_once() >= 1
        [again] = [
            x
            for x in (await c.get("/ingest-connectors", headers=h)).json()
            if x["id"] == listed["id"]
        ]
        assert again["last_sync_counts"].get("adopted", 0) == 0
        assert again["takeover"] == {"adopted": 1, "not_adopted": 0, "leftovers": []}
        found = (await c.get("/notes", headers=h, params={"kind": "voice"})).json()["items"]
        assert [n["id"] for n in found if n["title"] == "Standup"] == [note_id]


async def test_takeover_of_a_connector_that_is_not_ones_live_push_is_refused(
    fake: FakeMcpSourceServer,
) -> None:
    async with _client() as c:
        h, connection_id = await _connected(c, fake)
        other, _ = await _connected(c, fake)
        theirs = (
            await c.post("/ingest-connectors", headers=other, json={"name": "Z", "source": "z"})
        ).json()
        mine = (
            await c.post("/ingest-connectors", headers=h, json={"name": "Z", "source": "z"})
        ).json()
        pull = (
            await c.post(
                "/ingest-connectors/pull",
                headers=h,
                json={"name": "P", "adapter": "plaud", "mcp_connection_id": connection_id},
            )
        ).json()
        revoked = await c.post(f"/ingest-connectors/{mine['id']}/revoke", headers=h)
        assert revoked.status_code == 200
        for target in (theirs["id"], pull["id"], mine["id"]):
            r = await c.post(
                "/ingest-connectors/pull",
                headers=h,
                json={
                    "name": "X",
                    "adapter": "plaud",
                    "mcp_connection_id": connection_id,
                    "takes_over_connector_id": target,
                },
            )
            assert r.status_code == 422, r.text
            assert r.json()["code"] == "ingest_connector.takeover_invalid"


async def test_a_push_connector_has_one_live_taker(fake: FakeMcpSourceServer) -> None:
    """Two live pull connectors replacing one zap would each bind its notes;
    the second is refused with the first one's name, and once the first is
    revoked the slot is free again."""
    async with _client() as c:
        h, connection_id = await _connected(c, fake)
        zap = (
            await c.post("/ingest-connectors", headers=h, json={"name": "Zap", "source": "zapier"})
        ).json()
        body = {
            "adapter": "plaud",
            "mcp_connection_id": connection_id,
            "takes_over_connector_id": zap["id"],
        }
        first = await c.post("/ingest-connectors/pull", headers=h, json={**body, "name": "One"})
        assert first.status_code == 200, first.text
        second = await c.post("/ingest-connectors/pull", headers=h, json={**body, "name": "Two"})
        assert second.status_code == 409, second.text
        assert second.json()["code"] == "ingest_connector.takeover_taken"
        assert "One" in second.json()["detail"]
        revoked = await c.post(f"/ingest-connectors/{first.json()['id']}/revoke", headers=h)
        assert revoked.status_code == 200
        third = await c.post("/ingest-connectors/pull", headers=h, json={**body, "name": "Three"})
        assert third.status_code == 200, third.text


async def test_the_notes_a_takeover_left_are_listed_until_dealt_with(
    fake: FakeMcpSourceServer,
) -> None:
    """A zap delivery no recording fits is listed by note under the takeover,
    so the person can merge or delete it; once deleted it no longer counts."""
    fake.add(FakeRecording("r1", "Standup", T0, 90_000, summary="## Summary\n\nAll good."))
    async with _client() as c:
        h, connection_id = await _connected(c, fake)
        zap = (
            await c.post("/ingest-connectors", headers=h, json={"name": "Zap", "source": "zapier"})
        ).json()
        zap_h = {"Authorization": f"Bearer {zap['raw']}"}
        gone_at = int((T0 - datetime.timedelta(days=30)).timestamp())
        for ref, title in ((int(T0.timestamp()), "Standup"), (gone_at, "Deleted at the source")):
            r = await c.post(
                "/api/v1/ingest",
                headers=zap_h,
                json={
                    "kind": "note",
                    "external_ref": f"plaud:{ref}",
                    "title": title,
                    "text": "From the zap.",
                    "note_kind": "voice",
                },
            )
            assert r.status_code == 200, r.text
        left_id = r.json()["target_id"]
        made = await c.post(
            "/ingest-connectors/pull",
            headers=h,
            json={
                "name": "Recorder",
                "adapter": "plaud",
                "mcp_connection_id": connection_id,
                "takes_over_connector_id": zap["id"],
            },
        )
        assert made.status_code == 200, made.text
        assert await worker.run_once() >= 1

        async def takeover() -> dict:
            [row] = [
                x
                for x in (await c.get("/ingest-connectors", headers=h)).json()
                if x["id"] == made.json()["id"]
            ]
            return row["takeover"]

        assert await takeover() == {
            "adopted": 1,
            "not_adopted": 1,
            "leftovers": [
                {
                    "note_id": left_id,
                    "title": "Deleted at the source",
                    "external_ref": f"plaud:{gone_at}",
                }
            ],
        }
        note = (await c.get(f"/notes/{left_id}", headers=h)).json()
        deleted = await c.post(
            f"/notes/{left_id}/delete", headers=h, json={"expected_version": note["version"]}
        )
        assert deleted.status_code == 200, deleted.text
        assert await takeover() == {"adopted": 1, "not_adopted": 0, "leftovers": []}


async def test_a_revoked_connector_is_deleted_over_http(fake: FakeMcpSourceServer) -> None:
    async with _client() as c:
        h, _connection_id = await _connected(c, fake)
        zap = (
            await c.post("/ingest-connectors", headers=h, json={"name": "Zap", "source": "zapier"})
        ).json()
        live = await c.delete(f"/ingest-connectors/{zap['id']}", headers=h)
        assert live.status_code == 409, live.text
        assert live.json()["code"] == "ingest_connector.not_revoked"
        assert (await c.post(f"/ingest-connectors/{zap['id']}/revoke", headers=h)).is_success
        gone = await c.delete(f"/ingest-connectors/{zap['id']}", headers=h)
        assert gone.status_code == 204, gone.text
        listed = (await c.get("/ingest-connectors", headers=h)).json()
        assert zap["id"] not in [x["id"] for x in listed]
        again = await c.delete(f"/ingest-connectors/{zap['id']}", headers=h)
        assert again.status_code == 404
