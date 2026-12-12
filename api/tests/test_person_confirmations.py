"""An act reserved to a person, proposed over MCP and confirmed by the
person (task 6568cd4d, migration 0077), against the real app.

An MCP caller may be the person asking through a model or an agent on its
own. The act's tool writes it down and answers ``pending`` with a link; the
person reads it on ``GET /confirmations/{id}`` and confirms it on ``POST
/confirmations/confirm`` in their own session; it runs then, as theirs, and
the row keeps who proposed it. Each attack the design has to stop is a test
here, measured at the door a caller would use:

* confirming with an agent token, or from an MCP session: refused;
* confirming a request twice, or past its time: refused;
* confirming with arguments other than the ones shown: refused;
* confirming after what the act touches changed: refused;
* another person, another workspace, a person who left the workspace:
  refused;
* the database alone refuses a decision from a model's session, a second
  decision, and any change to the arguments.

Mutants, each run against these tests and ``test_caller_kind_stdio`` on
2026-12-08 and reverted; each fails exactly the test named:

* the person check of ``_for_decision`` removed:
  ``test_an_mcp_session_does_not_confirm`` (the trigger still refuses, with
  a database error instead of the code); removed together with the
  trigger's person check, the same test, and the stdio session confirms;
* ``person_id != actor_id`` removed: ``test_another_person_does_not_confirm``;
* the expiry check of ``_for_decision`` removed:
  ``test_an_expired_confirmation_is_refused``;
* the digest comparison removed: ``test_other_arguments_are_refused``;
* the state comparison removed: ``test_a_changed_object_is_refused``;
* the trigger's "decided once" removed: ``test_a_confirmation_is_used_once``
  (the second decision of the database test goes through).

One survives: the membership check of ``_for_decision`` removed, every test
passes, because the REST door refuses a person who left the workspace
before the service runs. It stays as the service's own guard.

The verification of 2026-12-09 (``test_person_confirmations_verify``) found
four more, corrected the same day; each mutant was run against that file,
this one and ``test_caller_kind_stdio`` and reverted, and each fails exactly
the test named:

* the advisory lock of ``_tell_the_person`` removed:
  ``test_the_cap_holds_when_proposals_arrive_together`` (20 at once);
* the trigger's ``proposed_by_identity_id`` assignment removed:
  ``test_the_database_writes_every_proposer_column``;
* ``describe`` skipping ``False`` again:
  ``test_every_argument_the_act_runs_with_is_shown``;
* the stdio registry given the HTTP instructions again:
  ``test_the_stdio_instructions_name_only_tools_stdio_lists``.

The second verification (``test_person_confirmations_verify_r2``) found that
an id inside an argument's items escaped the registry's check; each mutant
was run against that file and this one on 2026-12-11 and reverted:

* ``describe`` not naming the objects inside ``states``:
  ``test_a_workflows_states_are_named_and_compared_one_by_one`` and the
  verification's ``test_a_workflows_states_are_shown_by_name_not_bare_id``;
* ``state`` skipping a target inside an argument's items: the first, on the
  409.

``test_a_model_on_stdio_does_not_confirm_its_own_proposal`` passes and
proves nothing: its 403 is ``economics.owner_only`` (no owner role header),
not a refusal of the model. With the owner header the same confirmation
answers 200; that is the open limit of docs/adr/0066's amendment.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import AsyncClient
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests_helpers import (
    SoftwareAuthenticator,
    StepUpTransport,
    as_agent,
    confirm_with_passkey,
    register_passkey,
    stdio_agent,
)

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import memberships as members_svc
from mycelium_core.services import person_confirmations as svc
from mycelium_mcp import server
from mycelium_mcp.tools_person_acts import TOOLS


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


class _Person:
    def __init__(self, c: AsyncClient, su: dict[str, Any]) -> None:
        self.c = c
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.email: str = su["email"]
        self.user_id = uuid.UUID(su["user_id"])
        self._agent_tokens: dict[str, str] = {}
        self.passkey: SoftwareAuthenticator | None = None

    async def model_token(self, org: str) -> str:
        """The agent token a stdio process of this person's reads, in
        ``org``: since 2026-12-09 stdio holds no session token of theirs."""
        if org not in self._agent_tokens:
            self._agent_tokens[org] = await stdio_agent(self.token, org)
        return self._agent_tokens[org]

    def h(self, org: str | None = None, role: str | None = None) -> dict[str, str]:
        out = {"Authorization": f"Bearer {self.token}", "X-Workspace-Id": org or self.org}
        if role is not None:
            out["X-Workspace-Role"] = role
        return out


async def _signup(c: AsyncClient) -> _Person:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    r = await c.post(
        "/auth/signup",
        json={"email": email, "password": "pw-strong-123", "workspace_name": "CONFIRM"},
    )
    assert r.status_code == 200, r.text
    return _Person(c, {**r.json(), "email": email})


async def _task(p: _Person, org: str | None = None) -> dict[str, Any]:
    r = await p.c.post("/tasks", headers=p.h(org), json={"title": "the budgeted one"})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def _model(p: _Person, tool: str, org: str | None, **args: Any) -> Any:
    """A tool called over stdio by a model with an agent token of ``p``'s,
    in ``org`` (``p``'s own when None)."""
    async with as_agent(await p.model_token(org or p.org)):
        return await TOOLS[tool](token="", org_id="", **args)


async def _propose_budget(p: _Person, task_id: str, org: str | None = None) -> dict[str, Any]:
    """Over stdio: a model with an agent token of the person's."""
    out: dict[str, Any] = await _model(
        p, "set_task_budget", org or p.org, task_id=task_id, tokens=1000
    )
    assert out["status"] == "pending", out
    return out


async def _show(p: _Person, cid: str, org: str | None = None) -> Any:
    return await p.c.get(f"/confirmations/{cid}", headers=p.h(org))


async def _confirm(p: _Person, cid: str, digest: str, org: str | None = None) -> Any:
    # The acts proposed here set a budget, whose tokens and credits are the
    # owner's to write (docs/adr/0109): the person confirms acting as owner.
    # The web app sends member until an owner switches up, as for every
    # owner's act, and the refusal says the role the request acted as. A
    # request asks for at most its membership, so this changes nothing for a
    # person who is not the owner.
    #
    # Since 2026-12-11 a confirmation is signed with a passkey (docs/adr/0112):
    # the person registers one the first time, and the confirmation is made
    # as the web app's page makes it, challenge then assertion.
    if p.passkey is None:
        p.passkey = await register_passkey(p.c, p.h(org), "pw-strong-123")
    return await confirm_with_passkey(p.c, p.h(org, role="owner"), cid, digest, p.passkey)


def _as_superuser(stmt: str, params: dict[str, Any]) -> None:
    """Outside the application role and its triggers: a test moving the
    clock, which nothing in the application can do."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as c:
            c.execute(text("SET LOCAL session_replication_role = replica"))
            c.execute(text(stmt), params)
    finally:
        engine.dispose()


def _client() -> AsyncClient:
    return AsyncClient(transport=StepUpTransport(app), base_url="http://t")


# ----- the path that works ---------------------------------------------------


async def test_a_model_proposes_and_the_person_confirms() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        assert prop["confirm_url"].endswith(
            f"/confirmations/{prop['confirmation_id']}?workspace={p.org}"
        )
        # Nothing happened yet.
        r = await c.get("/tasks/escalations", headers=p.h(), params={"task_id": task["id"]})
        shown = (await _show(p, prop["confirmation_id"])).json()
        assert shown["status"] == "pending"
        assert shown["operation"] == "tasks.set_budget"
        assert shown["proposed_by"].startswith("agent token 'stdio-")
        by_name = {f["name"]: f for f in shown["fields"]}
        assert by_name["task_id"]["objects"] == [{"id": task["id"], "label": "the budgeted one"}]
        assert by_name["tokens"]["value"] == "1000"
        listed = (await c.get("/confirmations", headers=p.h())).json()
        assert prop["confirmation_id"] in {x["id"] for x in listed["confirmations"]}

        r = await _confirm(p, prop["confirmation_id"], shown["params_digest"])
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "confirmed"
        assert r.json()["result"]["tokens"] == 1000
        st = await _model(p, "confirmation_status", p.org, confirmation_id=prop["confirmation_id"])
        assert st["status"] == "confirmed"
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
        row = await svc.get(
            s,
            org_id=uuid.UUID(p.org),
            person_id=p.user_id,
            confirmation_id=uuid.UUID(prop["confirmation_id"]),
        )
        assert row.proposed_by_kind == "mcp_token"
        logged = (
            (
                await s.execute(
                    text(
                        "SELECT action FROM activity_log WHERE entity = 'person_confirmation' "
                        "AND entity_id = :i ORDER BY ts"
                    ),
                    {"i": row.id},
                )
            )
            .scalars()
            .all()
        )
    assert list(logged) == ["proposed", "confirmed"]


async def test_the_erasure_waits_for_the_person() -> None:
    """The attack of the earlier round, rewritten: a model holding the
    person's session asks to erase a note. The note is still there until
    the person confirms, and gone after."""
    async with _client() as c:
        p = await _signup(c)
        note = (await c.post("/notes", headers=p.h(), json={"kind": "text", "text": "x"})).json()
        prop = await _model(p, "gdpr_erase_note", p.org, note_id=note["id"])
        assert prop["status"] == "pending"
        assert (await c.get(f"/notes/{note['id']}", headers=p.h())).status_code == 200
        shown = (await _show(p, prop["confirmation_id"])).json()
        r = await _confirm(p, prop["confirmation_id"], shown["params_digest"])
        assert r.status_code == 200, r.text
        assert (await c.get(f"/notes/{note['id']}", headers=p.h())).status_code == 404


async def test_a_declined_proposal_does_nothing_and_is_spent() -> None:
    async with _client() as c:
        p = await _signup(c)
        note = (await c.post("/notes", headers=p.h(), json={"kind": "text", "text": "x"})).json()
        prop = await _model(p, "gdpr_erase_note", p.org, note_id=note["id"])
        r = await c.post(
            "/confirmations/decline",
            headers=p.h(),
            json={"confirmation_id": prop["confirmation_id"]},
        )
        assert r.status_code == 200 and r.json()["status"] == "declined", r.text
        shown = (await _show(p, prop["confirmation_id"])).json()
        r = await _confirm(p, prop["confirmation_id"], shown["params_digest"])
        assert r.status_code == 409 and r.json()["code"] == MessageCode.CONFIRMATION_DECIDED
        assert (await c.get(f"/notes/{note['id']}", headers=p.h())).status_code == 200


async def test_a_workflow_with_nothing_to_touch_is_proposed_and_created() -> None:
    """``workflows.create`` names no object it touches (``targets=()``)."""
    async with _client() as c:
        p = await _signup(c)
        prop = await _model(
            p,
            "create_workflow",
            p.org,
            name="proposed",
            states=[
                {"name": "a", "ord": 0, "is_initial": True},
                {"name": "b", "ord": 1, "is_terminal": True},
            ],
            transitions=[("a", "b")],
        )
        names = {w["name"] for w in (await c.get("/workflows", headers=p.h())).json()}
        assert "proposed" not in names
        shown = (await _show(p, prop["confirmation_id"])).json()
        r = await _confirm(p, prop["confirmation_id"], shown["params_digest"])
        assert r.status_code == 200, r.text
        names = {w["name"] for w in (await c.get("/workflows", headers=p.h())).json()}
        assert "proposed" in names


async def test_a_workflows_states_are_named_and_compared_one_by_one() -> None:
    """``workflows.update`` names each existing state by id inside
    ``states`` (``Target("workflow_states", "states.id")``): the person reads
    the state's name, not its id, and a change to that state after the
    proposal refuses the confirmation (second verification of 6568cd4d: the
    page showed a bare uuid, and a state was not compared at all)."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/workflows",
            headers=p.h(role="owner"),
            json={
                "name": "w",
                "states": [
                    {"name": "first", "ord": 0, "is_initial": True},
                    {"name": "last", "ord": 1, "is_terminal": True},
                ],
                "transitions": [{"from_state": "first", "to_state": "last"}],
            },
        )
        assert r.status_code == 200, r.text
        wf = r.json()
        states = (await c.get(f"/workflows/{wf['id']}/states", headers=p.h())).json()
        ids = {s["name"]: s["id"] for s in states}
        prop = await _model(
            p,
            "update_workflow",
            p.org,
            workflow_id=wf["id"],
            name="w",
            # The two states swap names: readable only if the page names
            # each state by what it is now.
            states=[
                {"id": ids["first"], "name": "last", "ord": 0, "is_initial": True},
                {"id": ids["last"], "name": "first", "ord": 1, "is_terminal": True},
            ],
            transitions=[("last", "first")],
        )
        shown = (await _show(p, prop["confirmation_id"])).json()
        value = next(f["value"] for f in shown["fields"] if f["name"] == "states")
        assert ids["first"] not in value and ids["last"] not in value, value
        items = value.split("; ")
        assert any("id: first," in i and "name: last" in i for i in items), value
        assert any("id: last," in i and "name: first" in i for i in items), value
        # A change to the state alone, past the triggers, as another
        # writer's would land: its version moves, its workflow's does not.
        _as_superuser(
            "UPDATE workflow_states SET description = 'changed', version = version + 1 "
            "WHERE id = :i",
            {"i": uuid.UUID(ids["last"])},
        )
        r = await _confirm(p, prop["confirmation_id"], shown["params_digest"])
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.CONFIRMATION_TARGET_CHANGED
        assert r.json()["params"]["table"] == "workflow_states", r.json()


