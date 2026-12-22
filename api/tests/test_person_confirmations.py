"""An act reserved to a person, proposed over MCP and confirmed by the
person (task 6568cd4d, migration 0077; a decision request about an act since
task 564847f4, migration 0097, docs/adr/0122), against the real app.

An MCP caller may be the person asking through a model or an agent on its
own. The act's tool writes it down as a decision request with two options,
an ``act`` option that runs it and an ``answer`` option that declines it, and
answers ``pending`` with the request's link; the person reads it on ``GET
/decisions/{id}`` and answers it on ``POST /decisions/answer`` in their own
session; the act runs then, as theirs, and the row keeps who proposed it.
Each attack the design has to stop is a test here, measured at the door a
caller would use:

* answering with an agent token, or from an MCP session: refused;
* answering a request twice, or past its time: refused;
* answering a text other than the one shown, or with arguments other than
  the ones shown: refused;
* answering after what the act touches changed: refused;
* another person, another workspace, a person who left the workspace:
  refused;
* the database alone refuses an answer from a model's session, a second
  answer, and a deletion.

Mutants of the removed ``person_confirmations`` service and its triggers,
each run against these tests and ``test_caller_kind_stdio`` on 2026-12-08
and reverted; each failed exactly the test named. They name code that no
longer exists and have not been run again against ``decision_requests``,
``person_acts`` and migration 0097 (the port of task 564847f4 changed no
production code, so it could not plant them):

* the person check of ``_for_decision`` removed:
  ``test_an_mcp_session_does_not_confirm``;
* ``person_id != actor_id`` removed: ``test_another_person_does_not_confirm``;
* the expiry check removed: ``test_an_expired_confirmation_is_refused``;
* the digest comparison removed: ``test_other_arguments_are_refused``;
* the state comparison removed: ``test_a_changed_object_is_refused``;
* the trigger's "decided once" removed: ``test_a_confirmation_is_used_once``.

The verification of 2026-12-09 (``test_person_confirmations_verify``) and
the second verification (``test_person_confirmations_verify_r2``, 2026-12-11)
recorded their mutants the same way; ``describe`` not naming the objects
inside ``states``, and ``state`` skipping a target inside an argument's
items, each failed ``test_a_workflows_states_are_named_and_compared_one_by_one``.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import text
from sqlalchemy.exc import DBAPIError
from tests_helpers import as_agent, stdio_agent

from mycelium_api.main import app
from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ForbiddenError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import decision_requests as svc
from mycelium_core.services import memberships as members_svc
from mycelium_core.services import person_acts, person_notify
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


async def _show(p: _Person, did: str, org: str | None = None) -> Response:
    return await p.c.get(f"/decisions/{did}", headers=p.h(org))


def _option(shown: dict[str, Any], kind: str) -> dict[str, Any]:
    """The request's ``act`` option (Confirm) or its ``answer`` one (Decline)."""
    found: dict[str, Any] = next(o for o in shown["options"] if o["kind"] == kind)
    return found


def _fields(shown: dict[str, Any]) -> dict[str, dict[str, Any]]:
    return {f["name"]: f for f in _option(shown, "act")["act"]["fields"]}


async def _answer(
    p: _Person,
    did: str,
    digest: str,
    key: str,
    org: str | None = None,
    **extra: Any,
) -> Response:
    # The acts proposed here set a budget, whose tokens and credits are the
    # owner's to write (docs/adr/0109): the person answers acting as owner.
    # The web app sends member until an owner switches up, as for every
    # owner's act, and the refusal says the role the request acted as. A
    # request asks for at most its membership, so this changes nothing for a
    # person who is not the owner.
    return await p.c.post(
        "/decisions/answer",
        headers=p.h(org, role="owner"),
        json={"decision_id": did, "digest": digest, "key": key, **extra},
    )


async def _confirm(p: _Person, did: str, org: str | None = None) -> Response:
    """Read the request as the person does, then pick its act."""
    shown = (await _show(p, did, org)).json()
    return await _answer(p, did, shown["digest"], _option(shown, "act")["key"], org)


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
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


# ----- the path that works ---------------------------------------------------


