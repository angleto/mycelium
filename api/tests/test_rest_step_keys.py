"""An executor's step key on the REST surface and through the CLI (task
3aa8edfe, ``mycelium_api.step_keys``, docs/executor-contract.md), against the
real app and a real Postgres.

The rule is core's ``claim_step``, the one MCP applies (``test_step_keys``);
what is asserted here is that REST reaches it for every route and keeps the
endpoint's answer in the write's transaction: one effect per key counted in
the database, the first answer to a repeat, 422 for another request under
the key, ``task.lease.fence_stale`` for a worker that lost the task, and a
refusal where a key cannot be taken rather than a key silently ignored.

Observed failing on 2026-12-16, each mutant applied to the code and then
restored:

- the route class returning FastAPI's own handler (the header reaches no
  claim, the surface as it was before this change): 8 of the 12 red, the
  effect tests with two effects or a second answer and the refusal test
  answered 200;
- the claim taken out of ``deps._tenant_scope``: 8 red, the lost worker's
  repeat included (the wrapper's "no session claimed" guard);
- ``claim_create`` taking a step key as a client's key: the create test red
  (two rows for one call);
- a failure while keeping the answer swallowed instead of raised: the
  atomicity test red (the comment stayed, with no kept answer);
- the notes router built without the route class: the create test and the
  structural route test red;
- one session dependency left unmarked: the marking test red;
- ``refuse_pending_step`` taken out of the capability branch: the
  capability test red (500, the upload reached a write no session claimed);
- a multipart body digested by its bytes: the buffered upload test red (the
  retry's new boundary read as another request);
- ``step_answer`` not comparing the body: the streamed upload test and the
  other-request test red (another body answered as the first);
- ``record_step`` not keeping the body's digest: every repeat test red (an
  identical repeat refused as another request).
"""

from __future__ import annotations

import asyncio
import contextlib
import inspect
import json
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any
from urllib.parse import urlsplit

import httpx
import pytest
from _fake_attachment_store import FakeAttachmentStore
from fastapi.routing import APIRoute
from httpx import ASGITransport, AsyncClient
from sqlalchemy import func, select
from test_lease_lost_surfaces import (  # type: ignore[import-not-found]
    FENCE_HEADER,
    _lose,
    _setup,
    _take,
    _worker,
)
from test_verification_record_surfaces import (  # type: ignore[import-not-found]
    SHA,
    _Bridge,
    _cli_token,
    _into_station,
    _owner,
    _station_workflow,
    _task,
)
from tests_helpers import as_agent
from typer.testing import CliRunner

from mycelium_api import deps, step_keys
from mycelium_api.main import app
from mycelium_cli import main as cli_main
from mycelium_cli.cmds import _common
from mycelium_cli.cmds import tasks as tasks_cmd
from mycelium_cli.http import WORKER_HEADER, Client, CLIError
from mycelium_core.attachment_store import set_attachment_store_override
from mycelium_core.config import get_settings
from mycelium_core.db import get_engine, tenant_session
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.api_idempotency import ApiIdempotency
from mycelium_core.models.attachment import Attachment
from mycelium_core.models.note import Note
from mycelium_core.services import idempotency
from mycelium_core.storable import StorableStream, storable_stream
from mycelium_mcp import server as mcp_server
from mycelium_mcp.server import add_comment

KEY = step_keys.STEP_KEY_HEADER


def _key(tid: str, step: str, call: int = 0, round_: int = 0) -> str:
    return f"task:{tid}:round:{round_}:step:{step}:call:{call}"


async def _count(org: str, user: str, model: type, *where: Any) -> int:
    async with tenant_session(org, user) as s:
        stmt = select(func.count()).select_from(model).where(*where)
        return int((await s.execute(stmt)).scalar_one())


