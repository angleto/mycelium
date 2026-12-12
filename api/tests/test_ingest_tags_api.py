"""Tags an inbound connector puts on what it creates (docs/adr/0092).

A connector carries ``default`` generic tags (every item) and ``unplaced`` ones
(added when the delivery named no project); a delivery may name generic tags
of its own. All of them land when the item is created and never again.
"""

from __future__ import annotations

import uuid
from typing import Any

from httpx import AsyncClient
from tests_helpers import StepUpTransport

from mycelium_api.main import app


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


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


async def _tag(c: AsyncClient, h: dict[str, str], name: str) -> str:
    r = await c.post("/tags", headers=h, json={"kind": "generic", "name": name})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _project(c: AsyncClient, h: dict[str, str]) -> dict[str, Any]:
    r = await c.post("/projects", headers=h, json={"name": f"P{uuid.uuid4().hex[:6]}"})
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _connector(c: AsyncClient, h: dict[str, str], **body: object) -> dict[str, Any]:
    r = await c.post(
        "/ingest-connectors",
        headers=h,
        json={"name": "Plaud via Zapier", "source": "zapier", **body},
    )
    assert r.status_code == 200, r.text
    return dict(r.json())


def _key(raw: object) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


async def _generic_names(c: AsyncClient, h: dict[str, str], path: str) -> set[str]:
    r = await c.get(path, headers=h)
    assert r.status_code == 200, r.text
    return {t["name"] for t in r.json()["tags"] if t["kind"] == "generic"}


async def test_default_unplaced_and_named_tags_land_on_a_note() -> None:
    async with _client() as c:
        h = await _person(c)
        plaud = await _tag(c, h, "plaud")
        inbox = await _tag(c, h, "inbox")
        await _tag(c, h, "call")
        made = await _connector(c, h, default_tag_ids=[plaud], unplaced_tag_ids=[inbox])
        assert made["default_tag_ids"] == [plaud]
        assert made["unplaced_tag_ids"] == [inbox]

        r = await c.post(
            "/api/v1/ingest",
            headers=_key(made["raw"]),
            json={"kind": "note", "external_ref": "rec-1", "text": "t", "tags": ["call"]},
        )
        assert r.status_code == 200, r.text
        names = await _generic_names(c, h, f"/notes/{r.json()['target_id']}")
        assert names == {"plaud", "inbox", "call"}


async def test_a_delivery_that_names_a_project_is_not_unplaced() -> None:
    async with _client() as c:
        h = await _person(c)
        plaud = await _tag(c, h, "plaud")
        inbox = await _tag(c, h, "inbox")
        project = await _project(c, h)
        made = await _connector(c, h, default_tag_ids=[plaud], unplaced_tag_ids=[inbox])
        r = await c.post(
            "/api/v1/ingest",
            headers=_key(made["raw"]),
            json={
                "kind": "note",
                "external_ref": "rec-1",
                "text": "t",
                "project_tag_id": project["id"],
            },
        )
        assert r.status_code == 200, r.text
        assert await _generic_names(c, h, f"/notes/{r.json()['target_id']}") == {"plaud"}


async def test_the_connectors_default_project_still_counts_as_unplaced() -> None:
    # "Unplaced" is about what the delivery said, not where the item ended:
    # the fallback project is exactly where an item nobody placed waits.
    async with _client() as c:
        h = await _person(c)
        inbox = await _tag(c, h, "inbox")
        project = await _project(c, h)
        made = await _connector(
            c, h, default_project_tag_id=project["id"], unplaced_tag_ids=[inbox]
        )
        r = await c.post(
            "/api/v1/ingest",
            headers=_key(made["raw"]),
            json={"kind": "note", "external_ref": "rec-1", "text": "t"},
        )
        assert r.json()["project_tag_id"] == project["id"]
        assert await _generic_names(c, h, f"/notes/{r.json()['target_id']}") == {"inbox"}


