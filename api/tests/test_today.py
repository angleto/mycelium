"""Oggi (task dae41bb8): what waits for the person, from one operation,
through every surface that reads it.

What is pinned here:

- every kind of row lands in its group, in the attention order, and the
  badge's count is the first group only (a session that finished without a
  question is not in it, a blocked one is, first);
- the rows that are a person's (assigned comments) follow the assignment:
  the assignee sees the row, the assigner does not, and clearing the
  assignee removes it;
- REST, MCP and the CLI give the same answer for the same credential (the
  agreement test of the task's acceptance);
- the words follow the language the person chose.
"""

from __future__ import annotations

import asyncio
import contextlib
import datetime as dt
import uuid
from collections.abc import Iterator
from decimal import Decimal
from typing import Any

import httpx
import pytest
from _fake_embedder import FakeEmbedder  # type: ignore[import-not-found]
from httpx import ASGITransport, AsyncClient
from sqlalchemy import select
from test_escalation_surfaces import ASKED  # type: ignore[import-not-found]
from tests_helpers import as_agent, stdio_agent

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.dependency import DependencyType
from mycelium_core.models.identity import Identity
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.note import NoteKind
from mycelium_core.services import coordination as coordination_svc
from mycelium_core.services import dependencies as deps_svc
from mycelium_core.services import identities as identities_svc
from mycelium_core.services import link_proposals as lp
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services import workflow as wf


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


class _Bridge(httpx.BaseTransport):
    """The CLI's synchronous client served by the app on the test's loop;
    the CLI runs in a worker thread, so blocking here does not block it."""

    def __init__(self, loop: asyncio.AbstractEventLoop, ac: AsyncClient) -> None:
        self.loop = loop
        self.ac = ac

    def handle_request(self, request: httpx.Request) -> httpx.Response:
        req = self.ac.build_request(
            request.method,
            str(request.url),
            headers={k: v for k, v in request.headers.items() if k.lower() != "host"},
            content=request.read(),
        )
        r = asyncio.run_coroutine_threadsafe(self.ac.send(req), self.loop).result()
        return httpx.Response(r.status_code, headers=r.headers, content=r.content)


class _Person:
    def __init__(self, su: dict[str, Any]) -> None:
        self.token: str = su["token"]
        self.org: str = su["workspace_id"]
        self.user_id = uuid.UUID(str(su["user_id"]))
        self.handle: str = ""

    @property
    def h(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self.token}", "X-Workspace-Id": self.org}


async def _signup(c: AsyncClient) -> _Person:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "TODAY",
        },
    )
    assert r.status_code == 200, r.text
    p = _Person(r.json())
    p.handle = await _handle(p.org, p.user_id)
    return p


async def _handle(org: str, user: uuid.UUID) -> str:
    async with tenant_session(org, str(user)) as s:
        handle = (
            await s.execute(
                select(Identity.handle).where(
                    Identity.org_id == uuid.UUID(org), Identity.user_id == user
                )
            )
        ).scalar_one()
    return str(handle)


async def _member(c: AsyncClient, a: _Person) -> _Person:
    """A second person, a member of ``a``'s workspace."""
    su = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "OTHER",
        },
    )
    assert su.status_code == 200, su.text
    b_id = uuid.UUID(str(su.json()["user_id"]))
    async with tenant_session(a.org, str(a.user_id)) as s:
        s.add(Membership(org_id=uuid.UUID(a.org), user_id=b_id, role=Role.member))
        await s.flush()
    b = _Person({**su.json(), "workspace_id": a.org})
    async with tenant_session(a.org, str(b_id)) as s:
        b.handle = (
            await identities_svc.ensure_for_user(s, org_id=uuid.UUID(a.org), user_id=b_id)
        ).handle
    return b