# ----- who may confirm -------------------------------------------------------


async def test_an_agent_token_does_not_confirm() -> None:
    """It may propose, over HTTP MCP, and the proposal is the person's to
    confirm; the confirmation routes refuse it."""
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/agent-tokens", headers=p.h(role="owner"), json={"name": "cli", "scope": "cli"}
        )
        raw = r.json()["raw"]
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": p.org}
        task = await _task(p)
        async with as_agent(raw):
            prop = await TOOLS["set_task_budget"](token="", org_id="", task_id=task["id"], tokens=5)
        assert prop["status"] == "pending"
        shown = (await _show(p, prop["confirmation_id"])).json()
        assert "agent token 'cli'" in shown["proposed_by"]
        for path, body in (
            (
                "/confirmations/confirm",
                {
                    "confirmation_id": prop["confirmation_id"],
                    "params_digest": shown["params_digest"],
                },
            ),
            ("/confirmations/decline", {"confirmation_id": prop["confirmation_id"]}),
        ):
            r = await c.post(path, headers=agent, json=body)
            assert r.status_code == 403, r.text
        r = await c.get(f"/confirmations/{prop['confirmation_id']}", headers=agent)
        assert r.status_code == 403, r.text
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "pending"


async def test_an_mcp_session_does_not_confirm() -> None:
    """No MCP tool confirms (``test_caller_kind_stdio``); and the service,
    reached from a stdio session, refuses it, as does the database."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
    cid = uuid.UUID(prop["confirmation_id"])
    with pytest.raises(ForbiddenError) as refused:
        async with as_agent(await p.model_token(p.org)), server._tenant() as (s, o, u):
            await svc.confirm(
                s,
                org_id=o,
                actor_id=u,
                confirmation_id=cid,
                params_digest=digest,
                challenge_id=None,
                assertion=None,
            )
    assert refused.value.code == MessageCode.CONFIRMATION_PERSON_ONLY
    with pytest.raises(DBAPIError, match="decided by a person"):
        async with as_agent(await p.model_token(p.org)), server._tenant() as (s, _o, _u):
            await s.execute(
                text("UPDATE person_confirmations SET outcome = 'confirmed' WHERE id = :i"),
                {"i": cid},
            )


async def test_another_person_does_not_confirm() -> None:
    async with _client() as c:
        p = await _signup(c)
        other = await _signup(c)
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await members_svc.add_member(
                s, org_id=uuid.UUID(p.org), actor_id=p.user_id, email=other.email, role="owner"
            )
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
        # Not even shown to them.
        assert (await _show(other, prop["confirmation_id"], p.org)).status_code == 404
        r = await _confirm(other, prop["confirmation_id"], digest, p.org)
        assert r.status_code == 403 and r.json()["code"] == MessageCode.CONFIRMATION_NOT_YOURS
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "pending"


async def test_another_workspace_does_not_confirm() -> None:
    """The same person, with the proposal's id, from another workspace of
    theirs: the row is not there."""
    async with _client() as c:
        p = await _signup(c)
        other = await _signup(c)
        async with tenant_session(other.org, str(other.user_id), actor_kind="human_api") as s:
            await members_svc.add_member(
                s, org_id=uuid.UUID(other.org), actor_id=other.user_id, email=p.email, role="member"
            )
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
        r = await _confirm(p, prop["confirmation_id"], digest, other.org)
        assert r.status_code == 404 and r.json()["code"] == MessageCode.CONFIRMATION_NOT_FOUND
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "pending"


async def test_a_person_who_left_the_workspace_does_not_confirm() -> None:
    """Proposed while a member; the person is removed; the confirmation does
    not run, and the act is not done."""
    async with _client() as c:
        owner = await _signup(c)
        p = await _signup(c)
        async with tenant_session(owner.org, str(owner.user_id), actor_kind="human_api") as s:
            await members_svc.add_member(
                s, org_id=uuid.UUID(owner.org), actor_id=owner.user_id, email=p.email, role="member"
            )
        note = (
            await c.post("/notes", headers=p.h(owner.org), json={"kind": "text", "text": "x"})
        ).json()
        prop = await _model(p, "gdpr_erase_note", owner.org, note_id=note["id"])
        digest = (await _show(p, prop["confirmation_id"], owner.org)).json()["params_digest"]
        async with tenant_session(owner.org, str(owner.user_id), actor_kind="human_api") as s:
            await members_svc.remove_member(
                s, org_id=uuid.UUID(owner.org), actor_id=owner.user_id, target_user_id=p.user_id
            )
        r = await _confirm(p, prop["confirmation_id"], digest, owner.org)
        assert r.status_code in (401, 403, 404), r.text
        assert (await c.get(f"/notes/{note['id']}", headers=owner.h())).status_code == 200


async def test_a_proposal_its_person_could_not_confirm_is_not_made() -> None:
    """A member proposing a budget: the act is the owner's (docs/adr/0109), so
    no confirmation of this person could ever run it. The proposal is refused
    with the act's own refusal and nothing is written for the person to read.
    Observed failing on the integration of 2.6 at 324e11ad (CI 48176471724):
    the proposal answered pending, and the sweep of economic writes counted
    it as accepted for the guest, the member and the accountable member."""
    async with _client() as c:
        owner = await _signup(c)
        p = await _signup(c)
        async with tenant_session(owner.org, str(owner.user_id), actor_kind="human_api") as s:
            await members_svc.add_member(
                s, org_id=uuid.UUID(owner.org), actor_id=owner.user_id, email=p.email, role="member"
            )
        task = await _task(owner)
        with pytest.raises(ForbiddenError) as refused:
            await _model(p, "set_task_budget", owner.org, task_id=task["id"], tokens=1000)
        assert refused.value.code == MessageCode.ECONOMICS_OWNER_ONLY
        listed = (await c.get("/confirmations", headers=p.h(owner.org))).json()
        assert listed["confirmations"] == []


# ----- what is confirmed -----------------------------------------------------


async def test_a_confirmation_is_used_once() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
        assert (await _confirm(p, prop["confirmation_id"], digest)).status_code == 200
        r = await _confirm(p, prop["confirmation_id"], digest)
        assert r.status_code == 409 and r.json()["code"] == MessageCode.CONFIRMATION_DECIDED
    with pytest.raises(DBAPIError, match="decided once"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text("UPDATE person_confirmations SET outcome = 'declined' WHERE id = :i"),
                {"i": uuid.UUID(prop["confirmation_id"])},
            )


async def test_an_expired_confirmation_is_refused() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
        _as_superuser(
            "UPDATE person_confirmations SET expires_at = now() - interval '1 second' "
            "WHERE id = :i",
            {"i": prop["confirmation_id"]},
        )
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "expired"
        r = await _confirm(p, prop["confirmation_id"], digest)
        assert r.status_code == 409 and r.json()["code"] == MessageCode.CONFIRMATION_EXPIRED
        listed = (await c.get("/confirmations", headers=p.h())).json()
        assert prop["confirmation_id"] not in {x["id"] for x in listed["confirmations"]}


async def test_other_arguments_are_refused() -> None:
    """The person confirms the arguments they were shown, by their digest;
    a digest of any other arguments is refused. And the arguments of a
    proposal cannot be changed once made: the application role has no
    privilege on them."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        other = svc.digest(
            {"task_id": task["id"], "tokens": 999999, "credits": None, "seconds": None}
        )
        r = await _confirm(p, prop["confirmation_id"], other)
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.CONFIRMATION_ARGUMENTS_CHANGED
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "pending"
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text("UPDATE person_confirmations SET params = '{}'::jsonb WHERE id = :i"),
                {"i": uuid.UUID(prop["confirmation_id"])},
            )
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text("DELETE FROM person_confirmations WHERE id = :i"),
                {"i": uuid.UUID(prop["confirmation_id"])},
            )


