"""A single-use capability is spent once, in the transaction of its effect
(task e80237da).

Found 2026-12-02 by reading, and measured here: the buffered upload routes
and the text-block writes called ``capability_tokens.consume`` AFTER their
write and discarded the boolean it returned. Two concurrent uploads with
one token both authenticated (the token was unspent when each read it),
both wrote, and the second's consume, after waiting on the first's row
lock, matched nothing and said so to nobody: the second upload committed
too.

The spend now happens in the redemption dependency, before the route runs,
in the session the route works in, and raises when it fails; the route has
nothing left to do about it. The database decides it: an UPDATE
conditioned on the row being usable, RETURNING what it spent.

Observed against 292b75ff (the parent of this change, the tests run on its
services): 10 of 15 failed. Six uploads sent at once with one token all
answered 200 and landed six attachments; the two uploads made to meet in
the write landed two, on the note route and on the task route. The text
writes and patches answered one 200 and five 409: the version, not the
token, stopped the others. The test of the raising spend failed as the
function did not exist. The three reads passed, as the download path
already checked its spend, and so did the two retry tests, which the old
order also satisfied.
"""

from __future__ import annotations

import asyncio
import difflib
import uuid
from collections.abc import Awaitable, Callable
from typing import Any

import httpx
import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.errors import AuthError
from mycelium_core.services import attachments as att_svc
from mycelium_core.services import capability_tokens as cap_svc

_BURST = 6


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


def _udiff(a: str, b: str) -> str:
    return "".join(difflib.unified_diff(a.splitlines(keepends=True), b.splitlines(keepends=True)))


async def _signup(c: AsyncClient) -> tuple[dict[str, str], uuid.UUID, uuid.UUID]:
    a = (await c.post("/auth/signup", json={"email": _email(), "password": "pw-strong-123"})).json()
    h = {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}
    return h, uuid.UUID(a["workspace_id"]), uuid.UUID(a["user_id"])


async def _mint(org: uuid.UUID, user: uuid.UUID, action: str, kind: str, rid: str) -> str:
    async with tenant_session(str(org), str(user)) as s:
        res = await cap_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            action=action,
            resource_kind=kind,
            resource_id=uuid.UUID(rid),
        )
    return res.raw


def _cap(raw: str) -> dict[str, str]:
    return {"Authorization": f"Bearer {raw}"}


# --- the defect, made deterministic -------------------------------------------


