"""A note written in no project is read by every member of its workspace.

Tool descriptions called such a note "personal" and moving it into a project
"sharing it" (task 0c5e42dd). The reading boundary is the workspace
(docs/adr/0101): a member, a guest included, opens the note by its id and
finds it in the list. This pins the behaviour the descriptions contradict; it
passes on the revision that carries them, since the defect is their text.
"""

from __future__ import annotations

import uuid

import pytest
from httpx import ASGITransport, AsyncClient

from mycelium_api.main import app


async def _signup(c: AsyncClient, name: str) -> tuple[dict[str, str], str]:
    email = f"{uuid.uuid4().hex[:10]}@example.test"
    su = (
        await c.post(
            "/auth/signup",
            json={"email": email, "password": "pw-strong-123", "workspace_name": name},
        )
    ).json()
    return {"Authorization": f"Bearer {su['token']}", "X-Workspace-Id": su["workspace_id"]}, email


@pytest.mark.parametrize("role", ["member", "guest"])
async def test_a_projectless_note_is_read_by_another_member(role: str) -> None:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as c:
        owner, _ = await _signup(c, "Shared")
        other, email = await _signup(c, "Theirs")
        added = await c.post(
            "/workspaces/me/members",
            headers={**owner, "X-Workspace-Role": "owner"},
            json={"email": email, "role": role},
        )
        assert added.status_code == 200, added.text
        word = f"zorblax{uuid.uuid4().hex[:6]}"
        made = await c.post(
            "/notes",
            headers=owner,
            json={"kind": "text", "title": word, "transcript": f"{word} written in no project"},
        )
        assert made.status_code in (200, 201), made.text

        reader = {
            "Authorization": other["Authorization"],
            "X-Workspace-Id": owner["X-Workspace-Id"],
        }
        got = await c.get(f"/notes/{made.json()['id']}", headers=reader)
        assert got.status_code == 200, got.text
        listed = await c.get("/notes", headers=reader)
        assert listed.status_code == 200, listed.text
        assert word in listed.text