async def _executor(c: AsyncClient) -> tuple[dict[str, str], dict[str, str], str, str, str]:
    """(owner headers, the executor's headers naming its worker, task, org,
    user): an agent token, a worker of its own, the task taken."""
    owner, raw, tid, user = await _setup(c)
    org = owner["X-Workspace-Id"]
    agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
    w = await _worker(c, agent, "exec")
    await _take(c, agent, tid, w)
    return owner, {**agent, WORKER_HEADER: w}, tid, org, user


async def test_a_repeated_write_applies_once_and_answers_the_first_answer() -> None:
    """Idempotency.sym, ``ISTEP_KEEPS`` for ``IAPPLY`` and ``IREPLAY``. Seen failing on
    2026-12-16 with the route class returning FastAPI's own handler."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "report")}
        first = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "step done"})
        again = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "step done"})
        assert first.status_code == 200, first.text
        assert (again.status_code, again.json()) == (first.status_code, first.json())
        assert again.headers["content-type"] == first.headers["content-type"]
        n = await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid))
        assert n == 1
        rows = await _count(org, user, ApiIdempotency, ApiIdempotency.task_id == uuid.UUID(tid))
        assert rows == 1


async def test_another_request_under_the_key_is_refused_and_another_call_applies() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "report")}
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "one"})
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "two"})
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "idempotency.body_mismatch"
        h2 = {**ex, KEY: _key(tid, "report", call=1)}
        r = await c.post(f"/tasks/{tid}/comments", headers=h2, json={"body": "two"})
        assert r.status_code == 200, r.text
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 2


async def test_a_repeated_update_is_answered_not_refused_by_its_version() -> None:
    """An update carries the version it read: repeated without a key it is
    a 409; repeated with its step key it is the first answer
    (Idempotency.sym, ``ISTEP_KEEPS`` for ``IREPLAY``). Seen failing on
    2026-12-16 with the route class returning FastAPI's own handler."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, _org, _user = await _executor(c)
        task = (await c.get(f"/tasks/{tid}", headers=ex)).json()
        assert task["check_round"] == 0
        body = {"title": "renamed", "expected_version": task["version"]}
        h = {**ex, KEY: _key(tid, "rename")}
        first = await c.patch(f"/tasks/{tid}", headers=h, json=body)
        assert first.status_code == 200, first.text
        again = await c.patch(f"/tasks/{tid}", headers=h, json=body)
        assert again.status_code == 200, again.text
        assert again.json()["version"] == first.json()["version"]
        bare = await c.patch(f"/tasks/{tid}", headers=ex, json=body)
        assert bare.status_code == 409, bare.text
        now = (await c.get(f"/tasks/{tid}", headers=ex)).json()
        assert now["version"] == first.json()["version"]


async def test_a_create_that_takes_a_clients_key_keeps_one_row_for_a_step_key() -> None:
    """``POST /notes`` declares the header for a client's key; a step key
    there is the step's claim alone, not a second, round-less create claim."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        title = f"findings {uuid.uuid4().hex[:6]}"
        h = {**ex, KEY: _key(tid, "note")}
        first = await c.post("/notes", headers=h, json={"kind": "text", "title": title})
        again = await c.post("/notes", headers=h, json={"kind": "text", "title": title})
        assert first.status_code in (200, 201), first.text
        assert again.json()["id"] == first.json()["id"]
        assert await _count(org, user, Note, Note.title == title) == 1
        claims = await _count(
            org, user, ApiIdempotency, ApiIdempotency.idempotency_key.like("task:%")
        )
        assert claims == 1


async def test_a_repeat_by_a_worker_that_lost_the_task_is_refused_not_answered() -> None:
    """Idempotency.sym, ``LOST_KEYED_REFUSED``. Seen failing on 2026-12-16
    with the call of ``task_write_refuse_lost`` taken out of ``claim_step``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "report")}
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "done"})
        assert r.status_code == 200, r.text
        await _lose(org, user, tid)
        agent = {k: v for k, v in ex.items() if k != WORKER_HEADER}
        other = await _worker(c, agent, "other")
        await _take(c, agent, tid, other)
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "done"})
        assert r.status_code == 409, r.text
        assert r.json()["code"] == "task.lease.fence_stale"
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 1
        del owner


