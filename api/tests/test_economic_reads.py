"""Who reads the workspace's economic data (docs/adr/0100, task 2d7930d4).

The money (invoices, the balance) is the owner's; a workspace ``admin`` counts
as owner until task bfa6d24a merges the two. Time entries are the person's: an
owner reads everyone's, anyone else only their own. The rule lives in the
services, so it is checked here on the two surfaces that reach them over the
network, REST and MCP, against the real database.

Observed failing first: this file run against the services of 2.6 (afcee8a2,
before the change) fails the 8 tests that expect a refusal or a narrowed list
(a guest got 200 with the invoices and the balance, a member every person's
time entries, a guest was refused its own report) and passes the 4 owner and
admin tests, which pin what did not change.
"""

from __future__ import annotations

import csv
import io
import uuid
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from dataclasses import dataclass
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app
from mycelium_core.errors import ForbiddenError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.services.time_tracking import ReportGroup
from mycelium_mcp import server as mcp_server

_PW = "pw-strong-123"


def _email() -> str:
    return f"{uuid.uuid4().hex[:10]}@example.test"


@dataclass
class _Person:
    user_id: str
    headers: dict[str, str]


@dataclass
class _Workspace:
    ws: str
    owner: _Person
    admin: _Person
    member: _Person
    guest: _Person
    invoice_id: str
    owner_entry: str
    member_entry: str


async def _signup(c: AsyncClient) -> tuple[str, str, str, str]:
    """Email, token, user id and the person's own workspace."""
    email = _email()
    su = (await c.post("/auth/signup", json={"email": email, "password": _PW})).json()
    return email, su["token"], su["user_id"], su["workspace_id"]


async def _entry(c: AsyncClient, headers: dict[str, str], task_id: str, hour: int) -> str:
    r = await c.post(
        "/time/entries",
        headers=headers,
        json={
            "task_id": task_id,
            "started_at": f"2026-11-02T{hour:02d}:00:00+00:00",
            "ended_at": f"2026-11-02T{hour:02d}:30:00+00:00",
        },
    )
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


async def _workspace(c: AsyncClient) -> _Workspace:
    """An owner with an issuer, a client, a draft invoice and a time entry;
    an admin, a member with a time entry of its own, and a guest. Every
    person asks for ``owner``: the server clamps the request to the
    membership, so what each one gets is what its role allows."""
    _, owner_token, owner_id, ws = await _signup(c)

    def hdr(token: str) -> dict[str, str]:
        return {
            "Authorization": f"Bearer {token}",
            "X-Workspace-Id": ws,
            "X-Workspace-Role": "owner",
        }

    owner = _Person(owner_id, hdr(owner_token))
    people: dict[str, _Person] = {}
    for role in ("admin", "member", "guest"):
        email, token, uid, _ = await _signup(c)
        added = await c.post(
            "/workspaces/me/members", headers=owner.headers, json={"email": email, "role": role}
        )
        assert added.status_code in (200, 201), added.text
        people[role] = _Person(uid, hdr(token))

    issuer = await c.post(
        "/issuer-profiles",
        headers=owner.headers,
        json={
            "label": "Ditta",
            "legal_name": "Acme Srl",
            "vat_number": "01234567890",
            "address": "Via Roma 1",
            "postal_code": "00100",
            "city": "Roma",
        },
    )
    assert issuer.status_code == 200, issuer.text
    client = await c.post(
        "/clients",
        headers=owner.headers,
        json={
            "name": "Client SpA",
            "legal_name": "Client SpA",
            "country_code": "IT",
            "vat_number": "09876543210",
            "sdi_code": "ABCDEFG",
            "address": "Via Milano 2",
            "postal_code": "20100",
            "city": "Milano",
        },
    )
    assert client.status_code == 200, client.text
    inv = await c.post(
        "/invoices", headers=owner.headers, json={"client_tag_id": client.json()["id"]}
    )
    assert inv.status_code == 200, inv.text

    task = await c.post("/tasks", headers=owner.headers, json={"title": "shared work"})
    assert task.status_code in (200, 201), task.text
    task_id = task.json()["id"]
    owner_entry = await _entry(c, owner.headers, task_id, 9)
    member_entry = await _entry(c, people["member"].headers, task_id, 11)
    return _Workspace(
        ws=ws,
        owner=owner,
        admin=people["admin"],
        member=people["member"],
        guest=people["guest"],
        invoice_id=str(inv.json()["id"]),
        owner_entry=owner_entry,
        member_entry=member_entry,
    )


