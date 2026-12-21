"""Second round of adversarial checks of "an email becomes one note and one
task at most" (task 638b8b73), written by a verifier who did not author it.

Observed failing on fe8ff22f, each naming a defect of that revision:

- a repeat of to-task with an assignee that does not exist answers 200 and
  assigns nobody (``tasks.assign`` takes the foreign key violation for "already
  assigned");
- two concurrent merges of an email's note into two targets both answer 200,
  the text ends in one and the email answers with the other;
- a merge undone through the trash and the revisions leaves the email on the
  former target, which no longer holds its text;
- a merge, a promotion and tagged repeats at the same time can deadlock, and
  the victim is answered 500 (some runs only: it is a race).
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import func, select

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.email_connector import FetchedMessage, OutgoingMessage, set_connector_override
from mycelium_core.models.email import EmailMessage
from mycelium_core.models.note import Note
from mycelium_core.models.task import Task
from mycelium_core.models.task_collaborator import TaskCollaborator


class _Connector:
    async def fetch(self, *, limit: int = 50) -> list[FetchedMessage]:
        pid = uuid.uuid4().hex
        return [
            FetchedMessage(
                provider_message_id=pid,
                from_addr="alice@example.test",
                to_addrs=["me@example.test"],
                received_at=dt.datetime(2026, 1, 12, 9, 0, tzinfo=dt.UTC),
                message_id=f"<{pid}@example.test>",
                subject=f"Mail {pid[:8]}",
                body_text=f"EMAILTEXT-{pid[:8]}",
            )
        ]

    async def send(self, message: OutgoingMessage) -> str:  # pragma: no cover - unused
        return "<x@mycelium>"


@pytest.fixture(autouse=True)
def _connector() -> Iterator[None]:
    set_connector_override(lambda _a, _s: _Connector())
    try:
        yield
    finally:
        set_connector_override(None)


@pytest.fixture
async def c() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(
        transport=ASGITransport(app=app, raise_app_exceptions=False), base_url="http://t"
    ) as client:
        yield client


async def _signup(c: AsyncClient) -> tuple[dict[str, str], dict[str, Any]]:
    a = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "V",
            },
        )
    ).json()
    return {"Authorization": f"Bearer {a['token']}", "X-Workspace-Id": a["workspace_id"]}, a


async def _setup(c: AsyncClient) -> tuple[dict[str, str], dict[str, Any], str]:
    h, a = await _signup(c)
    acc = (
        await c.post(
            "/email/accounts",
            headers=h,
            json={
                "provider": "imap_generic",
                "email_address": f"{uuid.uuid4().hex[:8]}@example.test",
                "secret": "pw",
                "imap_host": "imap.example.test",
                "smtp_host": "smtp.example.test",
            },
        )
    ).json()
    assert (await c.post(f"/email/accounts/{acc['id']}/sync", headers=h)).status_code == 200
    mid = (await c.get("/email/messages", headers=h)).json()[0]["id"]
    return h, {**a, "account": acc["id"]}, mid


async def _another(c: AsyncClient, h: dict[str, str], a: dict[str, Any]) -> tuple[str, str]:
    """One more email in the same mailbox: (id, its unique suffix)."""
    old = {m["id"] for m in (await c.get("/email/messages", headers=h)).json()}
    r = await c.post(f"/email/accounts/{a['account']}/sync", headers=h)
    assert r.status_code == 200, r.text
    new = [m for m in (await c.get("/email/messages", headers=h)).json() if m["id"] not in old]
    assert len(new) == 1
    return new[0]["id"], new[0]["subject"].removeprefix("Mail ")


async def _to(
    c: AsyncClient, h: dict[str, str], mid: str, kind: str, body: dict[str, Any] | None = None
) -> Response:
    return await c.post(f"/email/messages/{mid}/to-{kind}", headers=h, json=body or {})


async def _note(c: AsyncClient, h: dict[str, str], title: str) -> str:
    r = await c.post(
        "/notes", headers=h, json={"kind": "text", "title": title, "transcript": f"own {title}"}
    )
    assert r.status_code < 300, r.text
    return str(r.json()["id"])


async def _merge(c: AsyncClient, h: dict[str, str], source: str, target: str) -> Response:
    return await c.post(
        "/notes/merge", headers=h, json={"source_note_id": source, "target_note_id": target}
    )


async def _link(a: dict[str, Any], mid: str) -> str | None:
    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        v = (
            await s.execute(
                select(EmailMessage.linked_note_id).where(EmailMessage.id == uuid.UUID(mid))
            )
        ).scalar_one()
    return str(v) if v else None


async def _holders(a: dict[str, Any], suffix: str = "") -> list[tuple[str, bool]]:
    """The notes that hold the email's text: (id, in the trash)."""
    from mycelium_core.models.note_part import NotePart

    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        rows = await s.execute(
            select(Note.id, Note.deleted_at)
            .join(NotePart, NotePart.note_id == Note.id)
            .where(NotePart.body.contains(f"EMAILTEXT-{suffix}"))
        )
        return [(str(i), d is not None) for i, d in rows]