async def test_a_keyed_write_with_the_fence_of_an_ended_possession_is_refused() -> None:
    """Idempotency.sym, ``STALE_FENCE_KEYED_REFUSED``: the worker loses the
    task and takes it again; a repeat presenting the first possession's
    fence in ``X-Mycelium-Lease-Fence`` is refused, not answered, and the
    live fence is answered the first answer. Seen failing on 2026-12-16
    with the call of ``task_write_refuse_lost`` taken out of
    ``claim_step`` (the stale fence was answered the stored answer)."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        agent = {k: v for k, v in ex.items() if k != WORKER_HEADER}
        w = ex[WORKER_HEADER]
        h = {**ex, KEY: _key(tid, "report")}
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "done"})
        assert r.status_code == 200, r.text
        first = (await c.get(f"/tasks/{tid}/leases", headers=agent)).json()[0]["fence"]
        await _lose(org, user, tid)
        now = (await _take(c, agent, tid, w))["fence"]
        assert now > first
        stale = {**h, FENCE_HEADER: str(first)}
        r = await c.post(f"/tasks/{tid}/comments", headers=stale, json={"body": "done"})
        assert (r.status_code, r.json()["code"]) == (409, "task.lease.fence_stale")
        live = {**h, FENCE_HEADER: str(now)}
        r = await c.post(f"/tasks/{tid}/comments", headers=live, json={"body": "done"})
        assert r.status_code == 200, r.text
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 1


async def test_the_kept_answer_and_the_effect_commit_together(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The measurement the route class rests on: the workspace session is
    still open when the wrapper keeps the response. A failure while keeping
    it takes the effect and the claim with it, so a repeat applies anew:
    the atomic step Idempotency.sym's ``ISTEP_KEEPS`` assumes. Seen failing
    on 2026-12-16 with the failure swallowed instead of raised."""
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "report")}
        real = idempotency.record_step

        async def broken(*_a: Any, **_k: Any) -> None:
            raise RuntimeError("disk full")

        monkeypatch.setattr(step_keys.idempotency, "record_step", broken)
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "done"})
        assert r.status_code == 500
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 0
        rows = await _count(org, user, ApiIdempotency, ApiIdempotency.task_id == uuid.UUID(tid))
        assert rows == 0
        monkeypatch.setattr(step_keys.idempotency, "record_step", real)
        r = await c.post(f"/tasks/{tid}/comments", headers=h, json={"body": "done"})
        assert r.status_code == 200, r.text
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 1


async def test_a_key_is_one_call_across_surfaces() -> None:
    """The same key sent first over MCP and then over REST is another
    request under the key (422), not a second effect."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": org}
        w = await _worker(c, agent, "exec")
        await _take(c, agent, tid, w)
        key = _key(tid, "report")
        async with as_agent(raw):
            await add_comment(
                token="", org_id="", task_id=tid, body="done", idempotency_key=key, worker_id=w
            )
        r = await c.post(
            f"/tasks/{tid}/comments",
            headers={**agent, WORKER_HEADER: w, KEY: key},
            json={"body": "done"},
        )
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "idempotency.body_mismatch"
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 1


async def test_a_key_is_refused_where_it_cannot_be_taken() -> None:
    """A read, a route outside a workspace session, and a free-form key on
    a write that declares no client key: each refused, none ignored."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        r = await c.get(f"/tasks/{tid}", headers={**ex, KEY: _key(tid, "read")})
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.step_key_not_taken")
        r = await c.post(
            "/auth/login",
            headers={KEY: _key(tid, "login")},
            json={"email": "nobody@example.test", "password": "x"},
        )
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.step_key_not_taken")
        r = await c.patch(
            f"/tasks/{tid}",
            headers={**ex, KEY: "free-form"},
            json={"title": "x", "expected_version": 1},
        )
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.key_not_step")
        # The comments route declares the header for a client's create key.
        r = await c.post(
            f"/tasks/{tid}/comments", headers={**ex, KEY: "free-form"}, json={"body": "kept"}
        )
        assert r.status_code == 200, r.text
        r = await c.post(
            f"/tasks/{tid}/comments", headers={**ex, KEY: "task:zz:round:0"}, json={"body": "x"}
        )
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.step_key_invalid")
        assert await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid)) == 1


