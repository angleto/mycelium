"""Independent verification of task 774fed68, round 2 (attack d): an
archived original, over REST.

Each test is an attack on a claim of dd00843c. A green test is a claim that
held under the attack; a red one is a defect.
"""

from __future__ import annotations

import uuid

from httpx import ASGITransport, AsyncClient
from test_transition_refusal_payload import (  # type: ignore[import-not-found]
    _closing_workflow,
    _into_verify,
)
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    _owner,
    _task,
)
from test_verify_774fed68_attacks import _dup, _state_of  # type: ignore[import-not-found]

from mycelium_api.main import app


async def _archive(c: AsyncClient, h: dict[str, str], tid: str, on: bool = True) -> None:
    v = (await c.get(f"/tasks/{tid}", headers=h)).json()["version"]
    r = await c.post(
        f"/tasks/{tid}/{'archive' if on else 'unarchive'}",
        headers=h,
        json={"expected_version": v},
    )
    assert r.status_code == 200, r.text


async def test_r2_archived_original_refused_over_rest_then_valid_unarchived() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        original, tid = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        await _archive(c, owner, original)
        r = await _dup(c, owner, states, tid, original)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "duplicate_of_archived"
        assert r.json()["params"]["from_state"] == "verify"
        assert await _state_of(c, owner, tid) == states["verify"]["id"]
        await _archive(c, owner, original, on=False)
        r = await _dup(c, owner, states, tid, original)
        assert r.status_code == 200, r.text


async def test_r2_archiving_the_original_after_the_duplicate_was_recorded() -> None:
    """What happens to an already-closed duplicate when its original is
    archived afterwards: the archive is allowed and the duplicate stays closed
    as it was (the evidence is checked at the move, not continuously). Recorded
    as observed behaviour; reopen and re-close it to see the check bite."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        original, tid = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        assert (await _dup(c, owner, states, tid, original)).status_code == 200
        await _archive(c, owner, original)
        assert await _state_of(c, owner, tid) == states["duplicated"]["id"]
        got = (await c.get(f"/tasks/{tid}", headers=owner)).json()
        assert got["state_id"] == states["duplicated"]["id"]


async def test_r2_archived_original_of_another_workspace_is_absent_and_leaks_nothing() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        other = await _owner(c)
        states = await _closing_workflow(c, owner)
        tid = await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        secret = "SECRET-ARCHIVED-" + uuid.uuid4().hex[:8]
        r = await c.post("/tasks", headers=other, json={"title": secret})
        assert r.status_code in (200, 201), r.text
        foreign = r.json()["id"]
        await _archive(c, other, foreign)
        r = await _dup(c, owner, states, tid, foreign)
        assert r.status_code == 400, r.text
        # Not "archived": that would tell the caller the id exists elsewhere.
        assert r.json()["params"]["reason"] == "duplicate_of_not_found"
        assert secret not in r.text
        assert await _state_of(c, owner, tid) == states["verify"]["id"]


async def test_r2_archived_and_deleted_original_is_absent_not_archived() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _closing_workflow(c, owner)
        gone, tid = await _task(c, owner), await _task(c, owner)
        await _into_verify(c, owner, states, tid)
        await _archive(c, owner, gone)
        v = (await c.get(f"/tasks/{gone}", headers=owner)).json()["version"]
        r = await c.post(f"/tasks/{gone}/delete", headers=owner, json={"expected_version": v})
        assert r.status_code == 200, r.text
        r = await _dup(c, owner, states, tid, gone)
        assert r.status_code == 400, r.text
        assert r.json()["params"]["reason"] == "duplicate_of_not_found"
