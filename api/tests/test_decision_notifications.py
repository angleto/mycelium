"""What waits for a person reaches them (task 1aa26d26, unit 1).

Against real Postgres, through the surfaces that raise each thing:
- an escalation an agent opens tells the task's owner once, with the reason,
  the question of its request (docs/adr/0122) and the link;
- an escalation past its workflow's deadlines tells the owner it is at risk,
  then late, once each, and stays open;
- a request about an act (a confirmation) past half its life tells the
  person it will expire, and stays open;
- a session that waits for its person tells them once per wait when they
  are away (the host's idle signal, a minute blocked, five minutes with no
  signal), and not when they saw it, silenced it or chose not to hear it;
- the deadlines are the workflow's, set by a person and carried by its
  document;
- a task waiting for a person holds no lease and spends nothing.

The clock of the deadline pass is moved by replacing its ``_now``: the rows
keep the times the database wrote, and only the moment the pass reads
"now" changes.
"""

from __future__ import annotations

import asyncio
import datetime as dt
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from httpx import ASGITransport, AsyncClient
from tests_helpers import as_agent, stdio_agent

from mycelium_api.main import app
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import ConflictError
from mycelium_core.models.decision_request import DecisionRequest
from mycelium_core.models.escalation import TaskEscalation
from mycelium_core.models.notification import Notification
from mycelium_core.services import decision_deadlines, escalations

pytestmark = pytest.mark.asyncio


@pytest.fixture(autouse=True)
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


def _client() -> AsyncClient:
    return AsyncClient(transport=ASGITransport(app=app), base_url="http://t")


async def _signup(c: AsyncClient) -> dict[str, Any]:
    r = await c.post(
        "/auth/signup",
        json={
            "email": f"{uuid.uuid4().hex[:10]}@example.test",
            "password": "pw-strong-123",
            "workspace_name": "DECIDE",
        },
    )
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


def _owner(p: dict[str, Any]) -> dict[str, str]:
    return {
        "Authorization": f"Bearer {p['token']}",
        "X-Workspace-Id": p["workspace_id"],
        "X-Workspace-Role": "owner",
    }


async def _agent_token(c: AsyncClient, p: dict[str, Any]) -> str:
    r = await c.post("/agent-tokens", headers=_owner(p), json={"name": "cli", "scope": "cli"})
    assert r.status_code in (200, 201), r.text
    return str(r.json()["raw"])


async def _task(c: AsyncClient, p: dict[str, Any], title: str = "the task") -> str:
    r = await c.post("/tasks", headers=_owner(p), json={"title": title})
    assert r.status_code == 200, r.text
    return str(r.json()["id"])


def _asked(context: str = "split it in two") -> dict[str, Any]:
    """A question an agent can put to a person (docs/adr/0122): ``context``
    is what the agent proposes, as the escalation's proposal was."""
    return {
        "context": context,
        "question": "Is the task split in two?",
        "options": [
            {"label": "Split it", "consequence": "Two tasks, one per half."},
            {"label": "Keep it whole", "consequence": "Nothing changes."},
        ],
        "recommended": "Split it",
        "recommendation": "Each half ships on its own.",
    }


async def _escalate(
    raw: str, task_id: str, proposal: str = "split it in two", worker_id: str | None = None
) -> str:
    from mycelium_mcp import tools_tasks

    extra = {"worker_id": worker_id} if worker_id else {}
    async with as_agent(raw):
        raised = await tools_tasks.TOOLS["escalate_task"](
            token="", org_id="", task_id=task_id, reason="scope", request=_asked(proposal), **extra
        )
    data = raised.model_dump(mode="json") if hasattr(raised, "model_dump") else raised
    return str(data["id"])


