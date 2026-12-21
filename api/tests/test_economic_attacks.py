"""Attacks on the owner's rule that a field sweep does not see (docs/adr/0109).

``test_economic_sweep.py`` looks for economic values in what a read
returns. These look at what a refusal, an error or a side channel says: the
state of an invoice told apart by the error a credit note gets, a payment
connector event told apart by 404 against 403, the balance inside an
"insufficient credits" error, the credits of a metered call, the garden's
spend, and the "act as" lever raising a role instead of lowering it.

Observed failing first, on 2.6 before this change (8d8d3452): a member's
credit note on the owner's draft got 409 ``invoice.credit_note_parent_invalid``
and on a random id 404, where both now get 403 ``economics.owner_only``; a
guest got 200 from ``GET /garden/health`` with ``autonomous_spend_today``;
a member read a connector event's payload with 404 for an unknown event and
the payload for a known one.
"""

from __future__ import annotations

import uuid
from decimal import Decimal
from typing import Any

import pytest
from httpx import AsyncClient
from test_economic_reads import (  # type: ignore[import-not-found]
    _as_mcp,
    _Person,
    _workspace,
    http,  # noqa: F401  (a fixture)
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import DomainError, ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import billing
from mycelium_mcp import server as mcp_server

OWNER_ONLY = "economics.owner_only"


def _refusal(r: Any) -> tuple[int, str]:
    return r.status_code, r.json().get("code")


# --- state oracles: the answer must not depend on what was named -------------


@pytest.mark.parametrize("who", ["guest", "member"])
async def test_a_credit_note_says_nothing_about_the_invoice_it_names(
    http: AsyncClient,  # noqa: F811
    who: str,
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    real = await http.post(
        "/invoices/credit-note", headers=person.headers, json={"parent_invoice_id": w.invoice_id}
    )
    fake = await http.post(
        "/invoices/credit-note",
        headers=person.headers,
        json={"parent_invoice_id": str(uuid.uuid4())},
    )
    assert _refusal(real) == _refusal(fake) == (403, OWNER_ONLY)

    def without_id(r: Any) -> dict[str, Any]:
        return {k: v for k, v in r.json().items() if k != "correlation_id"}

    assert without_id(real) == without_id(fake)


_V1 = {"expected_version": 1}


@pytest.mark.parametrize(
    ("method", "suffix", "body", "query"),
    [
        ("post", "/transmit", _V1, None),
        ("post", "/paid", None, _V1),
        ("patch", "", {**_V1, "notes": "x"}, None),
        ("post", "/trash", None, _V1),
        ("post", "/lines", {**_V1, "description": "x", "unit_price": "1"}, None),
        ("delete", "", None, _V1),
        ("get", "/preview", None, None),
    ],
)
async def test_an_invoice_write_refuses_a_member_before_it_looks(
    http: AsyncClient,  # noqa: F811
    method: str,
    suffix: str,
    body: dict[str, Any] | None,
    query: dict[str, int] | None,
) -> None:
    """Existence and state are what a member learns from 404 against 409:
    the refusal comes first, for a real draft and for an id that is nothing."""
    w = await _workspace(http)
    h = w.member.headers
    answers = []
    for inv in (w.invoice_id, str(uuid.uuid4())):
        kw: dict[str, Any] = {"headers": h}
        if body is not None:
            kw["json"] = body
        if query is not None:
            kw["params"] = query
        r = await http.request(method.upper(), f"/invoices/{inv}{suffix}", **kw)
        answers.append(_refusal(r))
    assert answers == [(403, OWNER_ONLY), (403, OWNER_ONLY)]


@pytest.mark.parametrize(
    "suffix",
    [
        "/events/{e}/payload",
        "/events/{e}/dry-run-xml",
        "/deliveries",
    ],
)
async def test_a_payment_connector_read_refuses_a_member_before_it_looks(
    http: AsyncClient,  # noqa: F811
    suffix: str,
) -> None:
    w = await _workspace(http)
    issuers = (await http.get("/issuer-profiles", headers=w.owner.headers)).json()
    issuer = issuers[0]["id"]
    path = f"/issuer-profiles/{issuer}/payment-connectors/{uuid.uuid4()}" + suffix.format(
        e=uuid.uuid4()
    )
    r = await http.get(path, headers=w.member.headers)
    assert _refusal(r) == (403, OWNER_ONLY), r.text
    # The owner, on the same nonexistent ids, is told they do not exist.
    assert (await http.get(path, headers=w.owner.headers)).status_code == 404


async def test_received_invoice_outcome_and_invoice_webhooks_are_the_owners(
    http: AsyncClient,  # noqa: F811
) -> None:
    w = await _workspace(http)
    issuer = (await http.get("/issuer-profiles", headers=w.owner.headers)).json()[0]["id"]
    esito = await http.post(
        f"/received-invoices/{uuid.uuid4()}/esito-committente",
        headers=w.member.headers,
        json={"esito": "EC01"},
    )
    assert _refusal(esito) == (403, OWNER_ONLY), esito.text
    for path in (
        f"/issuer-profiles/{issuer}/webhook-endpoints",
        f"/issuer-profiles/{issuer}/webhook-endpoints/{uuid.uuid4()}/deliveries",
    ):
        r = await http.get(path, headers=w.member.headers)
        assert _refusal(r) == (403, OWNER_ONLY), (path, r.text)


# --- side channels ------------------------------------------------------------


@pytest.mark.parametrize("who", ["guest", "member", "owner"])
async def test_the_garden_does_not_carry_the_llm_spend(
    http: AsyncClient,  # noqa: F811
    who: str,
) -> None:
    w = await _workspace(http)
    person: _Person = getattr(w, who)
    r = await http.get("/garden/health", headers=person.headers)
    assert r.status_code == 200, r.text
    assert "autonomous_spend_today" not in r.json()["metrics"]


async def test_the_autonomous_budget_is_read_by_the_owner_only(
    http: AsyncClient,  # noqa: F811
) -> None:
    w = await _workspace(http)
    for who in ("guest", "member"):
        r = await http.get("/billing/autonomous-budget", headers=getattr(w, who).headers)
        assert _refusal(r) == (403, OWNER_ONLY), (who, r.text)
    own = await http.get("/billing/autonomous-budget", headers=w.owner.headers)
    assert own.status_code == 200, own.text
    assert set(own.json()) >= {"enabled", "paused", "spent_today", "cap"}
    async with _as_mcp(w.member.user_id, w.ws):
        with pytest.raises(ForbiddenError) as refused:
            tool = mcp_server.mcp._tool_manager.get_tool("billing_autonomous_budget")
            await tool.fn(token="", org_id=w.ws)
    assert refused.value.code is MessageCode.ECONOMICS_OWNER_ONLY


async def test_a_member_meters_and_does_not_read_the_credits(
    http: AsyncClient,  # noqa: F811
) -> None:
    w = await _workspace(http)
    model = f"m-{uuid.uuid4().hex[:8]}"
    card = await http.post(
        "/billing/rate-cards",
        headers=w.owner.headers,
        json={"model_id": model, "provider": "p", "credits_per_input": "0.25"},
    )
    assert card.status_code == 200, card.text
    await http.post("/billing/grant", headers=w.owner.headers, json={"amount": "100"})
    body = {"op": "chat", "model_id": model, "units_in": "8", "basis": "our_key"}
    mine = await http.post(
        "/billing/meter", headers=w.member.headers, json={**body, "operation_id": "a"}
    )
    assert mine.status_code == 200, mine.text
    assert mine.json()["credits"] is None
    owners = await http.post(
        "/billing/meter", headers=w.owner.headers, json={**body, "operation_id": "b"}
    )
    assert owners.json()["credits"] is not None


async def test_insufficient_credits_names_no_figure(http: AsyncClient) -> None:  # noqa: F811
    w = await _workspace(http)
    async with tenant_session(w.ws, w.member.user_id) as s:
        with pytest.raises(DomainError) as short:
            await billing.ensure_credits(s, org_id=uuid.UUID(w.ws), needed=Decimal("1e9"))
    assert short.value.code is MessageCode.INSUFFICIENT_CREDITS
    assert not short.value.params


def test_no_task_order_sorts_by_an_economic_value() -> None:
    """Sorting by cost would rank tasks by a value the reader may not see."""
    from typing import get_args

    from mycelium_api.schemas import TaskOrderBy

    assert not {"monetary_cost", "budget", "cost"} & set(get_args(TaskOrderBy))


# --- "act as" lowers, never raises --------------------------------------------


async def test_act_as_lowers_the_economic_capability_and_never_raises_it(
    http: AsyncClient,  # noqa: F811
) -> None:
    w = await _workspace(http)
    cap = await http.get("/workspaces/me", headers=w.owner.headers)
    await http.patch(
        "/workspaces/me/settings",
        headers=w.owner.headers,
        json={
            "expected_version": cap.json()["version"],
            "estimate_presets": cap.json()["settings"]["estimate_presets"],
            "autonomous_daily_credit_cap": 42.5,
        },
    )

    async def me(headers: dict[str, str]) -> tuple[bool, Any]:
        body = (await http.get("/workspaces/me", headers=headers)).json()
        return body["reads_economics"], body["settings"]["autonomous_daily_credit_cap"]

    # The owner asking for owner reads it.
    assert await me(w.owner.headers) == (True, 42.5)
    # The owner not asking acts as a member: lowered.
    as_user = {k: v for k, v in w.owner.headers.items() if k != "X-Workspace-Role"}
    assert await me(as_user) == (False, None)
    # A member and a guest asking for owner are clamped to what they are.
    assert await me(w.member.headers) == (False, None)
    assert await me(w.guest.headers) == (False, None)
    # And the lowered owner is refused the economic reads, not only the flag.
    assert _refusal(await http.get("/billing/autonomous-budget", headers=as_user)) == (
        403,
        OWNER_ONLY,
    )