@pytest.mark.parametrize("parent", ["note", "task"])
async def test_two_uploads_in_flight_together_with_one_token_land_once(
    parent: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Both uploads are made to meet inside the write: each waits there for
    the other, up to a bound. Under the defect both arrive and both commit;
    now the second is refused before it reaches the write, the first waits
    out the bound alone and lands.

    Capability.sym, ``KSTEP_KEEPS`` at the spend and its commit; the order of
    steps is that of ``DISCARDED_SPEND_LANDS_TWICE``. Observed failing on
    2026-12-21 with the refusal of ``spend`` caught and dropped in
    ``deps._capability_or_bearer``."""
    real = att_svc.add_attachment
    arrived = 0
    both = asyncio.Event()

    async def meeting(*args: Any, **kwargs: Any) -> Any:
        nonlocal arrived
        arrived += 1
        if arrived == 2:
            both.set()
        try:
            await asyncio.wait_for(both.wait(), timeout=1.5)
        except TimeoutError:
            pass
        return await real(*args, **kwargs)

    monkeypatch.setattr(att_svc, "add_attachment", meeting)
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, org, user = await _signup(c)
        if parent == "note":
            pid = (await c.post("/notes", headers=h, json={"kind": "text", "text": "n"})).json()[
                "id"
            ]
            kind = cap_svc.RESOURCE_NOTE
        else:
            pid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
            kind = cap_svc.RESOURCE_TASK
        raw = await _mint(org, user, cap_svc.ACTION_ATTACHMENT_WRITE, kind, pid)

        async def upload(name: str) -> httpx.Response:
            return await c.post(
                f"/{parent}s/{pid}/attachments",
                headers=_cap(raw),
                files={"file": (name, b"contenuto", "text/plain")},
            )

        r1, r2 = await asyncio.gather(upload("a.txt"), upload("b.txt"))
        assert sorted((r1.status_code, r2.status_code)) == [200, 401], (r1.text, r2.text)
        assert arrived == 1
        listed = (await c.get(f"/{parent}s/{pid}/attachments", headers=h)).json()
        assert len(listed) == 1


# --- a burst on every single-use route ----------------------------------------

Fire = Callable[[AsyncClient, str], Awaitable[httpx.Response]]


async def _setup(
    c: AsyncClient, h: dict[str, str], org: uuid.UUID, user: uuid.UUID, kind: str
) -> tuple[str, Fire, Callable[[], Awaitable[int]]]:
    """A fresh resource for ``kind``, a capability for it, the request that
    redeems it, and a count of the effects it can leave."""
    note = (await c.post("/notes", headers=h, json={"kind": "text", "text": "base\n"})).json()
    nid = note["id"]
    pid = (await c.get(f"/notes/{nid}", headers=h)).json()["parts"][0]["id"]
    tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]

    async def no_count() -> int:
        return 1  # a text block holds one body: a second write would show as a 2xx

    block, verb = kind.split(":")
    if block == "attachment":
        raw = await _mint(org, user, cap_svc.ACTION_ATTACHMENT_WRITE, cap_svc.RESOURCE_TASK, tid)

        async def upload(cl: AsyncClient, tok: str) -> httpx.Response:
            return await cl.post(
                f"/tasks/{tid}/attachments",
                headers=_cap(tok),
                files={"file": ("a.txt", b"x", "text/plain")},
            )

        async def attachments() -> int:
            return len((await c.get(f"/tasks/{tid}/attachments", headers=h)).json())

        return raw, upload, attachments

    if block == "note_part":
        target, rid = f"/notes/{nid}/parts/{pid}/body", pid
    elif block == "task_description":
        target, rid = f"/tasks/{tid}/description", tid
    else:
        ann = (
            await c.post(
                "/annotations/comment",
                headers=h,
                json={"doc_kind": "task_description", "doc_id": tid, "body": "base\n"},
            )
        ).json()
        target, rid = f"/annotations/{ann['id']}/body", ann["id"]
    raw_path = f"{target}/raw"
    current = await c.get(raw_path, headers=h)
    assert current.status_code == 200, current.text
    version, digest, body = (
        int(current.headers["X-Version"]),
        current.headers["X-Body-SHA256"],
        current.text,
    )
    raw = await _mint(
        org,
        user,
        cap_svc.text_block_action(block, verb),
        cap_svc.text_block_resource_kind(block),
        rid,
    )
    if verb == "read":

        async def read(cl: AsyncClient, tok: str) -> httpx.Response:
            return await cl.get(raw_path, headers=_cap(tok))

        return raw, read, no_count
    if verb == "write":
        method = "PATCH" if block == "annotation" else "PUT"

        async def write(cl: AsyncClient, tok: str) -> httpx.Response:
            return await cl.request(
                method,
                f"{target}/stream",
                headers=_cap(tok),
                params={"expected_version": version},
                content=b"nuovo\n",
            )

        return raw, write, no_count
    diff = _udiff(body or "", (body or "") + "aggiunta\n")

    async def patch(cl: AsyncClient, tok: str) -> httpx.Response:
        return await cl.post(
            f"{target}/patch",
            headers=_cap(tok),
            params={"expected_version": version, "base_sha256": digest},
            content=diff.encode(),
        )

    return raw, patch, no_count


_ROUTES = ["attachment:write"] + [
    f"{b}:{v}" for b in cap_svc.TEXT_BLOCK_KINDS for v in cap_svc.TEXT_BLOCK_VERBS
]


@pytest.mark.parametrize("kind", _ROUTES)
async def test_a_burst_with_one_token_is_served_once(kind: str) -> None:
    """Every single-use route, the same token sent several times at once and
    then once more: exactly one answer is a success, every other is the
    capability refused, and nothing lands twice.

    Capability.sym, ``KRUN_KEEPS`` and ``SPENT_ONCE``. Observed failing on
    2026-12-21, on all ten routes, with the refusal of ``spend`` dropped."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, org, user = await _signup(c)
        raw, fire, effects = await _setup(c, h, org, user, kind)
        answers = await asyncio.gather(*(fire(c, raw) for _ in range(_BURST)))
        codes = sorted(r.status_code for r in answers)
        assert codes == sorted([200] + [401] * (_BURST - 1)), [r.text for r in answers]
        assert (await fire(c, raw)).status_code == 401
        assert await effects() == 1


# --- a retry after an error halfway -------------------------------------------


async def test_an_upload_that_fails_after_writing_leaves_the_token_for_the_retry(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The row is written, then the request fails: the spend and the row go
    back together, and the retry with the same token lands exactly one.

    Capability.sym, ``KSTEP_KEEPS`` at a request that ends with no effect.
    Observed failing on 2026-12-21 with the spend committed in a session of
    its own: the retry answers 401."""
    real = att_svc.add_attachment

    async def fails_after(*args: Any, **kwargs: Any) -> Any:
        await real(*args, **kwargs)
        raise RuntimeError("the request fails after the attachment row is written")

    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as c:
        h, org, user = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        raw = await _mint(org, user, cap_svc.ACTION_ATTACHMENT_WRITE, cap_svc.RESOURCE_TASK, tid)

        def upload() -> Awaitable[httpx.Response]:
            return c.post(
                f"/tasks/{tid}/attachments",
                headers=_cap(raw),
                files={"file": ("a.txt", b"x", "text/plain")},
            )

        monkeypatch.setattr(att_svc, "add_attachment", fails_after)
        failed = await upload()
        assert failed.status_code == 500, failed.text
        assert (await c.get(f"/tasks/{tid}/attachments", headers=h)).json() == []

        monkeypatch.setattr(att_svc, "add_attachment", real)
        retried = await upload()
        assert retried.status_code == 200, retried.text
        assert (await upload()).status_code == 401
        assert len((await c.get(f"/tasks/{tid}/attachments", headers=h)).json()) == 1


async def test_a_stale_write_leaves_the_token_for_the_retry() -> None:
    """A refusal by the route (409, stale version) rolls the spend back."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        h, org, user = await _signup(c)
        tid = (await c.post("/tasks", headers=h, json={"title": "T"})).json()["id"]
        version = int(
            (await c.get(f"/tasks/{tid}/description/raw", headers=h)).headers["X-Version"]
        )
        raw = await _mint(
            org, user, cap_svc.ACTION_TASK_DESCRIPTION_WRITE, cap_svc.RESOURCE_TASK, tid
        )

        def write(v: int) -> Awaitable[httpx.Response]:
            return c.put(
                f"/tasks/{tid}/description/stream",
                headers=_cap(raw),
                params={"expected_version": v},
                content=b"descrizione\n",
            )

        assert (await write(version + 7)).status_code == 409
        assert (await write(version)).status_code == 200
        assert (await write(version + 1)).status_code == 401


async def test_the_spend_raises_rather_than_answers() -> None:
    """The shape that makes discarding impossible: a second spend of one
    token is an exception, there is no result to ignore. Capability.sym,
    ``SECOND_SPEND_REFUSED``."""
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        _h, org, user = await _signup(c)
    async with tenant_session(str(org), str(user)) as s:
        res = await cap_svc.mint(
            s,
            org_id=org,
            actor_id=user,
            action=cap_svc.ACTION_NOTE_PART_BODY_WRITE,
            resource_kind=cap_svc.RESOURCE_NOTE_PART,
            resource_id=uuid.uuid4(),
        )
        # The signature returns None (mypy holds it); the first spend is a
        # statement, the second an exception.
        await cap_svc.spend(s, token_id=res.token_id)
        with pytest.raises(AuthError):
            await cap_svc.spend(s, token_id=res.token_id)