@pytest.fixture
def _streaming_store() -> Iterator[FakeAttachmentStore]:
    """A store that streams, so ``POST /attachments/stream`` runs as on s3."""
    fake = FakeAttachmentStore()
    set_attachment_store_override(lambda: fake)
    try:
        yield fake
    finally:
        set_attachment_store_override(None)


def _bulk(fill: bytes) -> bytes:
    """An upload larger than any inline write, so it can only be keyed while
    it streams: the bound the surface refused a step key above before."""
    data = b"ID3\x04\x00" + fill * (get_settings().note_patch_max_bytes // len(fill) + 1)
    assert len(data) > get_settings().note_patch_max_bytes
    return data


async def _chunked(data: bytes, size: int = 64 * 1024) -> AsyncIterator[bytes]:
    """The body sent with no ``Content-Length``, as a streaming client does."""
    for i in range(0, len(data), size):
        yield data[i : i + size]


async def test_a_repeated_streamed_upload_applies_once_and_answers_the_first_attachment(
    _streaming_store: FakeAttachmentStore,
) -> None:
    """A retried upload larger than any inline body, the first time with a
    ``Content-Length`` and the repeat chunked, is one attachment and one
    stored object, answered with the first attachment; the same key with
    other bytes is another request. Idempotency.sym, ``ISTEP_KEEPS`` for
    ``IAPPLY`` and ``IREPLAY``. Seen failing on 2026-12-16 against the
    surface that refused a body over ``note_patch_max_bytes`` with a key:
    422 ``idempotency.step_key_bulk_body`` on the first upload."""
    data = _bulk(b"\xff\xfb\x90\x00")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "archive"), "Content-Type": "audio/mpeg"}
        url = f"/attachments/stream?filename=rec.mp3&task_id={tid}"
        first = await c.post(url, headers=h, content=data)
        assert first.status_code == 201, first.text
        again = await c.post(url, headers=h, content=_chunked(data))
        assert (again.status_code, again.json()) == (201, first.json())
        other = await c.post(url, headers=h, content=_chunked(data[:-1] + b"\x01"))
        assert (other.status_code, other.json()["code"]) == (422, "idempotency.body_mismatch")
        n = await _count(org, user, Attachment, Attachment.task_id == uuid.UUID(tid))
        assert n == 1
        assert [v[0] for v in _streaming_store.objects.values()] == [data]


async def test_a_repeated_buffered_upload_applies_once() -> None:
    """The multipart route, on the database store: the same rule for a
    body FastAPI parses before the endpoint. Seen failing on 2026-12-16 as
    the streamed test: 422 ``idempotency.step_key_bulk_body``."""
    data = _bulk(b"%PDF")
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "attach")}
        files = {"file": ("a.pdf", data, "application/pdf")}
        first = await c.post(f"/tasks/{tid}/attachments", headers=h, files=files)
        assert first.status_code == 200, first.text
        again = await c.post(f"/tasks/{tid}/attachments", headers=h, files=files)
        assert (again.status_code, again.json()) == (200, first.json())
        n = await _count(org, user, Attachment, Attachment.task_id == uuid.UUID(tid))
        assert n == 1