async def _notes(p: dict[str, Any], kind: str) -> list[Notification]:
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        rows = (
            (
                await s.execute(
                    sa.select(Notification)
                    .where(
                        Notification.user_id == uuid.UUID(p["user_id"]),
                        Notification.kind == kind,
                    )
                    .order_by(Notification.created_at, Notification.dedupe_key)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _pass_at(
    monkeypatch: pytest.MonkeyPatch, p: dict[str, Any], later: dt.timedelta
) -> decision_deadlines.Told:
    """One deadline pass over the workspace, reading "now" as ``later``
    past the database's clock."""

    async def shifted(session: Any) -> dt.datetime:
        real: dt.datetime = (await session.execute(sa.text("SELECT now()"))).scalar_one()
        return real + later

    monkeypatch.setattr(decision_deadlines, "_now", shifted)
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="system") as s:
        return await decision_deadlines.run(s, org_id=uuid.UUID(p["workspace_id"]))


async def _open_escalation(p: dict[str, Any], esc_id: str) -> TaskEscalation:
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        row: TaskEscalation = (
            await s.execute(sa.select(TaskEscalation).where(TaskEscalation.id == uuid.UUID(esc_id)))
        ).scalar_one()
        return row


# ----- an escalation opened -------------------------------------------------


async def test_an_escalation_an_agent_opens_tells_the_owner_once() -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p, "Ship the importer")
    await _escalate(raw, tid, proposal="Split it: parser first, then the UI.")

    (note,) = await _notes(p, escalations.NOTIFICATION_KIND_ESCALATION)
    assert note.title == "Your decision is needed: “Ship the importer”"
    assert "An agent proposes to cut, split or drop the task." in note.body
    assert "Is the task split in two?" in note.body
    assert "/decisions/" in note.body and f"?workspace={p['workspace_id']}" in note.body
    # Linked to the task, so a closed task's message is dropped unsent.
    assert str(note.task_id) == tid

    # Asking again while the task waits is refused, and says nothing more.
    with pytest.raises(ConflictError):
        await _escalate(raw, tid, proposal="Split it: parser first, then the UI.")
    assert len(await _notes(p, escalations.NOTIFICATION_KIND_ESCALATION)) == 1


async def test_the_message_carries_what_the_agent_proposes() -> None:
    """The owner reads, in the message, what the agent proposes and what
    they can answer: the request's context and each option."""
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p, "Ship the importer")
    await _escalate(raw, tid, proposal="Split it: parser first, then the UI.")
    (note,) = await _notes(p, escalations.NOTIFICATION_KIND_ESCALATION)
    assert "Split it: parser first, then the UI." in note.body
    for label in ("Split it", "Keep it whole"):
        assert label in note.body, note.body
    assert "/decisions/" in note.body, note.body


async def test_the_message_is_in_the_owners_language() -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p, "Rilascio")
    async with admin_session() as s:
        await s.execute(
            sa.text("UPDATE users SET language = 'it' WHERE id = :u"), {"u": p["user_id"]}
        )
    await _escalate(raw, tid)
    (note,) = await _notes(p, escalations.NOTIFICATION_KIND_ESCALATION)
    assert note.title == "Serve una tua decisione: “Rilascio”"
    assert "Un agente propone di tagliare, dividere o abbandonare il task." in note.body


# ----- deadlines of an escalation -------------------------------------------


async def test_an_open_escalation_is_told_at_risk_then_late_and_stays_open(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p, "Decide the schema")
    esc_id = await _escalate(raw, tid)
    kind = decision_deadlines.NOTIFICATION_KIND_DEADLINE

    told = await _pass_at(monkeypatch, p, dt.timedelta(hours=23))
    assert told.escalations == 0
    assert await _notes(p, kind) == []

    told = await _pass_at(monkeypatch, p, dt.timedelta(hours=25))
    assert told.escalations >= 1
    (at_risk,) = await _notes(p, kind)
    assert at_risk.title == "Decision waiting for 24 hours: “Decide the schema”"
    assert at_risk.dedupe_key is not None and at_risk.dedupe_key.startswith(
        f"escalation:{esc_id}:at_risk:"
    )

    # Every pass after it, on any replica, says nothing new.
    again = await _pass_at(monkeypatch, p, dt.timedelta(hours=26))
    assert again.escalations == 0
    assert len(await _notes(p, kind)) == 1

    await _pass_at(monkeypatch, p, dt.timedelta(hours=73))
    titles = [n.title for n in await _notes(p, kind)]
    assert titles == [
        "Decision waiting for 24 hours: “Decide the schema”",
        "Decision late, waiting for 72 hours: “Decide the schema”",
    ]
    # Nothing was decided for the person.
    assert (await _open_escalation(p, esc_id)).resolved_at is None