async def test_a_model_proposes_and_the_person_confirms() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        assert prop["operation"] == "tasks.set_budget"
        assert prop["decision_url"].endswith(f"/decisions/{prop['decision_id']}?workspace={p.org}")
        assert prop["expires_at"]
        shown = (await _show(p, prop["decision_id"])).json()
        assert shown["status"] == "open"
        assert shown["subject"] == "act"
        assert shown["asked_by"].startswith("agent token \u201cstdio-")
        act = _option(shown, "act")
        assert act["act"]["operation"] == "tasks.set_budget"
        by_name = _fields(shown)
        assert by_name["task_id"]["objects"] == [
            {
                "id": task["id"],
                "label": "the budgeted one",
                "said": [{"text": "the budgeted one", "theirs": True}],
                "wait": None,
            }
        ]
        assert by_name["tokens"]["value"] == "1000"
        listed = (await c.get("/decisions", headers=p.h())).json()
        assert prop["decision_id"] in {x["id"] for x in listed["decisions"]}

        r = await _answer(p, prop["decision_id"], shown["digest"], act["key"])
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "answered"
        assert r.json()["answer"]["label"] == act["label"]
        assert r.json()["answer"]["result"]["tokens"] == 1000
        st = await _model(p, "decision_status", p.org, decision_id=prop["decision_id"])
        assert st["status"] == "answered"
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
        row = await svc.get(
            s,
            org_id=uuid.UUID(p.org),
            person_id=p.user_id,
            request_id=uuid.UUID(prop["decision_id"]),
        )
        assert row.created_by_kind == "mcp_token"
        logged = (
            (
                await s.execute(
                    text(
                        "SELECT action FROM activity_log WHERE entity = :e "
                        "AND entity_id = :i ORDER BY ts"
                    ),
                    {"e": svc.ENTITY, "i": row.id},
                )
            )
            .scalars()
            .all()
        )
    assert list(logged) == ["asked", "answered"]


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
        r = await _confirm(p, prop["decision_id"])
        assert r.status_code == 200, r.text
        assert (await c.get(f"/notes/{note['id']}", headers=p.h())).status_code == 404


