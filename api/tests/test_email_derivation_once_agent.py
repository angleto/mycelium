"""An agent repeating ``email_to_note`` and ``email_to_task`` over MCP and
REST, with its worker and without, and under a step key (task 638b8b73).

Observed failing on fe8ff22f: a repeat of to-task naming a generic tag as its
project answers 200, where the first call answers 400."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient
from test_email_derivation_once_attack_r2 import (  # type: ignore[import-not-found]
    _another,
    _connector,
    _merge,
    _note,
    _to,
)
from test_lease_lost_surfaces import (  # type: ignore[import-not-found]
    _setup,
    _take,
    _worker,
)
from tests_helpers import as_agent

from mycelium_api.main import app
from mycelium_cli.http import WORKER_HEADER
from mycelium_core.errors import ForbiddenError
from mycelium_mcp import server as mcp

__all__ = ["_connector"]


async def _mailbox(c: AsyncClient, h: dict[str, str]) -> dict[str, Any]:
    acc = await c.post(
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
    return {"account": acc.json()["id"]}


@pytest.mark.parametrize("named", [True, False], ids=["worker", "no-worker"])
async def test_an_agent_repeats_over_mcp_and_rest(named: bool) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        agent = {**owner, "Authorization": f"Bearer {raw}"}
        agent.pop("X-Workspace-Role")
        w = await _worker(c, agent, "exec")
        await _take(c, agent, tid, w)
        box = await _mailbox(c, owner)
        mid, _s = await _another(c, owner, box)
        kw = {"worker_id": w} if named else {}
        rest = {**agent, WORKER_HEADER: w} if named else agent
        tag = (
            await c.post("/tags", headers=owner, json={"kind": "generic", "name": "late"})
        ).json()["id"]
        async with as_agent(raw):
            note = await mcp.email_to_note(token="", org_id="", message_id=mid, **kw)
            if named:
                task = await mcp.email_to_task(token="", org_id="", message_id=mid, **kw)
            else:  # an agent writes on a task only as a worker of its own
                with pytest.raises(ForbiddenError):
                    await mcp.email_to_task(token="", org_id="", message_id=mid)
                task = (await _to(c, owner, mid, "task")).json()
            again = await mcp.email_to_note(
                token="", org_id="", message_id=mid, tag_ids=[tag], **kw
            )
            assert again == note
            repeated = await mcp.email_to_task(token="", org_id="", message_id=mid, **kw)
            assert repeated["task_id"] == task["task_id"]
        assert (await _to(c, rest, mid, "note")).json()["note_id"] == note["note_id"]
        assert (await _to(c, rest, mid, "task")).json()["task_id"] == task["task_id"]
        got = (await c.get(f"/notes/{note['note_id']}", headers=owner)).json()
        assert tag in {t["id"] for t in got["tags"]}
        # merged by the agent, over MCP: the email follows
        target = await _note(c, owner, "Target")
        async with as_agent(raw):
            await mcp.merge_notes(
                token="",
                org_id="",
                source_note_id=note["note_id"],
                target_note_id=target,
                **kw,
            )
            moved = await mcp.email_to_note(token="", org_id="", message_id=mid, **kw)
        assert moved["note_id"] == target
        # a project the target does not carry
        project = await c.post("/projects", headers=owner, json={"name": "Elsewhere"})
        assert project.status_code < 300, project.text
        async with as_agent(raw):
            with pytest.raises(Exception, match="already became note"):
                await mcp.email_to_note(
                    token="", org_id="", message_id=mid, tag_ids=[project.json()["id"]], **kw
                )
        assert (await _merge(c, owner, note["note_id"], target)).status_code == 200


async def test_a_step_key_replays_the_first_answer_after_a_merge() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, raw, tid, _user = await _setup(c)
        agent = {**owner, "Authorization": f"Bearer {raw}"}
        agent.pop("X-Workspace-Role")
        w = await _worker(c, agent, "exec")
        await _take(c, agent, tid, w)
        box = await _mailbox(c, owner)
        mid, _s = await _another(c, owner, box)
        h = {
            **agent,
            WORKER_HEADER: w,
            "Idempotency-Key": f"task:{tid}:round:0:step:mail:call:0",
        }
        rs = [await c.post(f"/email/messages/{mid}/to-note", headers=h, json={}) for _ in range(3)]
        assert [r.status_code for r in rs] == [200, 200, 200], rs[0].text
        assert len({r.text for r in rs}) == 1
        assert (await _to(c, owner, mid, "note")).json() == rs[0].json()


async def test_a_repeat_naming_a_generic_tag_as_the_project() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, _tid, _user = await _setup(c)
        box = await _mailbox(c, owner)
        mid, _s = await _another(c, owner, box)
        tag = (
            await c.post("/tags", headers=owner, json={"kind": "generic", "name": "gen"})
        ).json()["id"]
        first = await _to(c, owner, mid, "task", {"project_tag_id": tag})
        assert (await _to(c, owner, mid, "task")).status_code == 200
        again = await _to(c, owner, mid, "task", {"project_tag_id": tag})
        assert again.status_code == first.status_code


async def test_a_repeat_with_an_unknown_tag_or_the_same_project() -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _raw, _tid, _user = await _setup(c)
        box = await _mailbox(c, owner)
        mid, _s = await _another(c, owner, box)
        proj = (await c.post("/projects", headers=owner, json={"name": "P"})).json()["id"]
        made = await _to(c, owner, mid, "task", {"project_tag_id": proj})
        assert made.status_code == 200, made.text
        same = await _to(c, owner, mid, "task", {"project_tag_id": proj})
        assert (same.status_code, same.json()) == (200, made.json())
        gen = (await c.post("/tags", headers=owner, json={"kind": "generic", "name": "g"})).json()[
            "id"
        ]
        bad = str(uuid.uuid4())
        r = await _to(c, owner, mid, "task", {"tag_ids": [gen, bad]})
        assert 400 <= r.status_code < 500, r.text
        got = (await c.get(f"/tasks/{made.json()['task_id']}", headers=owner)).json()
        assert gen not in {t["id"] for t in got["tags"]}