@pytest.mark.parametrize("who", ["unknown", "other_workspace"])
async def test_a_repeat_with_an_assignee_it_cannot_apply_says_so(c: AsyncClient, who: str) -> None:
    h, a, mid = await _setup(c)
    if who == "unknown":
        person = str(uuid.uuid4())
    else:
        _h2, other = await _signup(c)
        person = other["user_id"]
    made = await _to(c, h, mid, "task")
    assert made.status_code == 200
    again = await _to(c, h, mid, "task", {"assignee_ids": [person]})
    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        n = (
            await s.execute(
                select(func.count())
                .select_from(TaskCollaborator)
                .where(TaskCollaborator.task_id == uuid.UUID(made.json()["task_id"]))
            )
        ).scalar_one()
    assert again.status_code >= 400 or n == 1, (again.status_code, n)


async def test_chain_of_merges_and_restore(c: AsyncClient) -> None:
    h, a, mid = await _setup(c)
    s1 = (await _to(c, h, mid, "note")).json()["note_id"]
    t, u = await _note(c, h, "T"), await _note(c, h, "U")
    assert (await _merge(c, h, s1, t)).status_code == 200
    assert (await _to(c, h, mid, "note")).json() == {"note_id": t}
    assert (await _merge(c, h, t, u)).status_code == 200
    assert (await _to(c, h, mid, "note")).json() == {"note_id": u}
    # and back into the first, restored from the trash
    v = (await c.get(f"/notes/{s1}?include_deleted=true", headers=h)).json().get("version")
    r = await c.post(f"/notes/{s1}/restore", headers=h, json={"expected_version": v or 1})
    assert r.status_code == 200, r.text
    assert (await _to(c, h, mid, "note")).json() == {"note_id": u}
    assert (await _merge(c, h, u, s1)).status_code == 200
    assert (await _to(c, h, mid, "note")).json() == {"note_id": s1}
    assert await _holders(a) == [(s1, False)]


@pytest.mark.xfail(
    strict=True,
    reason="A limit the service states: a merge undone by hand, the source out of the trash"
    " and an earlier revision of each note, does not bring the email's link back. The email"
    " answers with the note it was merged into, and no second note is made.",
)
async def test_a_merge_undone_by_revisions(c: AsyncClient) -> None:
    h, a, mid = await _setup(c)
    s1 = (await _to(c, h, mid, "note")).json()["note_id"]
    t = await _note(c, h, "T")
    revs_s = (await c.get(f"/notes/{s1}/revisions", headers=h)).json()
    revs_t = (await c.get(f"/notes/{t}/revisions", headers=h)).json()
    assert (await _merge(c, h, s1, t)).status_code == 200

    async def restore(note: str, revs: Any) -> None:
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            ver = (
                await s.execute(select(Note.version).where(Note.id == uuid.UUID(note)))
            ).scalar_one()
        items = revs["items"] if isinstance(revs, dict) else revs
        r = await c.post(
            f"/notes/{note}/revisions/{items[0]['id']}/restore",
            headers=h,
            json={"expected_version": ver},
        )
        assert r.status_code == 200, r.text

    await restore(t, revs_t)
    async with tenant_session(a["workspace_id"], a["user_id"]) as s:
        ver = (await s.execute(select(Note.version).where(Note.id == uuid.UUID(s1)))).scalar_one()
    r = await c.post(f"/notes/{s1}/restore", headers=h, json={"expected_version": ver})
    assert r.status_code == 200, r.text
    await restore(s1, revs_s)
    holders = await _holders(a)
    got = await _to(c, h, mid, "note")
    assert (got.json().get("note_id"), False) in holders, (got.text, holders)


async def test_concurrent_merges_of_the_email_note(c: AsyncClient) -> None:
    bad = []
    h, a, _mid = await _setup(c)
    for _ in range(12):
        mid, suffix = await _another(c, h, a)
        s1 = (await _to(c, h, mid, "note")).json()["note_id"]
        t, u = await _note(c, h, "T"), await _note(c, h, "U")
        rs = await asyncio.gather(_merge(c, h, s1, t), _merge(c, h, s1, u))
        holders = await _holders(a, suffix)
        link = await _link(a, mid)
        if holders != [(link, False)]:
            bad.append(([r.status_code for r in rs], holders, link))
    assert not bad, (len(bad), bad[0])