async def test_past_both_thresholds_at_once_only_the_late_message_goes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p)
    await _escalate(raw, tid)
    await _pass_at(monkeypatch, p, dt.timedelta(hours=100))
    titles = [n.title for n in await _notes(p, decision_deadlines.NOTIFICATION_KIND_DEADLINE)]
    assert len(titles) == 1 and titles[0].startswith("Decision late"), titles


async def test_the_deadlines_are_the_workflows(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p)
        wf = next(
            w for w in (await c.get("/workflows", headers=_owner(p))).json() if w["is_default"]
        )
        assert (wf["escalation_at_risk_hours"], wf["escalation_overdue_hours"]) == (24, 72)
        r = await c.post(
            "/tasks/escalation-deadlines",
            headers=_owner(p),
            json={"workflow_id": wf["id"], "at_risk_hours": 1, "overdue_hours": 2},
        )
        assert r.status_code == 200, r.text
        assert r.json() == {"workflow_id": wf["id"], "at_risk_hours": 1, "overdue_hours": 2}
        bad = await c.post(
            "/tasks/escalation-deadlines",
            headers=_owner(p),
            json={"workflow_id": wf["id"], "at_risk_hours": 5, "overdue_hours": 5},
        )
        assert bad.status_code == 400, bad.text
        assert bad.json()["params"] == {"reason": "overdue_hours_out_of_range"}
        exported = (await c.get(f"/workflows/{wf['id']}/export", headers=_owner(p))).json()
        assert (exported["escalation_at_risk_hours"], exported["escalation_overdue_hours"]) == (
            1,
            2,
        )
    await _escalate(raw, tid)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=90))
    (note,) = await _notes(p, decision_deadlines.NOTIFICATION_KIND_DEADLINE)
    assert note.title.startswith("Decision waiting for 1 hours"), note.title


async def test_an_agent_cannot_set_the_deadlines() -> None:
    from mycelium_mcp.tools_person_acts import TOOLS

    async with _client() as c:
        p = await _signup(c)
        wf = next(
            w for w in (await c.get("/workflows", headers=_owner(p))).json() if w["is_default"]
        )
        raw = await _agent_token(c, p)
        r = await c.post(
            "/tasks/escalation-deadlines",
            headers={"Authorization": f"Bearer {raw}", "X-Workspace-Id": p["workspace_id"]},
            json={"workflow_id": wf["id"], "at_risk_hours": 1, "overdue_hours": 2},
        )
        assert r.status_code == 403, r.text
    # Over MCP it is a proposal for the person to confirm, not an act.
    await stdio_agent(p["token"], p["workspace_id"])
    prop = await TOOLS["set_escalation_deadlines"](
        token=p["token"],
        org_id=p["workspace_id"],
        workflow_id=wf["id"],
        at_risk_hours=1,
        overdue_hours=2,
    )
    assert prop["status"] == "pending", prop


# ----- a confirmation at risk -----------------------------------------------


async def test_a_confirmation_past_half_its_life_is_told_and_stays_pending(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    from mycelium_mcp.tools_person_acts import TOOLS

    async with _client() as c:
        p = await _signup(c)
        tid = await _task(c, p, "budgeted")
    await stdio_agent(p["token"], p["workspace_id"])
    prop = await TOOLS["set_task_budget"](
        token=p["token"], org_id=p["workspace_id"], task_id=tid, tokens=99
    )
    kind = decision_deadlines.NOTIFICATION_KIND_DEADLINE

    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert await _notes(p, kind) == []

    told = await _pass_at(monkeypatch, p, dt.timedelta(minutes=16))
    assert told.confirmations >= 1
    (note,) = await _notes(p, kind)
    assert note.title.startswith("Still to confirm: ")
    assert f"/decisions/{prop['decision_id']}" in note.body
    assert "It expires in 14 min" in note.body or "It expires in 15 min" in note.body

    # Expired: nothing more is said about it, and it was never answered.
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=31))
    assert len(await _notes(p, kind)) == 1
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        row = await s.get(DecisionRequest, uuid.UUID(prop["decision_id"]))
        assert row is not None and row.state == "open" and row.answered_at is None


