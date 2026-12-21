"""Two requests of one worker do not wait on each other (task 06283377,
docs/adr/0115).

Every write names its worker, and the database is told it once per
transaction (``agent_workers.declare``). Until 2026-12-09 that declaration
stamped ``last_seen_at`` with an UPDATE of the worker's row inside the
caller's transaction, and the row stayed locked until it ended: a streamed
upload that runs for minutes held every other write of the same worker,
whatever it touched, for as long. Measured over REST on 2.6 at 455e2420: the
second write waited for the whole upload.
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import AsyncIterator, Iterator

import pytest
from _fake_attachment_store import FakeAttachmentStore
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.attachment_store import set_attachment_store_override

WORKER_HEADER = "X-Mycelium-Worker"
_AUDIO = b"ID3\x04\x00" + b"\xff\xfb\x90\x00" * 40_000
#: How long the upload waits for the write made beside it before it gives up
#: and ends. Only a write held by the upload takes that long.
_GIVE_UP_SECONDS = 30.0


@pytest.fixture
def _streaming_store() -> Iterator[FakeAttachmentStore]:
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


async def _owner(c: AsyncClient) -> dict[str, str]:
    su = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "WORKER-CONCURRENT",
            },
        )
    ).json()
    return {
        "Authorization": f"Bearer {su['token']}",
        "X-Workspace-Id": su["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _agent_with_worker(c: AsyncClient, owner: dict[str, str]) -> dict[str, str]:
    r = await c.post("/agent-tokens", headers=owner, json={"name": "agent", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    raw = r.json()["raw"]
    agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": owner["X-Workspace-Id"]}
    r = await c.post("/tasks/workers", headers=agent, json={"label": "w"})
    assert r.status_code == 200, r.text
    return {**agent, WORKER_HEADER: str(r.json()["id"])}


async def test_a_long_upload_does_not_hold_the_workers_other_writes(
    _streaming_store: FakeAttachmentStore,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        agent = await _agent_with_worker(c, owner)
        r = await c.post("/notes", headers=owner, json={"kind": "text", "title": "N", "text": "N"})
        assert r.status_code == 200, r.text
        note_id = r.json()["id"]
        streaming, written = asyncio.Event(), asyncio.Event()
        beside: list[bool] = []

        async def slow_body() -> AsyncIterator[bytes]:
            yield _AUDIO[:1000]
            streaming.set()
            with contextlib.suppress(TimeoutError):
                await asyncio.wait_for(written.wait(), _GIVE_UP_SECONDS)
            beside.append(written.is_set())
            yield _AUDIO[1000:]

        async def upload() -> int:
            r = await c.post(
                "/attachments/stream",
                params={"filename": "a.mp3", "note_id": note_id},
                headers={**agent, "Content-Type": "audio/mpeg"},
                content=slow_body(),
            )
            assert r.status_code == 201, r.text
            return r.status_code

        async def second_write() -> None:
            await streaming.wait()
            r = await c.post("/tasks", headers=agent, json={"title": "beside the upload"})
            assert r.status_code == 200, r.text
            written.set()

        await asyncio.gather(upload(), second_write())
    # The order of the two, not a time: a limit of 1 s was passed by a loaded
    # machine (2.57 s on 2026-12-19) with nothing held.
    assert beside == [True], "the worker's second write waited for its upload to end"
