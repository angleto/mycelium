"""A merge keeps the text it replaces, its writer and its date (task 5e0b8329,
docs/adr/0123).

A write that repeats a memory updates it. Until migration 0138 the text it
replaced was lost, the answer did not say whose it was, and the memory went on
naming its first writer: an agent repeating a person's memory with a wrong
detail left the wrong detail under the person's name.

Seen failing on that code: every test here. No column of the database held the
replaced text, the answer had no author and no date, and the read of the
history answered 404.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import os
import uuid
from collections.abc import AsyncIterator, Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from sqlalchemy import text
from test_note_erasure_derivatives import _where  # type: ignore[import-not-found]

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.note import NoteKind
from mycelium_core.services import agent_workers, ai_assistants, note_erasure
from mycelium_core.services import memory as memory_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services.auth import signup
from mycelium_mcp.server import _PRINCIPAL, memory_write

_PW = "pw-strong-123"
#: Long enough that one more word leaves two texts over the threshold.
_SAME = "the same words repeated so the bag of words is large enough " * 4


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


@pytest.fixture
def owner() -> Iterator[sa.Engine]:
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
    try:
        yield engine
    finally:
        engine.dispose()


@pytest.fixture
async def rest() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as c:
        yield c


class _Desk:
    """A workspace with a person and an assistant, both writing memories."""

    def __init__(self, org: uuid.UUID, user: uuid.UUID, email: str) -> None:
        self.org, self.user, self.email = org, user, email
        self.head: dict[str, str] = {}
        self.as_assistant: dict[str, Any] = {
            "actor_kind": "mcp_token",
            "actor_subject_id": str(uuid.uuid4()),
        }
        self.assistant: uuid.UUID
        self.assistant_identity: uuid.UUID
        self.person_identity: uuid.UUID
        self.person_handle: str
        self.assistant_handle: str
        self.worker: uuid.UUID

    async def person_writes(self, c: AsyncClient, body: str, **more: Any) -> dict[str, Any]:
        r = await c.post(
            "/memory/blobs",
            json={"text": body, "operation_id": uuid.uuid4().hex, "namespace": "note", **more},
            headers=self.head,
        )
        assert r.status_code in (200, 201), r.text
        out: dict[str, Any] = r.json()
        return out

    async def assistant_writes(
        self, body: str, *, sources: list[tuple[str, str]] | None = None
    ) -> memory_svc.WriteOutcome:
        async with tenant_session(
            str(self.org),
            str(self.user),
            worker_id=self.worker,
            **self.as_assistant,
        ) as s:
            return await memory_svc.write_memory(
                s,
                org_id=self.org,
                actor_id=self.user,
                project_id=None,
                text_body=body,
                operation_id=uuid.uuid4().hex,
                namespace="note",
                sources=sources or [],
                created_by_identity_id=self.assistant_identity,
                origin_model_id="model-of-the-assistant",
                dedupe=True,
            )

    async def history(
        self, c: AsyncClient, blob: str, at: dt.datetime | None = None
    ) -> list[dict[str, Any]]:
        r = await c.get(
            f"/memory/{blob}/history",
            params={"at": at.isoformat()} if at else {},
            headers=self.head,
        )
        assert r.status_code == 200, r.text
        versions: list[dict[str, Any]] = r.json()["versions"]
        return versions


@pytest.fixture
async def desk(rest: AsyncClient, owner: sa.Engine) -> _Desk:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    async with admin_session() as s:
        made = await signup(s, email=email, password=_PW, org_name="H")
    d = _Desk(made.org_id, made.user_id, email)
    login = await rest.post("/auth/login", json={"email": email, "password": _PW})
    d.head = {
        "Authorization": f"Bearer {login.json()['token']}",
        "X-Workspace-Id": str(d.org),
    }
    async with tenant_session(str(d.org), str(d.user)) as s:
        a = await ai_assistants.create_assistant(s, org_id=d.org, actor_id=d.user, label="Helper")
        d.assistant = a.assistant.id
    async with tenant_session(str(d.org), str(d.user), **d.as_assistant) as s:
        w = await agent_workers.open_worker(s, org_id=d.org, actor_id=d.user, label="session")
        d.worker = w.id
    with owner.connect() as c:
        d.person_identity, d.person_handle = c.execute(
            text("SELECT id, handle FROM identities WHERE org_id = :o AND user_id = :u"),
            {"o": d.org, "u": d.user},
        ).one()
        d.assistant_identity, d.assistant_handle = c.execute(
            text("SELECT id, handle FROM identities WHERE org_id = :o AND ai_assistant_id = :a"),
            {"o": d.org, "a": d.assistant},
        ).one()
    return d


def _word() -> str:
    return "zq" + uuid.uuid4().hex[:12]


async def test_both_texts_are_read_each_with_its_writer_and_its_date(
    rest: AsyncClient, desk: _Desk
) -> None:
    """The person states it, the assistant repeats it with a detail changed."""
    before = dt.datetime.now(tz=dt.UTC)
    first = await desk.person_writes(rest, f"{_SAME} paid in march")
    between = dt.datetime.now(tz=dt.UTC)
    merged = await desk.assistant_writes(f"{_SAME} paid in april")
    assert str(merged.blob.id) == first["id"]
    assert merged.merged_into is not None

    now, then = await desk.history(rest, first["id"])
    assert now["text"].endswith("april") and then["text"].endswith("march")
    assert (now["author_id"], now["author"], now["author_kind"]) == (
        str(desk.assistant_identity),
        desk.assistant_handle,
        "ai_assistant",
    )
    assert (then["author_id"], then["author"], then["author_kind"]) == (
        str(desk.person_identity),
        desk.person_handle,
        "user",
    )
    assert (now["origin_model_id"], then["origin_model_id"]) == ("model-of-the-assistant", None)
    assert (now["worker_id"], then["worker_id"]) == (str(desk.worker), None)
    assert now["replaced_at"] is None
    assert then["replaced_at"] == now["written_at"]
    assert then["similarity"] == merged.merged_into.similarity
    assert before <= dt.datetime.fromisoformat(then["written_at"]) <= between
    assert between <= dt.datetime.fromisoformat(now["written_at"])

    # Who began the memory is still the person: a note's erasure asks that.
    assert first["created_by"] == str(desk.person_identity)
    assert merged.blob.created_by == desk.person_identity
    assert merged.blob.origin_model_id is None
    assert merged.blob.text_written_by == desk.assistant_identity


async def test_the_text_of_any_date_is_read_through_a_chain_of_merges(
    rest: AsyncClient, desk: _Desk
) -> None:
    """Four texts, two of them in a row by the same writer: each is filed, and
    signed by who wrote it rather than by who replaced it or who began the
    memory."""
    before = dt.datetime.now(tz=dt.UTC)
    blob = (await desk.person_writes(rest, f"{_SAME} one"))["id"]
    moments = [dt.datetime.now(tz=dt.UTC)]
    for word in ("two", "three"):
        assert str((await desk.assistant_writes(f"{_SAME} {word}")).blob.id) == blob
        moments.append(dt.datetime.now(tz=dt.UTC))
    assert (await desk.person_writes(rest, f"{_SAME} four"))["id"] == blob
    moments.append(dt.datetime.now(tz=dt.UTC))

    said = []
    for at in moments:
        (version,) = await desk.history(rest, blob, at)
        said.append((version["text"].split()[-1], version["author_kind"]))
    assert said == [
        ("one", "user"),
        ("two", "ai_assistant"),
        ("three", "ai_assistant"),
        ("four", "user"),
    ]
    assert await desk.history(rest, blob, before) == []
    assert [v["text"].split()[-1] for v in await desk.history(rest, blob)] == [
        "four",
        "three",
        "two",
        "one",
    ]


async def test_the_answer_of_a_merge_names_whose_text_it_replaced(
    rest: AsyncClient, desk: _Desk
) -> None:
    """On REST after an assistant's text, on MCP after a person's."""
    blob = (await desk.assistant_writes(f"{_SAME} one")).blob
    said = (await desk.person_writes(rest, f"{_SAME} two"))["deduplicated"]
    assert said["blob_id"] == str(blob.id)
    assert (said["replaced_author_id"], said["replaced_author"]) == (
        str(desk.assistant_identity),
        desk.assistant_handle,
    )
    assert dt.datetime.fromisoformat(said["replaced_written_at"]) == blob.text_written_at

    (second, _first) = await desk.history(rest, str(blob.id))
    reset = _PRINCIPAL.set((desk.user, desk.org, None))
    try:
        answer = await memory_write("", "", text=f"{_SAME} three", operation_id=uuid.uuid4().hex)
    finally:
        _PRINCIPAL.reset(reset)
    said = answer["deduplicated"]
    assert (said["replaced_author_id"], said["replaced_author"]) == (
        str(desk.person_identity),
        desk.person_handle,
    )
    assert dt.datetime.fromisoformat(said["replaced_written_at"]) == dt.datetime.fromisoformat(
        second["written_at"]
    )


@pytest.mark.parametrize("act", ["by source", "note erased"])
async def test_an_erased_source_takes_the_replaced_texts_written_under_it(
    rest: AsyncClient, desk: _Desk, owner: sa.Engine, act: str
) -> None:
    """The memory stands on its other source, with its present text; what it
    said while it cited the erased one goes."""
    secret = _word()
    async with tenant_session(str(desk.org), str(desk.user)) as s:
        note = await notes_svc.create_note(
            s, org_id=desk.org, actor_id=desk.user, kind=NoteKind.text, title="t", text="body"
        )
        note_id = note.id
    blob = (
        await desk.assistant_writes(f"{_SAME} {secret}", sources=[("note", str(note_id))])
    ).blob.id
    again = await desk.assistant_writes(f"{_SAME} said elsewhere", sources=[("manual", "a book")])
    assert again.blob.id == blob
    assert "memory_blob_revision.text" in _where(owner, secret)

    async with tenant_session(str(desk.org), str(desk.user), actor_kind="human_api") as s:
        if act == "by source":
            await memory_svc.gdpr_erase(
                s,
                org_id=desk.org,
                actor_id=desk.user,
                source_kind="note",
                source_id=str(note_id),
            )
        else:
            await note_erasure.gdpr_erase_note(
                s, org_id=desk.org, actor_id=desk.user, note_id=note_id
            )
    assert _where(owner, secret) == []
    (left,) = await desk.history(rest, str(blob))
    assert left["text"].endswith("said elsewhere")


async def test_erasing_a_person_erases_the_replaced_texts_they_wrote(
    rest: AsyncClient, desk: _Desk, owner: sa.Engine
) -> None:
    """And no one else's. An assistant that is deleted leaves its texts,
    unsigned: it is a connection somebody closed, not a person."""
    persons, assistants = _word(), _word()
    blob = (await desk.person_writes(rest, f"{_SAME} {persons}"))["id"]
    await desk.assistant_writes(f"{_SAME} {assistants}")
    await desk.assistant_writes(f"{_SAME} last")
    assert _where(owner, persons) and _where(owner, assistants)

    async with tenant_session(str(desk.org), str(desk.user)) as s:
        await ai_assistants.delete_assistant(
            s, org_id=desk.org, actor_id=desk.user, assistant_id=desk.assistant
        )
    (_last, unsigned, _person) = await desk.history(rest, blob)
    assert unsigned["text"].endswith(assistants)
    assert (unsigned["author_id"], unsigned["author"]) == (None, None)

    with owner.begin() as c:
        c.execute(text("DELETE FROM identities WHERE id = :i"), {"i": desk.person_identity})
    assert _where(owner, persons) == []
    assert _where(owner, assistants) == [
        "memory_blob_revision.text",
    ]


async def test_a_memory_erased_while_a_write_was_merging_into_it_is_written_anew(
    desk: _Desk,
) -> None:
    """The write found the memory, then waited for the erasure that held it:
    it must neither fail nor put a word back into what was erased."""
    first = await desk.assistant_writes(f"{_SAME} one", sources=[("manual", "a book")])
    erased, commit = asyncio.Event(), asyncio.Event()

    async def erase() -> None:
        async with tenant_session(str(desk.org), str(desk.user)) as s:
            assert 1 == await memory_svc.gdpr_erase(
                s,
                org_id=desk.org,
                actor_id=desk.user,
                source_kind="manual",
                source_id="a book",
            )
            erased.set()
            await commit.wait()

    erasing = asyncio.create_task(erase())
    await erased.wait()
    writing = asyncio.create_task(desk.assistant_writes(f"{_SAME} two"))
    await asyncio.sleep(1.0)
    assert not writing.done()
    commit.set()
    await erasing
    second = await asyncio.wait_for(writing, timeout=60)
    assert second.merged_into is None
    assert second.blob.id != first.blob.id