# ----- a session waiting for its person -------------------------------------


async def _session(c: AsyncClient, p: dict[str, Any]) -> tuple[dict[str, str], str]:
    raw = await _agent_token(c, p)
    hooks = {"Authorization": f"Bearer {raw}", "X-Workspace-Id": p["workspace_id"]}
    r = await c.post(
        "/sessions/open",
        headers=hooks,
        json={"agent": "claude_code", "host_ref": f"cc-{uuid.uuid4().hex[:6]}", "machine": "lab"},
    )
    assert r.status_code == 200, r.text
    return hooks, str(r.json()["session"]["id"])


async def _report(c: AsyncClient, hooks: dict[str, str], sid: str, **body: Any) -> None:
    r = await c.post("/sessions/report", headers=hooks, json={"session_id": sid, **body})
    assert r.status_code == 200, r.text


async def _session_alerts(p: dict[str, Any]) -> list[Notification]:
    return await _notes(p, decision_deadlines.NOTIFICATION_KIND_SESSION)


async def test_a_blocked_session_is_told_after_a_minute_once_per_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="working", title="Refactor the parser")
        await _report(
            c, hooks, sid, attention="blocked", blocked_on="permission", title="Refactor the parser"
        )

    # The person may still be reading the prompt: nobody is told.
    await _pass_at(monkeypatch, p, dt.timedelta(seconds=30))
    assert await _session_alerts(p) == []

    told = await _pass_at(monkeypatch, p, dt.timedelta(seconds=70))
    assert told.sessions >= 1
    (note,) = await _session_alerts(p)
    assert note.title == "“Refactor the parser · lab” is waiting for you"
    assert note.body.startswith("It asks for a permission and cannot go on without you.")
    assert note.body.endswith(f"/sessions?workspace={p['workspace_id']}&session={sid}")

    # The same wait, later: nothing new.
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=30))
    assert len(await _session_alerts(p)) == 1


async def test_a_finished_turn_is_told_when_the_host_says_the_person_is_away(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="working", title="Write the docs")
        await _report(c, hooks, sid, attention="your_turn", title="Write the docs")

    # A turn just ended, the person may be at the keyboard: nothing.
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=2))
    assert await _session_alerts(p) == []

    # Claude Code says nothing was typed since: the person is told at once.
    async with _client() as c:
        await _report(c, hooks, sid, attention="your_turn", person_idle=True)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=2))
    (note,) = await _session_alerts(p)
    assert note.body.startswith("It finished and waits for your next instruction.")

    # Working again clears it: the next wait waits for its own signal.
    async with _client() as c:
        await _report(c, hooks, sid, attention="working")
        await _report(c, hooks, sid, attention="your_turn")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=2))
    assert len(await _session_alerts(p)) == 1


async def test_with_no_sign_from_the_host_a_finished_turn_is_told_after_five_minutes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="your_turn", title="Old host")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=4))
    assert await _session_alerts(p) == []
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=6))
    assert len(await _session_alerts(p)) == 1


async def test_the_person_is_not_told_of_a_wait_they_have_seen(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="your_turn", person_idle=True)
        r = await c.post("/sessions/seen", headers=_owner(p), json={"session_id": sid})
        assert r.status_code == 200, r.text
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert await _session_alerts(p) == []

    # Seen before it began does not cover a new wait.
    async with _client() as c:
        await _report(c, hooks, sid, attention="working")
        await _report(c, hooks, sid, attention="blocked", blocked_on="question")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=2))
    (note,) = await _session_alerts(p)
    assert note.body.startswith("It asks you a question")


async def test_a_silenced_session_tells_nothing_until_the_silence_is_lifted(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="blocked", blocked_on="permission")
        r = await c.post("/sessions/mute", headers=_owner(p), json={"session_id": sid})
        assert r.status_code == 200, r.text
        assert r.json() == {"session_id": sid, "muted": True}
        row = next(
            x
            for x in (await c.get("/sessions", headers=_owner(p))).json()["sessions"]
            if x["session_id"] == sid
        )
        # Silenced, and still listed where it belongs.
        assert (row["muted"], row["group"]) == (True, "asks_you")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert await _session_alerts(p) == []

    async with _client() as c:
        r = await c.post(
            "/sessions/mute", headers=_owner(p), json={"session_id": sid, "muted": False}
        )
        assert r.status_code == 200, r.text
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert len(await _session_alerts(p)) == 1


