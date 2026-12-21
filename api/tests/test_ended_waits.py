"""A wait that was ended can be put back from where waits are met, after the
page that ended it is gone (docs/adr/0129).

Found by a person's own trial in production on 2026-12-20: they ended a wait,
closed the task, reopened it and had no way to put the wait back, because
the undo lived only on the page that had ended it."""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from sqlalchemy import text
from test_held_back_surfaces import (  # type: ignore[import-not-found]
    WHY,
    _client,
    _ends_as_proposed,
    _terminal,
    _waits,
    _Ws,
    _ws,
)
from tests_helpers import as_agent

from mycelium_core.db import tenant_session
from mycelium_core.security import decode_token
from mycelium_mcp.server import remove_dependency
from mycelium_mcp.tools_notes import TOOLS as NOTE_TOOLS


async def _ended(ws: _Ws, task: str | None = None, **q: Any) -> dict[str, Any]:
    params = {**q, **({"task_id": task} if task else {})}
    r = await ws.c.get("/dependencies/ended", headers=ws.h, params=params)
    assert r.status_code == 200, r.text
    return dict(r.json())


async def _end(ws: _Ws, dep: str) -> None:
    assert (await ws.c.delete(f"/dependencies/{dep}", headers=ws.h)).status_code == 204


async def test_an_ended_wait_is_listed_on_both_tasks_and_put_back_from_there(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("write it"), await ws.task("read it")
        dep = await ws.fs(pred, succ)
        (wait,) = await _waits(ws, succ)
        await _end(ws, dep)

        on_succ, on_pred = await _ended(ws, succ), await _ended(ws, pred)
        assert on_succ == on_pred
        (gone,) = on_succ["items"]
        assert on_succ["next_cursor"] is None
        person = wait["set_by"]
        assert {k: gone[k] for k in ("id", "reason", "set_by", "set_at", "type")} == {
            "id": dep,
            "reason": WHY,
            "set_by": person,
            "set_at": wait["set_at"],
            "type": "FS",
        }
        assert (gone["ended_by"], gone["ended_by_agent"], gone["would_hold"]) == (
            person,
            False,
            True,
        )
        assert (gone["predecessor_title"], gone["successor_title"]) == ("write it", "read it")
        # Who ended it and when are one act: the log entry has the row's instant.
        user = str(decode_token(ws.token)["sub"])
        async with tenant_session(ws.org, user) as s:
            logged = (
                await s.execute(
                    text(
                        "SELECT ts = r.removed_at FROM activity_log a, removed_dependencies r "
                        "WHERE a.entity_id = r.id AND r.id = :d AND a.action = 'delete'"
                    ),
                    {"d": uuid.UUID(dep)},
                )
            ).scalar_one()
        assert logged is True

        # The same list on every door.
        async with as_agent(ws.agent):
            listed = await NOTE_TOOLS["list_ended_dependencies"](token="", org_id="", task_id=succ)
        assert listed == on_succ
        run = _terminal(c, ws, monkeypatch)
        shown = await run("show", succ)
        assert "Ended: read it waited for write it to finish" in shown
        assert f"ended by {person} on" in shown
        assert f"put back: mycelium task rewait {dep}" in shown

        await run("rewait", dep)
        assert (await _ended(ws, succ))["items"] == []
        (back,) = await _waits(ws, succ)
        assert back["holding"] is True


async def test_who_ended_it_is_said_and_putting_back_says_whether_it_would_hold() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        dep = await ws.fs(pred, succ)
        # Proposed by an agent and confirmed by the person: the act is the
        # person's, as the answer runs it in their session.
        await _ends_as_proposed(ws, dep)
        (gone,) = (await _ended(ws, succ))["items"]
        assert gone["ended_by_agent"] is False
        await ws.move(pred, "in_progress", "verify", "done")
        (gone,) = (await _ended(ws, succ))["items"]
        assert gone["would_hold"] is False
        # Put back, then ended by an agent, which it may now that it holds
        # nothing: the latest end is the one said.
        r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": dep})
        assert r.status_code == 200, r.text
        async with as_agent(ws.agent):
            await remove_dependency(token="", org_id="", dependency_id=dep)
        (gone,) = (await _ended(ws, succ))["items"]
        assert gone["ended_by_agent"] is True


async def test_an_ended_wait_set_again_is_listed_only_as_the_latest() -> None:
    """Set again, the first is not listed: put back, it would be refused as a
    twin, and an undo still open on a page is told so. Ended again, the
    latest end is the one listed."""
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        first = await ws.fs(pred, succ)
        await _end(ws, first)
        second = await ws.fs(pred, succ)
        assert (await _ended(ws, succ))["items"] == []
        r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": first})
        assert (r.status_code, r.json()["code"]) == (409, "dependency.exists")
        await _end(ws, second)
        assert [g["id"] for g in (await _ended(ws, succ))["items"]] == [second]
        # The earlier one can still be put back by its id, and then the
        # later one is the twin in place.
        r = await c.post("/dependencies/restore", headers=ws.h, json={"dependency_id": first})
        assert r.status_code == 200, r.text
        assert (await _ended(ws, succ))["items"] == []


async def test_an_ended_wait_whose_twin_is_in_place_is_not_listed() -> None:
    """As a release before this one left them: the same wait set again while
    the ended one was kept."""
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        await _end(ws, await ws.fs(pred, succ))
        user = str(decode_token(ws.token)["sub"])
        async with tenant_session(ws.org, user) as s:
            await s.execute(
                text(
                    "INSERT INTO task_dependencies (id, org_id, predecessor_id, successor_id, "
                    "type, lag_working_minutes, reason) VALUES (gen_random_uuid(), :o, :p, :s, "
                    "'FS', 0, 'set again')"
                ),
                {"o": uuid.UUID(ws.org), "p": uuid.UUID(pred), "s": uuid.UUID(succ)},
            )
        assert (await _ended(ws, succ))["items"] == []


async def test_an_ended_wait_with_a_task_in_the_bin_is_not_listed_until_it_is_back() -> None:
    async with _client() as c:
        ws = await _ws(c)
        pred, succ = await ws.task("a"), await ws.task("b")
        await _end(ws, await ws.fs(pred, succ))
        v = (await c.get(f"/tasks/{pred}", headers=ws.h)).json()["version"]
        r = await c.post(f"/tasks/{pred}/delete", headers=ws.h, json={"expected_version": v})
        assert r.status_code == 200, r.text
        assert (await _ended(ws, succ))["items"] == []
        r = await c.post(
            f"/tasks/{pred}/restore", headers=ws.h, json={"expected_version": r.json()["version"]}
        )
        assert r.status_code == 200, r.text
        assert len((await _ended(ws, succ))["items"]) == 1


async def test_the_list_is_paged_latest_first_and_kept_to_its_workspace() -> None:
    async with _client() as c:
        ws = await _ws(c)
        hub = await ws.task("hub")
        ids = []
        for n in range(7):
            dep = await ws.fs(await ws.task(f"before {n}"), hub)
            await _end(ws, dep)
            ids.append(dep)
        seen: list[str] = []
        cursor = None
        sizes = []
        # Bounded: a cursor that does not advance fails here, not by hanging.
        for _ in range(5):
            got = await _ended(ws, hub, limit=3, **({"cursor": cursor} if cursor else {}))
            sizes.append(len(got["items"]))
            seen += [g["id"] for g in got["items"]]
            cursor = got["next_cursor"]
            if not cursor:
                break
        assert sizes == [3, 3, 1]
        assert seen == ids[::-1]
        assert len((await _ended(ws))["items"]) == 7
        r = await c.get("/dependencies/ended", headers=ws.h, params={"cursor": "nonsense"})
        assert r.status_code == 422, r.text
        r = await c.get("/dependencies/ended", headers=ws.h, params={"limit": 101})
        assert r.status_code == 422, r.text

        other = await _ws(c)
        assert (await _ended(other))["items"] == []
        assert (await _ended(other, hub))["items"] == []


def test_a_credential_can_read_a_task_and_not_its_ended_waits() -> None:
    # Why `mycelium task show` must survive a refused read of the ended
    # waits (cli/tests/test_verification_cmds.py): the scope sets a member
    # grants themselves and the extension asks for hold tasks:read without
    # dependencies:read, so the second read is refused while the first is not.
    from mycelium_api.main import app as _app  # noqa: F401  (builds the derived route scopes)
    from mycelium_api.route_scopes import required_scope, scope_permits
    from mycelium_core.mcp_scopes import EXTENSION_SCOPES, SELF_SERVICE_SCOPES

    # Refused for the missing key, not because the route is unmapped.
    assert required_scope("GET", "/dependencies/ended") == "dependencies:read"
    for granted in (sorted(SELF_SERVICE_SCOPES), list(EXTENSION_SCOPES)):
        assert scope_permits("GET", "/tasks/{task_id}", granted)
        assert not scope_permits("GET", "/dependencies/ended", granted)
