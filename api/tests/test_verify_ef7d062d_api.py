"""Independent verification of task ef7d062d (docs/adr/0106): the connector
tombstone over HTTP, beyond the delivering connector itself.

These measure what ADR-0106 point 5 does and does not promise. Both are
observations, recorded as tests of the behaviour seen on 6e7f9c0e: the ADR
promises the tombstone for "the same reference" of the same connector and
for a takeover, and says nothing about another push connector or about a
connector deleted and created again.
"""

from __future__ import annotations

from test_ingest_api import _client, _connector, _key, _person  # type: ignore[import-not-found]


async def _erase_one(c, h, raw) -> dict[str, str]:  # type: ignore[no-untyped-def]
    body = {"kind": "note", "external_ref": "rec-77", "title": "Call", "text": "said once"}
    first = (await c.post("/api/v1/ingest", headers=_key(raw), json=body)).json()
    erased = await c.post(f"/notes/{first['target_id']}/erase", headers=h, json={})
    assert erased.status_code == 200, erased.text
    return body


async def test_e1_another_push_connector_delivering_the_same_reference_recreates_the_note() -> None:
    """Observed on 6e7f9c0e: a second connector of the same workspace (e.g.
    a second Zapier zap for the same Plaud account) delivering the same
    external reference creates the erased note again. Tombstones are per
    connector."""
    async with _client() as c:
        h = await _person(c)
        raw1 = (await _connector(c, h))["raw"]
        body = await _erase_one(c, h, raw1)
        raw2 = (await _connector(c, h, name="second zap"))["raw"]
        r = await c.post("/api/v1/ingest", headers=_key(raw2), json=body)
        assert r.status_code == 200, r.text
        assert r.json()["outcome"] == "created"


async def test_e2_deleting_the_connector_takes_its_tombstones() -> None:
    """Observed on 6e7f9c0e: ``ingest_items.connector_id`` cascades, so a
    person who revokes and deletes the connector and creates a new one gets
    the erased recording back at the next replay."""
    async with _client() as c:
        h = await _person(c)
        made = await _connector(c, h)
        body = await _erase_one(c, h, made["raw"])
        revoked = await c.post(f"/ingest-connectors/{made['id']}/revoke", headers=h)
        assert revoked.status_code == 200
        assert (await c.delete(f"/ingest-connectors/{made['id']}", headers=h)).status_code == 204
        raw2 = (await _connector(c, h))["raw"]
        r = await c.post("/api/v1/ingest", headers=_key(raw2), json=body)
        assert r.json()["outcome"] == "created"