async def test_a_declined_proposal_does_nothing_and_is_spent() -> None:
    async with _client() as c:
        p = await _signup(c)
        note = (await c.post("/notes", headers=p.h(), json={"kind": "text", "text": "x"})).json()
        prop = await _model(p, "gdpr_erase_note", p.org, note_id=note["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        decline = _option(shown, "answer")
        r = await _answer(p, prop["decision_id"], shown["digest"], decline["key"])
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "answered"
        assert r.json()["answer"]["label"] == decline["label"]
        assert r.json()["answer"]["result"] is None
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"])
        assert r.status_code == 409 and r.json()["code"] == MessageCode.DECISION_ALREADY_ANSWERED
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
        r = await _confirm(p, prop["decision_id"])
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
        shown = (await _show(p, prop["decision_id"])).json()
        value = _fields(shown)["states"]["value"]
        assert ids["first"] not in value and ids["last"] not in value, value
        items = value.split("; ")
        assert any("now “first”" in i and i.startswith("“last” (") for i in items), value
        assert any("now “last”" in i and i.startswith("“first” (") for i in items), value
        # A change to the state alone, past the triggers, as another
        # writer's would land: its version moves, its workflow's does not.
        _as_superuser(
            "UPDATE workflow_states SET description = 'changed', version = version + 1 "
            "WHERE id = :i",
            {"i": uuid.UUID(ids["last"])},
        )
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"])
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.DECISION_TARGET_CHANGED
        assert r.json()["params"]["table"] == "workflow_states", r.json()


async def _decided_and_closed(p: _Person) -> tuple[dict[str, Any], dict[str, Any], dict[str, str]]:
    """A task whose workflow closes it citing a person's decision, and the
    proposal of a model to decide and close it: the proposal, the task and
    the workflow's states by name."""
    owner = p.h(role="owner")
    r = await p.c.post(
        "/workflows",
        headers=owner,
        json={
            "name": "decided",
            "states": [
                {"name": "open", "ord": 0, "is_initial": True},
                {
                    "name": "dropped",
                    "ord": 1,
                    "is_terminal": True,
                    "close_evidence": "person_decision",
                },
            ],
            "transitions": [{"from_state": "open", "to_state": "dropped"}],
        },
    )
    assert r.status_code == 200, r.text
    wf = r.json()["id"]
    r = await p.c.post(f"/workflows/{wf}/default", headers=owner)
    assert r.status_code in (200, 204), r.text
    states = (await p.c.get(f"/workflows/{wf}/states", headers=p.h())).json()
    ids = {s["name"]: s["id"] for s in states}
    task = await _task(p)
    assert task["state_id"] == ids["open"], task
    prop = await _model(
        p,
        "task_decide_and_close",
        p.org,
        kind="wontfix",
        closes=[
            {
                "task_id": task["id"],
                "expected_version": task["version"],
                "state_id": ids["dropped"],
            }
        ],
        reason="superseded",
    )
    assert prop["status"] == "pending", prop
    return prop, task, ids


async def test_deciding_and_closing_is_shown_by_name_and_done_as_one_act() -> None:
    """The proposal names the task and the state by what they are called;
    confirmed, it records the decision and closes the task citing it."""
    async with _client() as c:
        p = await _signup(c)
        prop, task, ids = await _decided_and_closed(p)
        shown = (await _show(p, prop["decision_id"])).json()
        value = _fields(shown)["closes"]["value"]
        assert "the budgeted one" in value and "dropped" in value, value
        assert task["id"] not in value and ids["dropped"] not in value, value
        r = await _confirm(p, prop["decision_id"])
        assert r.status_code == 200, r.text
        now = (await c.get(f"/tasks/{task['id']}", headers=p.h())).json()
        assert now["state_id"] == ids["dropped"], now
        r = await c.get("/tasks/decisions", headers=p.h(), params={"task_id": task["id"]})
        assert [d["reason"] for d in r.json()["decisions"]] == ["superseded"], r.text


async def test_deciding_and_closing_a_task_changed_since_is_refused() -> None:
    """The task is a target: a change to it after the proposal
    refuses the confirmation, and nothing is decided."""
    async with _client() as c:
        p = await _signup(c)
        prop, task, ids = await _decided_and_closed(p)
        shown = (await _show(p, prop["decision_id"])).json()
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=p.h(),
            json={"expected_version": task["version"], "title": "renamed since"},
        )
        assert r.status_code == 200, r.text
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"])
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.DECISION_TARGET_CHANGED
        now = (await c.get(f"/tasks/{task['id']}", headers=p.h())).json()
        assert now["state_id"] == ids["open"], now
        r = await c.get("/tasks/decisions", headers=p.h(), params={"task_id": task["id"]})
        assert r.json()["decisions"] == [], r.text


# ----- who may confirm -------------------------------------------------------


async def test_an_agent_token_does_not_confirm() -> None:
    """It may propose, over HTTP MCP, and the proposal is the person's to
    answer; the decision routes refuse it, whichever option it picks."""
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
        shown = (await _show(p, prop["decision_id"])).json()
        assert "agent token \u201ccli\u201d" in shown["asked_by"]
        for kind in ("act", "answer"):
            r = await c.post(
                "/decisions/answer",
                headers=agent,
                json={
                    "decision_id": prop["decision_id"],
                    "digest": shown["digest"],
                    "key": _option(shown, kind)["key"],
                },
            )
            assert r.status_code == 403, r.text
        r = await c.get(f"/decisions/{prop['decision_id']}", headers=agent)
        assert r.status_code == 403, r.text
        r = await c.get("/decisions", headers=agent)
        assert r.status_code == 403, r.text
        assert (await _show(p, prop["decision_id"])).json()["status"] == "open"


async def test_an_mcp_session_does_not_confirm() -> None:
    """No MCP tool answers (``test_caller_kind_stdio``); and the service,
    reached from a stdio session, refuses it, as does the database."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
    did = uuid.UUID(prop["decision_id"])
    key = _option(shown, "act")["key"]
    with pytest.raises(ForbiddenError) as refused:
        async with as_agent(await p.model_token(p.org)), server._tenant() as (s, o, u):
            await svc.answer(
                s, org_id=o, actor_id=u, request_id=did, digest=shown["digest"], key=key
            )
    assert refused.value.code == MessageCode.DECISION_PERSON_ONLY
    with pytest.raises(DBAPIError, match="answered by a person, in their own session"):
        async with as_agent(await p.model_token(p.org)), server._tenant() as (s, _o, _u):
            await s.execute(
                text(
                    "UPDATE decision_requests SET state = 'answered', answered_via = 'option', "
                    "answer_key = :k, channel = 'person_session' WHERE id = :i"
                ),
                {"i": did, "k": key},
            )


async def test_another_person_does_not_confirm() -> None:
    """Another member of the workspace, its owner even, with the request's
    id and digest: someone else's request reads as absent (404, not 403,
    since migration 0097: who it asks is not theirs to learn)."""
    async with _client() as c:
        p = await _signup(c)
        other = await _signup(c)
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await members_svc.add_member(
                s, org_id=uuid.UUID(p.org), actor_id=p.user_id, email=other.email, role="owner"
            )
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        # Not even shown to them.
        assert (await _show(other, prop["decision_id"], p.org)).status_code == 404
        r = await _answer(
            other, prop["decision_id"], shown["digest"], _option(shown, "act")["key"], p.org
        )
        assert r.status_code == 404 and r.json()["code"] == MessageCode.DECISION_NOT_FOUND
        assert (await _show(p, prop["decision_id"])).json()["status"] == "open"


async def test_another_workspace_does_not_confirm() -> None:
    """The same person, with the request's id, from another workspace of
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
        shown = (await _show(p, prop["decision_id"])).json()
        r = await _answer(
            p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"], other.org
        )
        assert r.status_code == 404 and r.json()["code"] == MessageCode.DECISION_NOT_FOUND
        assert (await _show(p, prop["decision_id"])).json()["status"] == "open"


