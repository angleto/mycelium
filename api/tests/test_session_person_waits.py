"""A session tells its person once per wait of the person (task 8559f395).

Reported by Angelo on 15 December 2026 and again on 20 December: messages
"A session is waiting for you: <uuid>" repeat, and the link opens the whole
sessions list. Measured (note a68d873e): session 1f240187 sent 13 messages
on 14 December, 2 after a prompt of the person; 9 followed background task
notifications or subagent hand-backs, 1 a compaction. A wait of the person
runs from one of their acts to the next, and is told once, plus once if the
session becomes blocked inside it.

The host side was measured on Claude Code 2.1.353, 21 December 2026: a
background task's notification fires ``UserPromptSubmit`` like a prompt of
the person, with no field that tells them apart, and the transcript holds
the prompt's origin only after the hook has run. So the hook says when the
person last prompted (``person_prompt_at``), read from the transcript when
the turn ends, and a host that says it does so is believed only through it.

Observed on 2.6 c17eadaa, before the change, with the first ten tests:
six failed, as the defect predicts (background completions, a compaction,
a lone prompt and seeing each told the person again; a compaction showed a
working session as waiting; the title was the host's id). Four passed
there and guard what must not change: a prompt of the person begins a
wait, a host that does not report the person has each prompt count, a
new conversation begins as your_turn, a clock ahead does not hide acts.
The two tests after them came with the change.

The tests after those came from the check of its first version (a6e68cf4), 21
December 2026. Seen failing there: two sends at once (deadlock), a time with
no timezone (server error), a session open across the upgrade (told at every
background turn). The other two, another member's act and a resume, passed
there and guard what the check found unguarded: each fails with its rule
removed (the owner's condition in ``note_person_act``; RESUME among the
starts that keep the attention).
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

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.notification import Notification
from mycelium_core.services import decision_deadlines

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
            "workspace_name": "WAITS",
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


async def _open(
    c: AsyncClient,
    p: dict[str, Any],
    hooks: dict[str, str] | None = None,
    host_ref: str | None = None,
    **body: Any,
) -> tuple[dict[str, str], str, str]:
    if hooks is None:
        r = await c.post("/agent-tokens", headers=_owner(p), json={"name": "cli", "scope": "cli"})
        assert r.status_code in (200, 201), r.text
        hooks = {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": p["workspace_id"]}
    ref = host_ref or f"cc-{uuid.uuid4().hex[:6]}"
    r = await c.post(
        "/sessions/open",
        headers=hooks,
        json={
            "agent": "claude_code",
            "host_ref": ref,
            "project": "mycelium",
            "machine": "mulo",
            **body,
        },
    )
    assert r.status_code == 200, r.text
    return hooks, str(r.json()["session"]["id"]), ref


async def _report(c: AsyncClient, hooks: dict[str, str], sid: str, **body: Any) -> dict[str, Any]:
    r = await c.post("/sessions/report", headers=hooks, json={"session_id": sid, **body})
    assert r.status_code == 200, r.text
    out: dict[str, Any] = r.json()
    return out


async def _alerts(p: dict[str, Any]) -> list[Notification]:
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        rows = (
            (
                await s.execute(
                    sa.select(Notification)
                    .where(
                        Notification.user_id == uuid.UUID(p["user_id"]),
                        Notification.kind == decision_deadlines.NOTIFICATION_KIND_SESSION,
                    )
                    .order_by(Notification.created_at)
                )
            )
            .scalars()
            .all()
        )
    return list(rows)


async def _pass_at(
    monkeypatch: pytest.MonkeyPatch, p: dict[str, Any], later: dt.timedelta
) -> decision_deadlines.Told:
    async def shifted(session: Any) -> dt.datetime:
        real: dt.datetime = (await session.execute(sa.text("SELECT now()"))).scalar_one()
        return real + later

    monkeypatch.setattr(decision_deadlines, "_now", shifted)
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="system") as s:
        return await decision_deadlines.run(s, org_id=uuid.UUID(p["workspace_id"]))


def _ago(seconds: float) -> str:
    return (dt.datetime.now(dt.UTC) - dt.timedelta(seconds=seconds)).isoformat()


async def _person_turn(
    c: AsyncClient, hooks: dict[str, str], sid: str, prompted: str, answer: str = "Done."
) -> None:
    """A turn the person began: the host reports the prompt, then the end of
    the turn saying when the person prompted, and that nothing was typed
    since (``idle_prompt``)."""
    await _report(c, hooks, sid, attention="working", prompt="fix the parser")
    await _report(c, hooks, sid, attention="your_turn", reply=answer, person_prompt_at=prompted)
    await _report(c, hooks, sid, attention="your_turn", person_idle=True)


async def _agent_turn(c: AsyncClient, hooks: dict[str, str], sid: str, prompted: str) -> None:
    """A turn nobody typed: a background task's notification reaches the
    prompt hook as a prompt, and the end of the turn names the person's
    last prompt, the same as before."""
    await _report(
        c,
        hooks,
        sid,
        attention="working",
        prompt="<task-notification>\n<task-id>b3ouzkbht</task-id>",
    )
    await _report(
        c, hooks, sid, attention="your_turn", reply="Tests pass.", person_prompt_at=prompted
    )
    await _report(c, hooks, sid, attention="your_turn", person_idle=True)


async def test_background_completions_and_a_compaction_inside_a_wait_tell_nothing_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, ref = await _open(c, p, person_prompts_reported=True)
        prompted = _ago(60)
        await _person_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 1

    async with _client() as c:
        await _agent_turn(c, hooks, sid, prompted)
        await _agent_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 1

    # Claude Code compacts and starts again under the same id: the same
    # conversation, the same wait.
    async with _client() as c:
        await _open(c, p, hooks=hooks, host_ref=ref, start="compact", person_prompts_reported=True)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert len(await _alerts(p)) == 1


async def test_a_prompt_of_the_person_begins_a_wait_that_is_told_once(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        await _person_turn(c, hooks, sid, _ago(120))
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        await _person_turn(c, hooks, sid, _ago(30))
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=20))
    assert len(await _alerts(p)) == 2


async def test_a_prompt_alone_is_not_the_person_when_the_host_reports_them(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        prompted = _ago(120)
        await _person_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    # The background notification's prompt, with no person_prompt_at at all.
    async with _client() as c:
        await _report(c, hooks, sid, attention="working", prompt="<task-notification>")
        await _report(c, hooks, sid, attention="your_turn", person_idle=True)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 1


async def test_a_host_that_does_not_report_the_person_has_each_prompt_count(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p)
        await _report(c, hooks, sid, attention="working", prompt="fix the parser")
        await _report(c, hooks, sid, attention="your_turn", person_idle=True)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        await _report(c, hooks, sid, attention="working", prompt="and the lexer")
        await _report(c, hooks, sid, attention="your_turn", person_idle=True)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 2


async def test_blocked_inside_a_wait_is_told_once_more_and_no_more(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        prompted = _ago(60)
        await _person_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        await _report(c, hooks, sid, attention="working", prompt="<task-notification>")
        await _report(c, hooks, sid, attention="blocked", blocked_on="permission")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=2))
    alerts = await _alerts(p)
    assert len(alerts) == 2
    assert alerts[1].body.startswith("It asks for a permission")
    async with _client() as c:
        await _agent_turn(c, hooks, sid, prompted)
        await _report(c, hooks, sid, attention="blocked", blocked_on="question")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=10))
    assert len(await _alerts(p)) == 2


async def test_the_person_seeing_the_session_ends_the_wait(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        prompted = _ago(60)
        await _person_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        r = await c.post("/sessions/seen", headers=_owner(p), json={"session_id": sid})
        assert r.status_code == 200, r.text
        # What the session asks after it is a new wait, told once.
        await _agent_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        await _agent_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 2


async def test_a_compaction_in_the_middle_of_a_run_keeps_the_session_working() -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, ref = await _open(c, p, person_prompts_reported=True)
        before = await _report(c, hooks, sid, attention="working", prompt="fix the parser")
        await _open(c, p, hooks=hooks, host_ref=ref, start="compact", person_prompts_reported=True)
        row = next(
            x
            for x in (await c.get("/sessions", headers=_owner(p))).json()["sessions"]
            if x["session_id"] == sid
        )
    assert row["attention"] == "working"
    assert row["attention_since"] == before["attention_since"]


async def test_a_new_start_of_the_conversation_begins_as_your_turn() -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, ref = await _open(c, p, person_prompts_reported=True)
        await _report(c, hooks, sid, attention="working", prompt="fix the parser")
        await _open(c, p, hooks=hooks, host_ref=ref, start="clear", person_prompts_reported=True)
        row = next(
            x
            for x in (await c.get("/sessions", headers=_owner(p))).json()["sessions"]
            if x["session_id"] == sid
        )
    assert row["attention"] == "your_turn"


async def test_the_message_names_the_session_and_links_to_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, ref = await _open(c, p, person_prompts_reported=True)
        await _person_turn(
            c,
            hooks,
            sid,
            _ago(60),
            answer="The parser is split in two.\n\nShall I also move the lexer?",
        )
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    (note,) = await _alerts(p)
    assert note.title == "“mycelium · mulo” is waiting for you"
    assert ref not in note.title and sid not in note.title
    assert note.body.startswith("It finished and waits for your next instruction.")
    assert "Shall I also move the lexer?" in note.body
    assert note.body.endswith(f"/sessions?workspace={p['workspace_id']}&session={sid}")


async def test_a_prompt_time_ahead_of_the_server_counts_as_now(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """A machine whose clock runs ahead cannot make every later act look
    older than the one it reported."""
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        ahead = (dt.datetime.now(dt.UTC) + dt.timedelta(hours=1)).isoformat()
        await _person_turn(c, hooks, sid, ahead)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        r = await c.post("/sessions/seen", headers=_owner(p), json={"session_id": sid})
        assert r.status_code == 200, r.text
        await _agent_turn(c, hooks, sid, ahead)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 2


async def test_a_message_from_the_page_ends_the_wait(monkeypatch: pytest.MonkeyPatch) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True, accepts_messages=True)
        prompted = _ago(60)
        await _person_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    async with _client() as c:
        r = await c.post(
            "/sessions/send", headers=_owner(p), json={"session_id": sid, "body": "go on"}
        )
        assert r.status_code == 200, r.text
        # The relay delivers it; the end of that turn is a new wait.
        await _agent_turn(c, hooks, sid, prompted)
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 2


async def test_the_message_names_the_task_the_session_holds(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        r = await c.post("/tasks", headers=_owner(p), json={"title": "Split the parser"})
        assert r.status_code == 200, r.text
        task_id = r.json()["id"]
        r = await c.post(
            "/tasks/contract",
            headers=_owner(p),
            json={
                "task_id": task_id,
                "assertions": [{"number": 1, "kind": "judgment", "statement": "It is split."}],
                "sections": {},
            },
        )
        assert r.status_code == 200, r.text
        r = await c.post("/agent-tokens", headers=_owner(p), json={"name": "cli", "scope": "cli"})
        hooks = {"Authorization": f"Bearer {r.json()['raw']}", "X-Workspace-Id": p["workspace_id"]}
        r = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "claude_code",
                "host_ref": "cc-held",
                "project": "mycelium",
                "machine": "mulo",
                "person_prompts_reported": True,
            },
        )
        sid, key = str(r.json()["session"]["id"]), r.json()["join_key"]
        r = await c.post("/tasks/workers", headers=hooks, json={"label": "cc", "join_key": key})
        assert r.status_code in (200, 201), r.text
        worker = r.json()["id"]
        r = await c.post(f"/tasks/{task_id}/leases", headers=hooks, json={"worker_id": worker})
        assert r.status_code == 200, r.text
        await _person_turn(c, hooks, sid, _ago(60), answer="Half done.\n\nShall I go on?")
    await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    (note,) = await _alerts(p)
    assert "On task: Split the parser" in note.body
    assert "Shall I go on?" not in note.body


async def _acted_at(p: dict[str, Any], sid: str) -> dt.datetime | None:
    async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="human_api") as s:
        at: dt.datetime | None = (
            await s.execute(
                sa.text("SELECT person_acted_at FROM agent_sessions WHERE id = :id"), {"id": sid}
            )
        ).scalar_one()
    return at


async def test_messages_sent_at_once_to_one_session_are_all_queued() -> None:
    async with _client() as c:
        p = await _signup(c)
        _, sid, _ = await _open(c, p, person_prompts_reported=True, accepts_messages=True)

        async def send(text: str) -> int:
            r = await c.post(
                "/sessions/send", headers=_owner(p), json={"session_id": sid, "body": text}
            )
            return r.status_code

        # Twenty pairs: on the first version, 12 of 40 sends met the deadlock.
        for n in range(20):
            assert await asyncio.gather(send(f"a{n}"), send(f"b{n}")) == [200, 200]


@pytest.mark.parametrize(
    "said", ["2026-12-21T05:00:00", "2026-12-21", "0001-01-01T00:00:00+14:00", "garbage"]
)
async def test_a_prompt_time_that_names_no_instant_is_refused(said: str) -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        r = await c.post(
            "/sessions/report",
            headers=hooks,
            json={"session_id": sid, "attention": "your_turn", "person_prompt_at": said},
        )
    assert r.status_code == 422, r.text


async def test_a_session_open_when_its_cli_is_upgraded_is_told_once_too(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        p = await _signup(c)
        # Opened by the CLI before the upgrade, which said nothing of prompts.
        hooks, sid, _ = await _open(c, p)
        prompted = _ago(60)
        await _person_turn(c, hooks, sid, prompted)
        await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
        assert len(await _alerts(p)) == 1
        for _ in range(3):
            await _agent_turn(c, hooks, sid, prompted)
            await _pass_at(monkeypatch, p, dt.timedelta(minutes=1))
    assert len(await _alerts(p)) == 1


async def test_another_member_seeing_the_session_is_not_its_persons_act() -> None:
    async with _client() as c:
        p, other = await _signup(c), await _signup(c)
        hooks, sid, _ = await _open(c, p, person_prompts_reported=True)
        await _person_turn(c, hooks, sid, _ago(60))
        before = await _acted_at(p, sid)
        assert before is not None
        async with tenant_session(p["workspace_id"], p["user_id"], actor_kind="system") as s:
            await s.execute(
                sa.text(
                    "INSERT INTO memberships (org_id, user_id, role) VALUES (:o, :u, 'member')"
                ),
                {"o": p["workspace_id"], "u": other["user_id"]},
            )
        r = await c.post(
            "/sessions/seen",
            headers={
                **_owner(other),
                "X-Workspace-Id": p["workspace_id"],
                "X-Workspace-Role": "member",
            },
            json={"session_id": sid},
        )
        assert r.status_code == 200, r.text
    assert await _acted_at(p, sid) == before


async def test_a_resume_of_an_open_session_keeps_it_working() -> None:
    async with _client() as c:
        p = await _signup(c)
        hooks, sid, ref = await _open(c, p, person_prompts_reported=True)
        await _report(c, hooks, sid, attention="working", prompt="fix the parser")
        r = await c.post(
            "/sessions/open",
            headers=hooks,
            json={
                "agent": "claude_code",
                "host_ref": ref,
                "project": "mycelium",
                "machine": "mulo",
                "start": "resume",
                "person_prompts_reported": True,
            },
        )
    assert r.status_code == 200, r.text
    assert r.json()["session"]["attention"] == "working"