async def _token(c: AsyncClient, p: _Person, scope: str) -> dict[str, str]:
    r = await c.post(
        "/agent-tokens",
        headers={**p.h, "X-Workspace-Role": "owner"},
        json={"name": scope, "scope": scope},
    )
    assert r.status_code in (200, 201), r.text
    return {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": p.org}


async def _session(
    c: AsyncClient, hooks: dict[str, str], ref: str, project: str, *reports: dict[str, Any]
) -> str:
    r = await c.post(
        "/sessions/open",
        headers=hooks,
        json={"host_ref": ref, "machine": "lab", "project": project, "agent": "claude_code"},
    )
    assert r.status_code == 200, r.text
    sid: str = r.json()["session"]["id"]
    for rep in reports:
        r = await c.post("/sessions/report", headers=hooks, json={"session_id": sid, **rep})
        assert r.status_code == 200, r.text
    return sid


def _turn(prompt: str, reply: str, key: str) -> tuple[dict[str, Any], dict[str, Any]]:
    return (
        {"attention": "working", "prompt": prompt, "turn": key},
        {"attention": "your_turn", "reply": reply, "turn": key},
    )


async def _states(org: str, user: uuid.UUID) -> dict[str, uuid.UUID]:
    async with tenant_session(org, str(user)) as s:
        d = await wf.get_default_workflow(s, uuid.UUID(org))
        return {x.name: x.id for x in await wf.get_states(s, d.id)}


async def _with_station(org: str, user: uuid.UUID) -> None:
    """A default workflow with a checking station, as the person's own."""
    async with tenant_session(org, str(user)) as s:
        w = await wf.create_workflow(
            s,
            org_id=uuid.UUID(org),
            actor_id=user,
            name=f"stations-{uuid.uuid4().hex[:8]}",
            states=[
                wf.StateSpec(name="todo", ord=0, is_initial=True),
                wf.StateSpec(name="in_progress", ord=1),
                wf.StateSpec(name="verify", ord=2, checks_work=True),
                wf.StateSpec(name="done", ord=3, is_terminal=True),
            ],
            transitions=[
                ("todo", "in_progress"),
                ("in_progress", "verify"),
                ("in_progress", "done"),
                ("verify", "done"),
                ("verify", "todo"),
            ],
        )
        await wf.set_default_workflow(s, org_id=uuid.UUID(org), actor_id=user, workflow_id=w.id)


async def _move(org: str, user: uuid.UUID, task_id: uuid.UUID, *names: str) -> None:
    st = await _states(org, user)
    for name in names:
        async with tenant_session(org, str(user)) as s:
            t = await tasks_svc.get_task(s, org_id=uuid.UUID(org), task_id=task_id)
            await tasks_svc.set_state(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                task_id=task_id,
                expected_version=t.version,
                state_id=st[name],
            )


async def _task(org: str, user: uuid.UUID, title: str, **kw: Any) -> uuid.UUID:
    async with tenant_session(org, str(user)) as s:
        t = await tasks_svc.create_task(s, org_id=uuid.UUID(org), actor_id=user, title=title, **kw)
        return t.id


def _rows(page: dict[str, Any]) -> list[tuple[str, str, str]]:
    return [(g["key"], i["kind"], i["title"]) for g in page["groups"] for i in g["items"]]


def _canon(page: dict[str, Any]) -> dict[str, Any]:
    """The answer without the clock it was read at."""
    return {k: v for k, v in page.items() if k != "now"}


# ----------------------------------------------------------------------------
# Every source, in its group, in order
# ----------------------------------------------------------------------------


async def test_every_kind_lands_in_its_group_in_the_attention_order() -> None:
    async with _client() as c:
        p = await _signup(c)
        org, user = p.org, p.user_id
        await _with_station(org, user)
        hooks = await _token(c, p, "cli")
        raw = await stdio_agent(p.token, p.org)
        agent = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": p.org}
        w = await c.post("/tasks/workers", headers=agent, json={"label": "today"})
        assert w.status_code == 200, w.text
        agent["X-Mycelium-Worker"] = w.json()["id"]

        # Sessions: one blocked, one ending with a question, one without,
        # one with no turn at all.
        await _session(
            c, hooks, "s-done", "done", *_turn("Fallo.", "Fatto. Il gate è verde.", "t1")
        )
        await _session(
            c, hooks, "s-asks", "asks", *_turn("Fallo.", "Fatto.\n\nLancio la CI adesso?", "t2")
        )
        await _session(c, hooks, "s-idle", "idle")
        await _session(
            c,
            hooks,
            "s-blocked",
            "blocked",
            {"attention": "blocked", "blocked_on": "permission"},
        )

        # An escalation on the person's task.
        escalated = await _task(org, user, "Escalated task")
        r = await c.post(
            "/tasks/escalate",
            headers=agent,
            json={"task_id": str(escalated), "reason": "scope", "request": ASKED},
        )
        assert r.status_code == 200, r.text

        # A task in verify whose verifier is the person.
        verified = await _task(org, user, "Task to verify")
        async with tenant_session(org, str(user)) as s:
            v = (await tasks_svc.get_task(s, org_id=uuid.UUID(org), task_id=verified)).version
        r = await c.post(
            "/tasks/verifier",
            headers={**p.h, "X-Workspace-Role": "owner"},
            json={"task_id": str(verified), "expected_version": v, "verifier_handle": p.handle},
        )
        assert r.status_code == 200, r.text
        await _move(org, user, verified, "in_progress", "verify")

        # A comment assigned to the person, by an agent.
        commented = await _task(org, user, "Commented task", description="Read this line.")
        r = await c.post(
            "/annotations/comment",
            headers=agent,
            json={
                "doc_kind": "task_description",
                "doc_id": str(commented),
                "body": "Is this line right?",
                "anchor_quote": "this line",
                "assignee_handle": p.handle,
            },
        )
        assert r.status_code == 200, r.text

        # A task another member assigned to the person.
        other = await _member(c, p)
        r = await c.post(
            "/tasks", headers=other.h, json={"title": "Assigned task", "assignee_handle": p.handle}
        )
        assert r.status_code == 200, r.text

        # A handoff: the predecessor completes, the successor is the person's.
        pred = await _task(org, user, "Producer", estimate_effort_h=Decimal(1))
        succ = await _task(org, user, "Consumer", estimate_effort_h=Decimal(1), assignee_ids=[user])
        async with tenant_session(org, str(user)) as s:
            await deps_svc.add_dependency(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                predecessor_id=pred,
                successor_id=succ,
                type=DependencyType.FS,
                reason="the order of the work",
            )
        await _move(org, user, pred, "in_progress", "done")

        # An offer to the members, the person among them.
        offered = await _task(org, user, "Offered task")
        async with tenant_session(org, str(user)) as s:
            await coordination_svc.offer_task(
                s, org_id=uuid.UUID(org), actor_id=user, task_id=offered
            )

        # A garden proposal, and a note whose work is closed.
        async with tenant_session(org, str(user)) as s:
            a = await notes_svc.create_note(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                kind=NoteKind.text,
                title="Idea A",
                text="a",
            )
            b = await notes_svc.create_note(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                kind=NoteKind.text,
                title="Idea B",
                text="b",
            )
            await lp.submit(
                s, org_id=uuid.UUID(org), proposer="test", source_note_id=a.id, target_note_id=b.id
            )
        closed = await _task(org, user, "Closed work")
        async with tenant_session(org, str(user)) as s:
            await notes_svc.create_note_for_task(
                s,
                org_id=uuid.UUID(org),
                actor_id=user,
                task_id=closed,
                title="Theme to close",
                text="all done",
            )
        await _move(org, user, closed, "in_progress", "done")

        # Today's agenda: due today.
        today = dt.datetime.now(dt.UTC).date().isoformat()
        r = await c.post("/tasks", headers=p.h, json={"title": "Due today", "due_date": today})
        assert r.status_code == 200, r.text

        page = (await c.get("/today", headers=p.h)).json()

    rows = _rows(page)
    assert [g["key"] for g in page["groups"]] == [
        "asks_you",
        "addressed_to_you",
        "finished_unseen",
        "agenda",
    ]
    asks = [r for r in rows if r[0] == "asks_you"]
    # Blocked first, whatever its age; then the rest by how long they wait.
    assert asks[0] == ("asks_you", "session", "blocked")
    assert {(k, t) for _, k, t in asks[1:]} == {
        ("session", "asks"),
        ("escalation", "Escalated task"),
        ("verify", "Task to verify"),
    }
    assert {(k, t) for g, k, t in rows if g == "addressed_to_you"} == {
        ("comment", "Commented task"),
        ("assigned_task", "Assigned task"),
        ("handoff", "Consumer"),
        ("offer", "Offered task"),
        ("proposal", "Idea A, Idea B"),
    }
    finished = [(k, t) for g, k, t in rows if g == "finished_unseen"]
    assert ("session", "done") in finished
    assert ("work_closed", "Theme to close") in finished
    idle = next(i for i in page["groups"][2]["items"] if i["kind"] == "sessions_idle")
    assert idle["count"] == 1
    assert [t for g, _, t in rows if g == "agenda"] == ["Due today"]
    # The badge counts the first group only: the finished session is not in
    # it, the blocked one is.
    assert page["asks_you"] == 4
    assert page["blocked"] is True

    comment = next(i for i in page["groups"][1]["items"] if i["kind"] == "comment")
    assert comment["comment"]["anchor_quote"] == "this line"
    assert comment["task_id"] == str(commented)
    assert comment["annotation_id"]
    escal = page["groups"][0]["items"]
    e = next(i for i in escal if i["kind"] == "escalation")
    assert e["escalation"]["reason"] == "scope"
    assert e["escalation"]["question"] == ASKED["question"]
    assert e["escalation"]["decision_id"]
    # A person's own read: every act is offered.
    assert "decide" in e["actions"]


async def test_a_confirmation_is_listed_to_the_person_and_counted_in_the_badge() -> None:
    from mycelium_mcp.tools_person_acts import TOOLS as ACTS

    async with _client() as c:
        p = await _signup(c)
        task = await _task(p.org, p.user_id, "Budgeted")
        raw = await stdio_agent(p.token, p.org)
        async with as_agent(raw):
            out = await ACTS["set_task_budget"](token="", org_id="", task_id=str(task), tokens=1000)
        assert out["status"] == "pending", out

        mine = (await c.get("/today", headers=p.h)).json()
        theirs = (
            await c.get(
                "/today", headers={"Authorization": f"Bearer {raw}", "X-Workspace-Id": p.org}
            )
        ).json()

    (row,) = [i for i in mine["groups"][0]["items"] if i["kind"] == "confirmation"]
    assert row["actions"] == ["open", "confirm", "decline"]
    assert row["decision"]["id"] == out["decision_id"]
    assert mine["asks_you"] == 1
    # A model reading for the person does not see what only the person does.
    assert not [i for g in theirs["groups"] for i in g["items"] if i["kind"] == "confirmation"]


# ----------------------------------------------------------------------------
# Assigned comments follow the assignment
# ----------------------------------------------------------------------------


async def test_an_assigned_comment_shows_to_its_assignee_only_and_goes_when_cleared() -> None:
    async with _client() as c:
        a = await _signup(c)
        b = await _member(c, a)

        task = await _task(a.org, a.user_id, "Shared doc", description="A sentence to review.")
        r = await c.post(
            "/annotations/comment",
            headers=b.h,
            json={
                "doc_kind": "task_description",
                "doc_id": str(task),
                "body": "Can you check this?",
                "anchor_quote": "A sentence",
                "assignee_handle": a.handle,
            },
        )
        assert r.status_code == 200, r.text
        ann = r.json()

        def comments(page: dict[str, Any]) -> list[str]:
            return [
                i["annotation_id"] for i in page["groups"][1]["items"] if i["kind"] == "comment"
            ]

        assert comments((await c.get("/today", headers=a.h)).json()) == [ann["id"]]
        assert comments((await c.get("/today", headers=b.h)).json()) == []

        r = await c.post(
            f"/annotations/{ann['id']}/assign",
            headers=b.h,
            json={"expected_version": ann["version"], "clear": True},
        )
        assert r.status_code == 200, r.text
        assert comments((await c.get("/today", headers=a.h)).json()) == []


# ----------------------------------------------------------------------------
# The same answer on every surface
# ----------------------------------------------------------------------------


async def test_rest_mcp_and_cli_give_the_same_answer(monkeypatch: pytest.MonkeyPatch) -> None:
    """One credential, three surfaces: the route, the tool, and the CLI's
    ``mycelium today --json`` against the application."""
    from mycelium_cli.cmds import today as today_cmd
    from mycelium_mcp.tools_today import TOOLS

    async with _client() as c:
        p = await _signup(c)
        hooks = await _token(c, p, "cli")
        await _session(c, hooks, "s1", "one", *_turn("Fallo.", "Fatto.\n\nProcedo?", "t1"))
        await _session(c, hooks, "s2", "two", {"attention": "blocked", "blocked_on": "question"})
        raw = await stdio_agent(p.token, p.org)
        agent_h = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": p.org}

        rest = (await c.get("/today", headers=agent_h)).json()
        async with as_agent(raw):
            mcp = await TOOLS["today"](token="", org_id="")

        loop = asyncio.get_running_loop()

        @contextlib.contextmanager
        def bridged(*_a: Any, **_k: Any) -> Iterator[httpx.Client]:
            with httpx.Client(
                transport=_Bridge(loop, c), base_url="http://t", headers=agent_h
            ) as sc:
                yield sc

        monkeypatch.setattr(today_cmd, "client", bridged)
        cli = await asyncio.to_thread(today_cmd.fetch)

    assert isinstance(mcp, dict)
    assert _rows(rest)
    assert _canon(rest) == _canon(mcp) == _canon(cli)


# ----------------------------------------------------------------------------
# The words follow the person's language
# ----------------------------------------------------------------------------


async def test_the_words_are_in_the_language_the_person_chose() -> None:
    async with _client() as c:
        p = await _signup(c)
        en = (await c.get("/today", headers=p.h)).json()
        r = await c.patch("/auth/me", headers=p.h, json={"language": "it"})
        assert r.status_code == 200, r.text
        it = (await c.get("/today", headers=p.h)).json()

    assert en["language"] == "en" and it["language"] == "it"
    assert [g["title"] for g in en["groups"]] == [
        "Asks you something",
        "Addressed to you",
        "Finished, not seen",
        "Today on the agenda",
    ]
    assert [g["title"] for g in it["groups"]] == [
        "Ti chiede qualcosa",
        "Indirizzato a te",
        "Finito, non visto",
        "Oggi in agenda",
    ]
    assert it["empty"] == "Niente ti aspetta."


async def test_an_assignment_the_person_made_to_themselves_is_not_addressed_to_them() -> None:
    async with _client() as c:
        p = await _signup(c)
        r = await c.post(
            "/tasks", headers=p.h, json={"title": "Mine by me", "assignee_handle": p.handle}
        )
        assert r.status_code == 200, r.text
        page = (await c.get("/today", headers=p.h)).json()
    assert not [i for i in page["groups"][1]["items"] if i["kind"] == "assigned_task"]