async def test_a_person_who_left_the_workspace_does_not_confirm() -> None:
    """Proposed while a member; the person is removed; the answer does not
    run, and the act is not done."""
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
        shown = (await _show(p, prop["decision_id"], owner.org)).json()
        async with tenant_session(owner.org, str(owner.user_id), actor_kind="human_api") as s:
            await members_svc.remove_member(
                s, org_id=uuid.UUID(owner.org), actor_id=owner.user_id, target_user_id=p.user_id
            )
        r = await _answer(
            p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"], owner.org
        )
        assert r.status_code in (401, 403, 404), r.text
        assert (await c.get(f"/notes/{note['id']}", headers=owner.h())).status_code == 200


async def test_a_proposal_its_person_could_not_confirm_is_not_made() -> None:
    """A member proposing a budget: the act is the owner's (docs/adr/0109), so
    no answer of this person could ever run it. The proposal is refused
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
        listed = (await c.get("/decisions", headers=p.h(owner.org))).json()
        assert listed["decisions"] == []


# ----- what is confirmed -----------------------------------------------------


async def test_a_confirmation_is_used_once() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        key = _option(shown, "act")["key"]
        assert (await _answer(p, prop["decision_id"], shown["digest"], key)).status_code == 200
        r = await _answer(p, prop["decision_id"], shown["digest"], key)
        assert r.status_code == 409 and r.json()["code"] == MessageCode.DECISION_ALREADY_ANSWERED
        assert r.json()["params"]["answer"] == _option(shown, "act")["label"], r.json()
    with pytest.raises(DBAPIError, match="answered once"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text("UPDATE decision_requests SET answer_key = :k WHERE id = :i"),
                {"i": uuid.UUID(prop["decision_id"]), "k": _option(shown, "answer")["key"]},
            )


async def test_an_expired_confirmation_is_refused() -> None:
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        _as_superuser(
            "UPDATE decision_requests SET expires_at = now() - interval '1 second' WHERE id = :i",
            {"i": prop["decision_id"]},
        )
        assert (await _show(p, prop["decision_id"])).json()["status"] == "expired"
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"])
        assert r.status_code == 409 and r.json()["code"] == MessageCode.DECISION_EXPIRED
        listed = (await c.get("/decisions", headers=p.h())).json()
        assert prop["decision_id"] not in {x["id"] for x in listed["decisions"]}
    # The database refuses it too, whoever asks it to.
    with pytest.raises(DBAPIError, match="past its time"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text(
                    "UPDATE decision_requests SET state = 'answered', answered_via = 'option', "
                    "answer_key = :k, channel = 'person_session' WHERE id = :i"
                ),
                {"i": uuid.UUID(prop["decision_id"]), "k": _option(shown, "act")["key"]},
            )


async def test_other_arguments_are_refused() -> None:
    """The person answers the text they were shown, by its digest; a digest
    of any other text is refused with the current one. Arguments other than
    the ones shown are refused too: the act declares no argument the person
    may change. And a request cannot be deleted: the application role has
    no privilege to."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        key = _option(shown, "act")["key"]
        r = await _answer(p, prop["decision_id"], "0" * 64, key)
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.DECISION_DIGEST_MISMATCH
        assert r.json()["params"]["current"]["digest"] == shown["digest"], r.json()
        r = await _answer(p, prop["decision_id"], shown["digest"], key, params={"tokens": 999999})
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.DECISION_ARGUMENTS_CHANGED
        assert (await _show(p, prop["decision_id"])).json()["status"] == "open"
    with pytest.raises(DBAPIError, match="permission denied"):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text("DELETE FROM decision_requests WHERE id = :i"),
                {"i": uuid.UUID(prop["decision_id"])},
            )


