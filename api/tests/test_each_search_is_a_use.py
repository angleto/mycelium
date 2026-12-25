"""A search is metered once for each call (task 12347586).

The metering takes two operations with one identifier for one that was
retried. The search over REST gave every call the same one, ``search``, so an
organization was charged for the first search it ever made and for no other;
the task list of the web and the panel of the extension sent a constant of
their own. The recall of ``whoami`` had one for each credential and the
reading set of a note one for each note.

Seen failing on that code: ``test_two_searches_are_two_uses``, ``whoami`` and
the reading set recorded one use for two calls, and the schema test named
``SearchIn``.
"""

from __future__ import annotations

import inspect
import os
import re
import uuid
from collections.abc import AsyncIterator, Iterator
from pathlib import Path

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from pydantic import BaseModel

from mycelium_api import schemas
from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.services import focus_context
from mycelium_mcp.server import _PRINCIPAL, whoami

_ROOT = Path(__file__).parents[2]


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Payer:
    """A workspace where an embedding has a price, so a search leaves a
    usage record."""

    def __init__(self, c: AsyncClient, head: dict[str, str], user: str) -> None:
        self.c, self.head = c, head
        self.org, self.user = uuid.UUID(head["X-Workspace-Id"]), uuid.UUID(user)

    async def search(self, **more: str) -> None:
        r = await self.c.post("/search", headers=self.head, json={"q": "renewal"} | more)
        assert r.status_code == 200, r.text

    def uses(self) -> int:
        engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"], future=True)
        try:
            with engine.connect() as c:
                n: int = c.execute(
                    sa.text("SELECT count(*) FROM usage_record WHERE org_id = :o"),
                    {"o": self.org},
                ).scalar_one()
                return n
        finally:
            engine.dispose()


@pytest.fixture
async def payer() -> AsyncIterator[_Payer]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        r = await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "A",
            },
        )
        made = r.json()
        head = {
            "Authorization": f"Bearer {made['token']}",
            "X-Workspace-Id": made["workspace_id"],
            "X-Workspace-Role": "owner",
        }
        await c.post("/billing/grant", headers=head, json={"amount": "100"})
        card = await c.post(
            "/billing/rate-cards",
            headers=head,
            json={
                "model_id": FakeEmbedder.model_id,
                "provider": "local",
                "credits_per_input": "0.001",
            },
        )
        assert card.status_code < 300, card.text
        yield _Payer(c, head, made["user_id"])


async def test_two_searches_are_two_uses(payer: _Payer) -> None:
    before = payer.uses()
    await payer.search()
    each = payer.uses() - before
    assert each > 0
    await payer.search()
    assert payer.uses() - before == 2 * each


async def test_a_search_sent_again_under_its_identifier_is_one_use(payer: _Payer) -> None:
    before = payer.uses()
    again = uuid.uuid4().hex
    await payer.search(operation_id=again)
    each = payer.uses() - before
    assert each > 0
    await payer.search(operation_id=again)
    assert payer.uses() - before == each


async def test_two_starts_and_two_reading_sets_are_two_uses_each(payer: _Payer) -> None:
    seed, near = [
        (
            await payer.c.post(
                "/notes", headers=payer.head, json={"kind": "text", "title": t, "text": "renewal"}
            )
        ).json()["id"]
        for t in ("the seed", "beside it")
    ]
    # A reading set asks the memory only to order what is around its seed.
    linked = await payer.c.post(
        f"/notes/{seed}/links",
        headers=payer.head,
        json={"parent_note_id": seed, "child_note_id": near, "kind": "related"},
    )
    assert linked.status_code < 300, linked.text

    async def start() -> None:
        reset = _PRINCIPAL.set((payer.user, payer.org, uuid.uuid4()))
        try:
            for _ in range(2):
                await whoami("", "")
        finally:
            _PRINCIPAL.reset(reset)

    async def reading_set() -> None:
        async with tenant_session(str(payer.org), str(payer.user)) as s:
            for _ in range(2):
                await focus_context.focus_context(
                    s,
                    org_id=payer.org,
                    actor_id=payer.user,
                    seed_id=uuid.UUID(seed),
                    query="renewal",
                )

    uses = {}
    for twice in (start, reading_set):
        before = payer.uses()
        await twice()
        uses[twice.__name__] = payer.uses() - before
    assert uses == {"start": 2, "reading_set": 2}


def test_no_request_brings_an_identifier_of_its_own_by_default() -> None:
    """A default is the same for every call. A model says the identifier is
    needed, or that there is none."""
    models = [
        m
        for _, m in inspect.getmembers(schemas, inspect.isclass)
        if issubclass(m, BaseModel) and "operation_id" in m.model_fields
    ]
    assert len(models) > 5
    fields = {m.__name__: m.model_fields["operation_id"] for m in models}
    assert {n for n, f in fields.items() if not f.is_required() and f.default is not None} == set()


def test_no_client_sends_one_identifier_for_every_call() -> None:
    written = re.compile(r"operation_id: *(['\"`])(?!.*\$\{).*?\1")
    # The instrument first.
    assert written.search("operation_id: 'tasks-route-search',")
    assert not written.search("operation_id: `transcribe-${data.id}`,")
    found = [
        f"{path.relative_to(_ROOT)}: {line.strip()}"
        for client in ("web/src", "extension/src")
        for path in (_ROOT / client).rglob("*.ts*")
        for line in path.read_text().splitlines()
        if written.search(line)
    ]
    assert found == []