async def test_a_step_key_with_a_capability_link_is_refused_before_anything_is_written(
    _streaming_store: FakeAttachmentStore,
) -> None:
    """Whoever holds a capability link is not the session a step key is
    claimed in: the key is refused, nothing is stored, and the link stays
    unspent. Seen failing on 2026-12-16 with ``refuse_pending_step`` taken
    out of the capability branch: 500, the upload written with no claim."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        async with as_agent(raw):
            out = await mcp_server.upload_attachment_capability(
                token="", org_id="", parent_kind="task", parent_id=tid, files=["/x/rec.mp3"]
            )
        up = out["uploads"][0]
        parts = urlsplit(up["endpoint"])
        target = parts.path.removeprefix("/api") + f"?{parts.query}"
        data = b"ID3\x04\x00" + b"\xff\xfb\x90\x00" * 1000
        r = await c.post(target, headers={**up["headers"], KEY: _key(tid, "archive")}, content=data)
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.step_key_not_taken")
        assert _streaming_store.objects == {}
        assert await _count(org, user, Attachment, Attachment.task_id == uuid.UUID(tid)) == 0
        r = await c.post(target, headers=up["headers"], content=data)
        assert r.status_code == 201, r.text


class _WatchedStore(FakeAttachmentStore):
    """The fake store, telling when an upload has started streaming."""

    def __init__(self) -> None:
        super().__init__()
        self.started = asyncio.Event()

    async def stream_put(
        self, key: str, content_type: str, chunks: StorableStream, *, max_bytes: int
    ) -> int:
        async def watched() -> AsyncIterator[bytes]:
            async for chunk in chunks:
                self.started.set()
                yield chunk

        # The stores take only a stream made by ``storable_stream``.
        again = await storable_stream(watched(), max_image_bytes=max_bytes, max_pixels=1)
        return int(await super().stream_put(key, content_type, again, max_bytes=max_bytes))


async def test_a_repeat_while_the_first_upload_streams_is_refused_at_once() -> None:
    """A retry sent while the first upload is still streaming is 409
    ``idempotency.in_progress`` at once and gives its connection back,
    instead of waiting on the first's uncommitted claim for as long as the
    upload runs; once the first commits, the same retry is its answer. Seen
    failing on 2026-12-16, the second request still waiting after the 5 s
    bound: against the claim without the try-lock, and with the try-lock
    taken after the possession check (the repeat waited on the lease row
    the first transaction touched)."""
    data = _bulk(b"\xff\xfb\x90\x00")
    half = len(data) // 2
    resume = asyncio.Event()

    async def slow() -> AsyncIterator[bytes]:
        yield data[:half]
        await resume.wait()
        yield data[half:]

    store = _WatchedStore()
    set_attachment_store_override(lambda: store)
    pool = get_engine().pool
    try:
        await _repeat_while_streaming(store, pool, data, half, resume, slow)
    finally:
        set_attachment_store_override(None)


async def _repeat_while_streaming(
    store: _WatchedStore,
    pool: Any,
    data: bytes,
    half: int,
    resume: asyncio.Event,
    slow: Any,
) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner, ex, tid, org, user = await _executor(c)
        h = {**ex, KEY: _key(tid, "archive"), "Content-Type": "audio/mpeg"}
        url = f"/attachments/stream?filename=rec.mp3&task_id={tid}"
        first = asyncio.create_task(c.post(url, headers=h, content=slow()))
        try:
            await asyncio.wait_for(store.started.wait(), 10)
            held = pool.checkedout()
            second = await asyncio.wait_for(c.post(url, headers=h, content=data), 5)
            assert (second.status_code, second.json()["code"]) == (409, "idempotency.in_progress")
            assert pool.checkedout() == held
        finally:
            resume.set()
            done = await first
        assert done.status_code == 201, done.text
        again = await c.post(url, headers=h, content=data)
        assert (again.status_code, again.json()) == (201, done.json())
        n = await _count(org, user, Attachment, Attachment.task_id == uuid.UUID(tid))
        assert n == 1


async def test_a_verifier_repeating_the_call_that_closes_its_round_is_answered() -> None:
    """The last calls of a verification run, a comment and the send-back
    out of the checking station that closes the round, repeated by a
    resumed verifier after the author took the task again: each answers its
    first answer, and each applied once. A worker that gave the task back is
    answered; one that lost it is refused
    (``test_a_repeat_by_a_worker_that_lost_the_task_is_refused_not_answered``).
    The send-back's claim is written in the round it closes. Idempotency.sym,
    ``ISTEP_KEEPS`` for ``IKCLOSE`` and ``CLOSING_CALL_ANSWERED``. Seen
    failing on 2026-12-16 against the trigger that deleted every key below
    the new round: the repeated
    send-back answered 422 ``idempotency.round_closed``, the claim taken in
    the closing transaction deleted by that transaction."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner = await _owner(c)
        states = await _station_workflow(c, owner)
        cli = await _cli_token(c, owner)
        r = await c.post(
            "/tasks/workers", headers=cli, json={"label": "checker", "model": "m", "provider": "q"}
        )
        assert r.status_code == 200, r.text
        worker = r.json()["id"]
        tid = await _task(c, owner)
        await _into_station(c, owner, states, tid)
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": worker})
        assert r.is_success, r.text
        task = (await c.get(f"/tasks/{tid}", headers=owner)).json()
        rnd = task["check_round"]
        h = {**cli, WORKER_HEADER: worker}
        note = {"body": "make test exits 2"}
        back = {
            "state_id": states["todo"]["id"],
            "expected_version": task["version"],
            "worker_id": worker,
            "report": {"sha": SHA, "cause": "implementation"},
        }
        keys = [_key(tid, "verdict", 0, rnd), _key(tid, "verdict", 1, rnd)]
        first = [
            await c.post(f"/tasks/{tid}/comments", headers={**h, KEY: keys[0]}, json=note),
            await c.post(f"/tasks/{tid}/state", headers={**h, KEY: keys[1]}, json=back),
        ]
        assert [r.status_code for r in first] == [200, 200], [r.text for r in first]
        assert (await c.get(f"/tasks/{tid}", headers=owner)).json()["check_round"] == rnd + 1
        # The verdict gave the task back; the author takes it again. The
        # verifier gave it back rather than lost it, so its repeats are
        # answered, not refused (docs/executor-contract.md, possession).
        r = await c.post(
            "/tasks/workers", headers=cli, json={"label": "author", "model": "m", "provider": "q"}
        )
        assert r.status_code == 200, r.text
        r = await c.post(f"/tasks/{tid}/leases", headers=cli, json={"worker_id": r.json()["id"]})
        assert r.is_success, r.text
        again = [
            await c.post(f"/tasks/{tid}/comments", headers={**h, KEY: keys[0]}, json=note),
            await c.post(f"/tasks/{tid}/state", headers={**h, KEY: keys[1]}, json=back),
        ]
        assert [(r.status_code, r.json()) for r in again] == [
            (r.status_code, r.json()) for r in first
        ]
        checks = (await c.get("/tasks/checks", headers=owner, params={"task_id": tid})).json()
        assert len(checks) == 1
        comments = (await c.get(f"/tasks/{tid}/comments", headers=owner)).json()
        assert len(comments) == 1