async def test_the_arguments_of_a_proposal_cannot_be_changed_under_its_digest() -> None:
    """The database alone keeps the arguments the person reads: an open
    request's text changes only by a revision, which changes its digest, so
    an answer to the text the person read never runs other arguments. Here
    an application session rewrites the act's tokens, and its own digest,
    and leaves the request's digest as it was."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
    with pytest.raises(DBAPIError):
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            await s.execute(
                text(
                    "UPDATE decision_requests SET options = (SELECT jsonb_agg(CASE "
                    "WHEN o->>'kind' = 'act' THEN jsonb_set(jsonb_set(o, '{params,tokens}', "
                    "'999999'), '{params_digest}', to_jsonb(CAST(:d AS text))) ELSE o END) "
                    "FROM jsonb_array_elements(options) o) WHERE id = :i"
                ),
                {
                    "i": uuid.UUID(prop["decision_id"]),
                    "d": person_acts.digest(
                        {
                            "task_id": task["id"],
                            "tokens": 999999,
                            "credits": None,
                            "seconds": None,
                        }
                    ),
                },
            )


async def test_a_changed_object_is_refused() -> None:
    """The task is renamed after the proposal: what the person would confirm
    is not what was proposed."""
    async with _client() as c:
        p = await _signup(c)
        task = await _task(p)
        prop = await _propose_budget(p, task["id"])
        shown = (await _show(p, prop["decision_id"])).json()
        r = await c.patch(
            f"/tasks/{task['id']}",
            headers=p.h(),
            json={"expected_version": task["version"], "title": "another one"},
        )
        assert r.status_code == 200, r.text
        r = await _answer(p, prop["decision_id"], shown["digest"], _option(shown, "act")["key"])
        assert r.status_code == 409, r.text
        assert r.json()["code"] == MessageCode.DECISION_TARGET_CHANGED
        assert (await _show(p, prop["decision_id"])).json()["status"] == "open"


async def test_the_proposer_is_the_session_never_an_argument() -> None:
    """The proposer columns, the clock and the state are written by the
    database from the inserting session: a value the application sends is
    overwritten."""
    async with _client() as c:
        p = await _signup(c)
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_stdio") as s:
        did = (
            await s.execute(
                text(
                    "INSERT INTO decision_requests (id, org_id, person_id, subject, context, "
                    "question, options, recommended_key, recommendation, admits_other, digest, "
                    "state, answer_key, answered_via, channel, answered_at, created_by_kind, "
                    "expires_at) VALUES (gen_random_uuid(), :o, :u, 'act', 'c', 'q', "
                    '\'[{"key": "k", "kind": "answer", "label": "L", '
                    "\"consequence\": \"C\"}]', 'k', 'r', false, 'x', 'answered', 'k', "
                    "'option', 'person_session', now(), 'human_api', "
                    "now() + interval '10 years') RETURNING id"
                ),
                {"o": uuid.UUID(p.org), "u": p.user_id},
            )
        ).scalar_one()
        row = (
            await s.execute(
                text(
                    "SELECT created_by_kind, expires_at - created_at, state, answered_at "
                    "FROM decision_requests WHERE id = :i"
                ),
                {"i": did},
            )
        ).one()
    assert row[0] == "human_stdio"
    assert row[1].total_seconds() == 30 * 60
    assert row[2] == "open"
    assert row[3] is None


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
    from mycelium_core.models.telegram import TelegramLink

    async with _client() as c:
        p = await _signup(c)
        async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
            s.add(
                NotificationPref(
                    org_id=uuid.UUID(p.org),
                    user_id=p.user_id,
                    channel=NotificationChannelKind.telegram,
                    enabled=True,
                )
            )
            s.add(TelegramLink(user_id=p.user_id, chat_id=uuid.uuid4().int & 0xFFFFFFFF))
        task = await _task(p)
        props = [
            await _propose_budget(p, task["id"]) for _ in range(person_notify.NOTIFY_PER_HOUR + 2)
        ]
        listed = (await c.get("/decisions", headers=p.h())).json()["decisions"]
        assert {x["decision_id"] for x in props} <= {x["id"] for x in listed}
    async with tenant_session(p.org, str(p.user_id), actor_kind="human_api") as s:
        sent = (
            (
                await s.execute(
                    sa.select(Notification).where(
                        Notification.user_id == p.user_id,
                        Notification.kind == svc.NOTIFICATION_KIND_ACT,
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
    assert per_channel[NotificationChannelKind.telegram] == person_notify.NOTIFY_PER_HOUR
    assert set(per_channel.values()) == {person_notify.NOTIFY_PER_HOUR}, per_channel
    assert any(props[0]["decision_url"] in n.body for n in sent)