async def test_tags_are_applied_at_creation_only() -> None:
    async with _client() as c:
        h = await _person(c)
        inbox = await _tag(c, h, "inbox")
        await _tag(c, h, "call")
        await _tag(c, h, "meeting")
        made = await _connector(c, h, unplaced_tag_ids=[inbox])
        key = _key(made["raw"])
        body = {"kind": "note", "external_ref": "rec-1", "text": "v1", "tags": ["call"]}
        first = (await c.post("/api/v1/ingest", headers=key, json=body)).json()
        note = f"/notes/{first['target_id']}"

        # A person triages it: inbox comes off.
        r = await c.delete(f"{note}/tags/{inbox}", headers=h)
        assert r.status_code == 204, r.text

        # Adding a tag alone is not a change: the first answer is replayed.
        same = await c.post("/api/v1/ingest", headers=key, json={**body, "tags": ["meeting"]})
        assert same.json()["outcome"] == "unchanged"
        # A changed payload reaches the note, and still adds and removes no tag.
        changed = await c.post(
            "/api/v1/ingest", headers=key, json={**body, "text": "v2", "tags": ["meeting"]}
        )
        assert changed.json()["outcome"] in {"updated", "kept_local_edits"}
        assert await _generic_names(c, h, note) == {"call"}


async def test_an_unknown_tag_name_is_refused_and_creates_nothing() -> None:
    async with _client() as c:
        h = await _person(c)
        project = await _project(c, h)
        made = await _connector(c, h)
        key = _key(made["raw"])
        body = {"kind": "note", "external_ref": "rec-1", "text": "t"}
        for name in ("cal", project["name"]):
            # A typo, and a project's name: neither is a generic tag.
            r = await c.post("/api/v1/ingest", headers=key, json={**body, "tags": [name]})
            assert r.status_code == 422, r.text
            assert r.json()["code"] == "ingest.tag_unknown"
            assert name in r.json()["detail"]
        # The refused deliveries claimed nothing: the reference is still new.
        ok = await c.post("/api/v1/ingest", headers=key, json=body)
        assert ok.json()["outcome"] == "created"
        tags = (await c.get("/tags", headers=h, params={"kind": "generic"})).json()
        assert "cal" not in {t["name"] for t in tags}


async def test_a_task_gets_the_tags_too() -> None:
    async with _client() as c:
        h = await _person(c)
        plaud = await _tag(c, h, "plaud")
        await _tag(c, h, "call")
        made = await _connector(c, h, accepted_kinds=["task"], default_tag_ids=[plaud])
        r = await c.post(
            "/api/v1/ingest",
            headers=_key(made["raw"]),
            json={"kind": "task", "external_ref": "t-1", "title": "Call back", "tags": ["call"]},
        )
        assert r.status_code == 200, r.text
        assert await _generic_names(c, h, f"/tasks/{r.json()['target_id']}") == {"plaud", "call"}


async def test_a_connector_takes_only_generic_tags_of_its_workspace() -> None:
    async with _client() as c:
        h = await _person(c)
        other = await _person(c)
        project = await _project(c, h)
        foreign = await _tag(c, other, "inbox")
        for bad in (project["id"], foreign, str(uuid.uuid4())):
            r = await c.post(
                "/ingest-connectors",
                headers=h,
                json={"name": "n", "source": "s", "unplaced_tag_ids": [bad]},
            )
            assert r.status_code == 422, r.text
            assert r.json()["code"] == "ingest_connector.tag_not_generic"
        assert (await c.get("/ingest-connectors", headers=h)).json() == []


async def test_patch_replaces_a_list_and_leaves_the_other() -> None:
    async with _client() as c:
        h = await _person(c)
        plaud = await _tag(c, h, "plaud")
        inbox = await _tag(c, h, "inbox")
        voice = await _tag(c, h, "voice")
        made = await _connector(c, h, default_tag_ids=[plaud], unplaced_tag_ids=[inbox])
        url = f"/ingest-connectors/{made['id']}"

        r = await c.patch(
            url,
            headers=h,
            json={"expected_version": made["version"], "default_tag_ids": [voice, plaud]},
        )
        assert r.status_code == 200, r.text
        # Ordered by name, and the list not named is left alone.
        assert r.json()["default_tag_ids"] == [plaud, voice]
        assert r.json()["unplaced_tag_ids"] == [inbox]

        r = await c.patch(
            url, headers=h, json={"expected_version": r.json()["version"], "unplaced_tag_ids": []}
        )
        assert r.json()["unplaced_tag_ids"] == []
        assert r.json()["default_tag_ids"] == [plaud, voice]

        bad = await c.patch(
            url,
            headers=h,
            json={"expected_version": r.json()["version"], "default_tag_ids": [str(uuid.uuid4())]},
        )
        assert bad.status_code == 422
        listed = (await c.get("/ingest-connectors", headers=h)).json()
        assert listed[0]["default_tag_ids"] == [plaud, voice]