async def test_concurrent_chain_of_merges(c: AsyncClient) -> None:
    bad = []
    h, a, _mid = await _setup(c)
    for _ in range(12):
        mid, suffix = await _another(c, h, a)
        s1 = (await _to(c, h, mid, "note")).json()["note_id"]
        t, u = await _note(c, h, "T"), await _note(c, h, "U")
        rs = await asyncio.gather(_merge(c, h, s1, t), _merge(c, h, t, u))
        holders = await _holders(a, suffix)
        link = await _link(a, mid)
        if [n for n, _trashed in holders] != [link]:
            bad.append(([r.status_code for r in rs], holders, link, t, u))
    assert not bad, (len(bad), bad[0])


async def test_everything_at_once(c: AsyncClient) -> None:
    h, a, _mid = await _setup(c)
    for _ in range(10):
        mid, suffix = await _another(c, h, a)
        tag = (
            await c.post("/tags", headers=h, json={"kind": "generic", "name": uuid.uuid4().hex[:6]})
        ).json()["id"]
        s1 = (await _to(c, h, mid, "note")).json()["note_id"]
        t = await _note(c, h, "T")
        rs = await asyncio.gather(
            _merge(c, h, s1, t),
            *(_to(c, h, mid, "note", {"tag_ids": [tag]}) for _ in range(4)),
            *(_to(c, h, mid, "task", {"tag_ids": [tag]}) for _ in range(4)),
            c.post(f"/notes/{s1}/promote", headers=h, json={}),
        )
        for r in rs:
            assert r.status_code < 500, r.text
        async with tenant_session(a["workspace_id"], a["user_id"]) as s:
            mails = (
                await s.execute(
                    select(func.count()).select_from(Task).where(Task.title == f"Mail {suffix}")
                )
            ).scalar_one()
        assert mails <= 2  # the email's own task and the promotion's
        # A promoted note is read-only, so a promotion that came first refuses
        # the merge, and the email stays with the note that holds its text.
        merged, promoted = rs[0].status_code == 200, rs[-1].status_code < 300
        assert merged != promoted, (rs[0].text, rs[-1].text)
        assert await _link(a, mid) == (t if merged else s1)


async def test_a_merge_and_a_repeat_with_a_tag_do_not_deadlock(c: AsyncClient) -> None:
    """The repeat locks the email, then writes the note's tag; the merge locks
    the note, then writes the email."""
    h, a, _mid = await _setup(c)
    out = []
    for _ in range(30):
        mid, _suffix = await _another(c, h, a)
        tag = (
            await c.post("/tags", headers=h, json={"kind": "generic", "name": uuid.uuid4().hex})
        ).json()["id"]
        s1 = (await _to(c, h, mid, "note")).json()["note_id"]
        t = await _note(c, h, "T")
        rs = await asyncio.gather(_merge(c, h, s1, t), _to(c, h, mid, "note", {"tag_ids": [tag]}))
        out.append(tuple(r.status_code for r in rs))
    assert set(out) == {(200, 200)}, {o: out.count(o) for o in set(out)}


async def test_a_repeat_and_a_promotion_race(c: AsyncClient) -> None:
    h, a, _mid = await _setup(c)
    for _ in range(15):
        mid, _suffix = await _another(c, h, a)
        tag = (
            await c.post("/tags", headers=h, json={"kind": "generic", "name": uuid.uuid4().hex})
        ).json()["id"]
        s1 = (await _to(c, h, mid, "note")).json()["note_id"]
        rs = await asyncio.gather(
            *(c.post(f"/notes/{s1}/promote", headers=h, json={}) for _ in range(3)),
            *(_to(c, h, mid, "note", {"tag_ids": [tag]}) for _ in range(3)),
        )
        codes = [r.status_code for r in rs]
        assert sum(x < 300 for x in codes[:3]) == 1, codes
        assert codes[3:] == [200, 200, 200], codes
        assert max(codes) < 500, codes


async def test_a_key_that_is_no_step_key_is_refused_and_another_workspace_sees_nothing(
    c: AsyncClient,
) -> None:
    h, _a, mid = await _setup(c)
    key = {**h, "Idempotency-Key": uuid.uuid4().hex}
    r = await c.post(f"/email/messages/{mid}/to-note", headers=key, json={})
    assert r.status_code == 422 and r.json()["code"] == "idempotency.key_not_step"
    assert await _link(_a, mid) is None
    h2, _b = await _signup(c)
    for kind in ("note", "task"):
        assert (await _to(c, h2, mid, kind)).status_code == 404