async def test_a_changed_object_is_refused() -> None:
    """The task is renamed after the proposal: what the person would confirm
    is not what was proposed."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        digest = (await _show(p, prop["confirmation_id"])).json()["params_digest"]
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=p.h(),
            json={"expected_version": task["version"], "title": "another one"},
        )
        assert r.status_code == 200, r.text
        r = await _confirm(p, prop["confirmation_id"], digest)
        assert r.status_code == 409, r.text
        body = r.json()
        assert body["code"] == MessageCode.CONFIRMATION_TARGET_CHANGED
        assert (await _show(p, prop["confirmation_id"])).json()["status"] == "pending"


async def test_the_proposer_is_the_session_never_an_argument() -> None:
    """The proposer columns are written by the database from the inserting
    session: a value the application sends is overwritten."""
    async with _client() as c:
        p = await _signup(c)
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_stdio") as s:
        cid = (
            await s.execute(
                text(
                    "INSERT INTO person_confirmations (id, org_id, person_id, operation, params, "
                    "params_digest, targets, proposed_by_kind, expires_at, outcome, decided_at) "
                    "VALUES (gen_random_uuid(), :o, :u, 'tasks.set_budget', '{}', 'x', '[]', "
                    "'human_api', now() + interval '10 years', 'confirmed', now()) "
                    "RETURNING id"
                ),
                {"o": uuid.UUID(p.org), "u": p.user_id},
            )
        ).scalar_one()
        row = (
            await s.execute(
                text(
                    "SELECT proposed_by_kind, expires_at - created_at, outcome "
                    "FROM person_confirmations WHERE id = :i"
                ),
                {"i": cid},
            )
        ).one()
    assert row[0] == "human_stdio"
    assert row[1].total_seconds() == 30 * 60
    assert row[2] is None


# ----- the person hears of it ------------------------------------------------


async def test_the_person_is_told_with_the_link_and_not_flooded() -> None:
    """A proposal queues a message on each channel that reaches the person,
    with the link; past ``NOTIFY_PER_HOUR`` the proposal is still written
    and listed, and nothing more is sent."""
    from mycelium_core.models.notification import (
        Notification,
        NotificationChannelKind,
        NotificationPref,
    )

    async with _client() as c:
        p = await _signup(c)
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            s.add(
                NotificationPref(
                    org_id=uuid.UUID(p.org),
                    user_id=p.user_id,
                    channel=NotificationChannelKind.telegram,
                    enabled=True,
                    target="123456",
                )
            )
        task = await _task(p)
        props = [await _propose_budget(p, task["id"]) for _ in range(svc.NOTIFY_PER_HOUR + 2)]
        listed = (await c.get("/confirmations", headers=p.h())).json()["confirmations"]
        assert {x["confirmation_id"] for x in props} <= {x["id"] for x in listed}
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
        sent = (
            (
                await s.execute(
                    sa.select(Notification).where(
                        Notification.user_id == p.user_id,
                        Notification.kind == svc.NOTIFICATION_KIND,
                    )
                )
            )
            .scalars()
            .all()
        )
    # Telegram, and every other channel signup turned on, each capped.
    per_channel: dict[NotificationChannelKind, int] = {}
    for n in sent:
        per_channel[n.channel] = per_channel.get(n.channel, 0) + 1
    assert per_channel[NotificationChannelKind.telegram] == svc.NOTIFY_PER_HOUR
    assert set(per_channel.values()) == {svc.NOTIFY_PER_HOUR}, per_channel
    assert any(props[0]["confirm_url"] in n.body for n in sent)