@pytest.mark.parametrize(
    ("level", "told"),
    [("all", {"your_turn", "blocked"}), ("blocked", {"blocked"}), ("none", set())],
)
async def test_the_person_chooses_which_sessions_are_told(
    monkeypatch: pytest.MonkeyPatch, level: str, told: set[str]
) -> None:
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/sessions/alerts", headers=_owner(p), json={"level": level})
        assert r.status_code == 200, r.text
        assert (await c.get("/sessions", headers=_owner(p))).json()["alerts"] == level
        hooks, finished = await _session(c, p)
        await _report(c, hooks, finished, attention="your_turn", person_idle=True)
        hooks2, blocked = await _session(c, p)
        await _report(c, hooks2, blocked, attention="blocked", blocked_on="permission")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    bodies = [n.body for n in await _session_alerts(p)]
    got = {"your_turn" if b.startswith("It finished") else "blocked" for b in bodies}
    assert got == told


async def test_an_agent_can_neither_silence_nor_choose(monkeypatch: pytest.MonkeyPatch) -> None:
    from mycelium_mcp.tools_person_acts import TOOLS

    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        for path, body in (
            ("/sessions/mute", {"session_id": sid}),
            ("/sessions/alerts", {"level": "none"}),
        ):
            r = await c.post(path, headers=hooks, json=body)
            assert r.status_code == 403, r.text
    # Over MCP each is a proposal for the person to confirm.
    await stdio_agent(p["token"], p["workspace_id"])
    for tool, args in (
        ("mute_session", {"session_id": sid}),
        ("set_session_alerts", {"level": "none"}),
    ):
        prop = await TOOLS[tool](token=p["token"], org_id=p["workspace_id"], **args)
        assert prop["status"] == "pending", prop


async def test_idle_goes_with_a_wait_only() -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        r = await c.post(
            "/sessions/report",
            headers=hooks,
            json={"session_id": sid, "attention": "working", "person_idle": True},
        )
        assert r.status_code == 422, r.text
        assert r.json()["code"] == "session.idle_while_working"


async def test_a_working_session_tells_nobody(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid = await _session(c, p)
        await _report(c, hooks, sid, attention="working")
    await _pass_at(monkeypatch, p, dt.timedelta(hours=2))
    assert await _session_alerts(p) == []


# ----- waiting costs nothing ------------------------------------------------


async def test_a_task_waiting_for_a_person_holds_no_lease_and_spends_nothing() -> None:
    from mycelium_mcp import server as mcp_server

    async with _client() as c:
        p = await _signup(c)
        raw = await _agent_token(c, p)
        tid = await _task(c, p)
    async with as_agent(raw):
        w = (await mcp_server.worker_open(token="", org_id="", model="m", provider="p"))[
            "worker_id"
        ]
        await mcp_server.task_lease_acquire(token="", org_id="", task_id=tid, worker_id=w)
    # The holder escalates: it gives the task back to the person.
    await _escalate(raw, tid, worker_id=w)

    async def spent_seconds() -> int:
        async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
            return (await escalations.spent(s, task_id=uuid.UUID(tid))).seconds

    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        live = (
            await s.execute(
                sa.text(
                    "SELECT count(*) FROM task_leases WHERE task_id = :t AND released_at IS NULL"
                ),
                {"t": tid},
            )
        ).scalar_one()
    assert live == 0, "the escalation left the task held"
    before = await spent_seconds()
    await asyncio.sleep(1.2)
    assert await spent_seconds() == before

    # And no model takes it back while it waits.
    async with as_agent(raw):
        with pytest.raises(Exception) as refused:
            await mcp_server.task_lease_acquire(token="", org_id="", task_id=tid, worker_id=w)
    assert "escalat" in str(refused.value).lower() or "waiting" in str(refused.value).lower()