@pytest.fixture
async def http() -> AsyncIterator[AsyncClient]:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        yield c


@asynccontextmanager
async def _as_mcp(user_id: str, ws: str) -> AsyncIterator[None]:
    """The MCP HTTP transport's principal, as its bearer middleware publishes
    it: the person the agent token belongs to, in the workspace it names."""
    tok = mcp_server._PRINCIPAL.set((uuid.UUID(user_id), uuid.UUID(ws), None))
    try:
        yield
    finally:
        mcp_server._PRINCIPAL.reset(tok)


def _ids(rows: Any) -> set[str]:
    return {str(r["id"]) for r in rows}


# --- the money is the owner's ----------------------------------------------


@pytest.mark.parametrize("who", ["guest", "member"])
async def test_a_non_owner_is_refused_invoices_and_balance_over_rest(
    http: AsyncClient, who: str
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    for path in ("/invoices", f"/invoices/{w.invoice_id}", "/billing/balance", "/issuer-profiles"):
        r = await http.get(path, headers=person.headers)
        assert r.status_code == 403, (path, r.text)
        assert r.json()["code"] == "economics.owner_only", path


@pytest.mark.parametrize("who", ["guest", "member"])
async def test_a_non_owner_is_refused_invoices_and_balance_over_mcp(
    http: AsyncClient, who: str
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    async with _as_mcp(person.user_id, w.ws):
        with pytest.raises(ForbiddenError) as listed:
            await mcp_server.list_invoices(token="", org_id=w.ws)
        with pytest.raises(ForbiddenError) as one:
            await mcp_server.get_invoice(token="", org_id=w.ws, invoice_id=w.invoice_id)
        with pytest.raises(ForbiddenError) as bal:
            await mcp_server.billing_balance(token="", org_id=w.ws)
    for e in (listed, one, bal):
        assert e.value.code is MessageCode.ECONOMICS_OWNER_ONLY


@pytest.mark.parametrize("who", ["owner", "admin"])
async def test_the_owner_and_an_admin_read_invoices_and_balance(
    http: AsyncClient, who: str
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    listed = await http.get("/invoices", headers=person.headers)
    assert listed.status_code == 200, listed.text
    assert w.invoice_id in _ids(listed.json())
    one = await http.get(f"/invoices/{w.invoice_id}", headers=person.headers)
    assert one.status_code == 200, one.text
    bal = await http.get("/billing/balance", headers=person.headers)
    assert bal.status_code == 200, bal.text
    async with _as_mcp(person.user_id, w.ws):
        rows = await mcp_server.list_invoices(token="", org_id=w.ws)
        assert w.invoice_id in _ids(rows)
        assert "balance" in await mcp_server.billing_balance(token="", org_id=w.ws)


# --- time is the person's ----------------------------------------------------


async def test_a_member_reads_only_its_own_entries(http: AsyncClient) -> None:
    w = await _workspace(http)
    h = w.member.headers

    listed = await http.get("/time/entries", headers=h)
    assert listed.status_code == 200, listed.text
    assert _ids(listed.json()) == {w.member_entry}

    own = await http.get(f"/time/entries/{w.member_entry}", headers=h)
    assert own.status_code == 200, own.text
    # Another person's entry is answered as a missing one.
    other = await http.get(f"/time/entries/{w.owner_entry}", headers=h)
    assert other.status_code == 404, other.text
    assert other.json()["code"] == "time_entry.not_found"
    # Correcting it is the same: what a member may not read it may not touch.
    patched = await http.patch(
        f"/time/entries/{w.owner_entry}", headers=h, json={"memo": "x", "expected_version": 1}
    )
    assert patched.status_code == 404, patched.text

    # Asking for somebody else by user_id is refused, not answered with the
    # caller's own entries.
    for path in ("/time/entries", "/time/entries.csv", "/time/report/by-task"):
        r = await http.get(path, headers=h, params={"user_id": w.owner.user_id})
        assert r.status_code == 403, (path, r.text)
        assert r.json()["code"] == "time_entry.own_only", path

    csv_rows = list(
        csv.DictReader(io.StringIO((await http.get("/time/entries.csv", headers=h)).text))
    )
    assert len(csv_rows) == 1

    by_user = await http.get("/time/report", headers=h, params={"group_by": "user"})
    assert by_user.status_code == 200, by_user.text
    assert [r["seconds"] for r in by_user.json()] == [1800]
    daily = await http.get("/time/report/daily", headers=h)
    assert sum(r["seconds"] for r in daily.json()) == 1800
    by_task = await http.get("/time/report/by-task", headers=h)
    assert [r["entry_count"] for r in by_task.json()] == [1]


async def test_a_member_reads_only_its_own_entries_over_mcp(http: AsyncClient) -> None:
    w = await _workspace(http)
    async with _as_mcp(w.member.user_id, w.ws):
        rows = await mcp_server.list_time_entries(token="", org_id=w.ws)
        assert _ids(rows) == {w.member_entry}
        with pytest.raises(NotFoundError):
            await mcp_server.get_time_entry(token="", org_id=w.ws, entry_id=w.owner_entry)
        with pytest.raises(ForbiddenError) as other:
            await mcp_server.list_time_entries(token="", org_id=w.ws, user_id=w.owner.user_id)
        assert other.value.code is MessageCode.TIME_ENTRY_OWN_ONLY
        report = await mcp_server.time_report(token="", org_id=w.ws, group_by=ReportGroup.user)
        assert [r["seconds"] for r in report] == [1800]


async def test_a_guest_reading_its_own_time_is_never_refused(http: AsyncClient) -> None:
    w = await _workspace(http)
    h = w.guest.headers
    for path in ("/time/entries", "/time/entries.csv", "/time/report", "/time/report/by-task"):
        r = await http.get(path, headers=h)
        assert r.status_code == 200, (path, r.text)
    assert (await http.get("/time/entries", headers=h)).json() == []


@pytest.mark.parametrize("who", ["owner", "admin"])
async def test_the_owner_and_an_admin_read_every_persons_entries(
    http: AsyncClient, who: str
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    listed = await http.get("/time/entries", headers=person.headers)
    assert _ids(listed.json()) == {w.owner_entry, w.member_entry}
    narrowed = await http.get(
        "/time/entries", headers=person.headers, params={"user_id": w.member.user_id}
    )
    assert _ids(narrowed.json()) == {w.member_entry}
    other = await http.get(f"/time/entries/{w.member_entry}", headers=person.headers)
    assert other.status_code == 200, other.text
    by_user = await http.get("/time/report", headers=person.headers, params={"group_by": "user"})
    assert sorted(r["seconds"] for r in by_user.json()) == [1800, 1800]
    async with _as_mcp(person.user_id, w.ws):
        rows = await mcp_server.list_time_entries(token="", org_id=w.ws)
        assert _ids(rows) == {w.owner_entry, w.member_entry}


async def test_the_owner_acting_as_a_user_reads_like_one(http: AsyncClient) -> None:
    """The "act as" lever lowers what the owner reads, as it lowers what the
    owner may write: without asking for owner the request runs as a member."""
    w = await _workspace(http)
    as_user = {k: v for k, v in w.owner.headers.items() if k != "X-Workspace-Role"}
    assert (await http.get("/invoices", headers=as_user)).status_code == 403
    listed = await http.get("/time/entries", headers=as_user)
    assert _ids(listed.json()) == {w.owner_entry}