async def test_a_json_body_resent_with_its_keys_reordered_and_reindented_is_the_same_request() -> (
    None
):
    """A JSON body is compared in one canonical form, the one MCP's
    arguments are digested in, so a resend that serialises the same value
    differently is the same request. Seen failing on 2026-12-16 against the
    digest of the raw bytes: 422 ``idempotency.body_mismatch``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _owner_h, ex, tid, _org, _user = await _executor(c)
        version = (await c.get(f"/tasks/{tid}", headers=ex)).json()["version"]
        h = {**ex, KEY: _key(tid, "rename"), "Content-Type": "application/json"}
        compact = json.dumps({"title": "renamed", "expected_version": version})
        loose = json.dumps({"expected_version": version, "title": "renamed"}, indent=4)
        first = await c.patch(f"/tasks/{tid}", headers=h, content=compact)
        assert first.status_code == 200, first.text
        again = await c.patch(f"/tasks/{tid}", headers=h, content=loose)
        assert (again.status_code, again.json()) == (200, first.json())
        other = json.dumps({"expected_version": version, "title": "other"})
        r = await c.patch(f"/tasks/{tid}", headers=h, content=other)
        assert (r.status_code, r.json()["code"]) == (422, "idempotency.body_mismatch")


def test_every_route_of_the_app_takes_step_keys_through_the_route_class() -> None:
    """One route class for the whole surface: a router built without it
    would ignore the header, which reads to an executor like a key that
    works."""
    plain = [
        f"{sorted(r.methods)} {r.path}"
        for r in app.routes
        if isinstance(r, APIRoute) and not isinstance(r, step_keys.StepKeyRoute)
    ]
    assert plain == []
    writes = [
        r
        for r in app.routes
        if isinstance(r, step_keys.StepKeyRoute) and r.methods - {"GET", "HEAD", "OPTIONS"}
    ]
    assert writes, "the app serves writes"


def test_every_dependency_opening_the_workspace_session_is_marked() -> None:
    """The route class learns that a route takes step keys from the mark on
    the dependency that opens the session; an unmarked one would refuse
    every key on its routes, a marked one that opens nothing would let a
    key through unclaimed (the wrapper then fails the write)."""
    opening = {
        name
        for name, fn in vars(deps).items()
        if inspect.isfunction(fn)
        and name not in {"_tenant_scope", "_capability_or_bearer"}
        and (
            "_tenant_scope(" in inspect.getsource(fn)
            or "_capability_or_bearer(" in inspect.getsource(fn)
        )
    }
    marked = {
        name
        for name, fn in vars(deps).items()
        if inspect.isfunction(fn) and getattr(fn, "__opens_workspace_session__", False)
    }
    assert opening, "the scan finds the dependencies it is about"
    assert marked == opening


async def test_the_cli_passes_the_step_key_and_its_repeat_applies_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``mycelium --step-key K task comment add`` run twice, as a resumed
    executor re-runs its step: one comment."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, tid, user = await _setup(c)
        org = owner["X-Workspace-Id"]
        cli = await _cli_token(c, owner)
        w = await _worker(c, cli, "exec")
        await _take(c, cli, tid, w)
        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def _client(*_a: Any, **_k: Any) -> Iterator[Client]:
            with Client(transport=_Bridge(loop, c), base_url="http://t", headers=cli) as sc:
                sc.worker = w
                sc.step_key = _common._step_key
                yield sc

        monkeypatch.setattr(tasks_cmd, "client", _client)
        args = ["--step-key", _key(tid, "cli"), "task", "comment", "add", tid, "-m", "via cli"]
        for _ in range(2):
            out = await asyncio.to_thread(CliRunner().invoke, cli_main.app, args)
            assert out.exit_code == 0, out.output + repr(out.exception)
        n = await _count(org, user, Annotation, Annotation.task_id == uuid.UUID(tid))
        assert n == 1


def test_the_cli_refuses_a_second_write_under_one_step_key() -> None:
    """A step key names one call: a command's second, different write is
    refused before it is sent; the same write resent carries it again."""
    sent: list[str | None] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append(request.headers.get(KEY))
        return httpx.Response(200, json={})

    with Client(transport=httpx.MockTransport(handler), base_url="http://t") as c:
        c.step_key = "task:abcdef12:round:0:step:s:call:0"
        c.post("/a", json={"x": 1})
        c.post("/a", json={"x": 1})
        c.get("/a")
        with pytest.raises(CLIError):
            c.post("/b", json={"x": 1})
    assert sent == [c.step_key, c.step_key, None]
