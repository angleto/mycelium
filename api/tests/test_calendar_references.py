"""A calendar or a person of another workspace is answered as one that exists
nowhere, and nothing is written about it (task 23a2d02a).

A foreign key does not apply the row rules: it accepts a row the caller cannot
read, so the service has to look for it first. Before it did, on 80f0abfd:

- another workspace's calendar, or its person, was assigned with 204, and an id
  that exists nowhere answered 500: the difference said which ids exist;
- a holiday written on another workspace's calendar took that day from its
  owner for good. The day is unique for each calendar, so the owner's own add
  read as "already there", was accepted, and the day was in no list.
"""

from __future__ import annotations

import uuid
from typing import Any

import pytest
from httpx import ASGITransport, AsyncClient, Response
from sqlalchemy import delete, func, select
from tests_helpers import stdio_agent

from mycelium_api.main import app
from mycelium_core.db import tenant_session
from mycelium_core.errors import NotFoundError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.calendar import CalendarHoliday, UserCalendar
from mycelium_core.models.membership import Membership, Role
from mycelium_mcp import server as mcp_server

_DAY = "2026-08-15"


async def _workspace(c: AsyncClient) -> dict[str, Any]:
    made = (
        await c.post(
            "/auth/signup",
            json={
                "email": f"{uuid.uuid4().hex[:10]}@example.test",
                "password": "pw-strong-123",
                "workspace_name": "W",
            },
        )
    ).json()
    headers = {
        "Authorization": f"Bearer {made['token']}",
        "X-Workspace-Id": made["workspace_id"],
        "X-Workspace-Role": "owner",
    }
    calendar = (await c.get("/calendars", headers=headers)).json()[0]["id"]
    return {**made, "headers": headers, "calendar": calendar}


async def _written(w: dict[str, Any]) -> tuple[list[Any], list[Any], int]:
    """The assignments of a workspace, its holidays, and its log entries on them."""
    async with tenant_session(w["workspace_id"], w["user_id"]) as s:
        assigned = await s.execute(select(UserCalendar.user_id, UserCalendar.calendar_id))
        days = await s.execute(select(CalendarHoliday.calendar_id, CalendarHoliday.day))
        logged = await s.scalar(
            select(func.count())
            .select_from(ActivityLog)
            .where(ActivityLog.entity.in_(("user_calendar", "calendar")))
        )
        return list(assigned.tuples()), list(days.tuples()), int(logged or 0)


async def _joins(user_id: str, w: dict[str, Any]) -> None:
    org = uuid.UUID(w["workspace_id"])
    async with tenant_session(str(org), w["user_id"]) as s:
        s.add(Membership(org_id=org, user_id=uuid.UUID(user_id), role=Role.member))


async def _leaves(user_id: str, w: dict[str, Any]) -> None:
    org = uuid.UUID(w["workspace_id"])
    async with tenant_session(str(org), w["user_id"]) as s:
        await s.execute(
            delete(Membership).where(
                Membership.org_id == org, Membership.user_id == uuid.UUID(user_id)
            )
        )


async def _assign(c: AsyncClient, w: dict[str, Any], user_id: str, calendar_id: str) -> Response:
    return await c.put(
        f"/users/{user_id}/calendar",
        headers=w["headers"],
        json={"user_id": user_id, "calendar_id": calendar_id, "daily_capacity_h": "8"},
    )


def _refusal(r: Response) -> tuple[int, dict[str, Any]]:
    """What a caller can compare: all of it but the id each answer has of its own."""
    return r.status_code, {k: v for k, v in r.json().items() if k != "correlation_id"}


@pytest.fixture
async def c() -> Any:
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://t") as client:
        yield client


@pytest.mark.parametrize("already", [False, True], ids=["first", "change"])
async def test_a_calendar_of_another_workspace_answers_as_one_that_exists_nowhere(
    c: AsyncClient, already: bool
) -> None:
    mine, theirs = await _workspace(c), await _workspace(c)
    if already:
        own = await _assign(c, mine, mine["user_id"], mine["calendar"])
        assert own.status_code == 204
    before = await _written(mine)
    # The reading sees a write when there is one, or "nothing written" says nothing.
    assert (len(before[0]), before[2]) == ((1, 1) if already else (0, 0))

    foreign = await _assign(c, mine, mine["user_id"], theirs["calendar"])
    assert await _written(mine) == before
    nowhere = await _assign(c, mine, mine["user_id"], str(uuid.uuid4()))

    assert foreign.status_code == 404
    assert _refusal(foreign) == _refusal(nowhere)
    assert await _written(mine) == before


async def test_the_callers_own_other_workspace_is_another_workspace(c: AsyncClient) -> None:
    """Being a member there gives nothing here, and takes nothing from here."""
    mine, other = await _workspace(c), await _workspace(c)
    await _joins(mine["user_id"], other)
    foreign = await _assign(c, mine, mine["user_id"], other["calendar"])
    assert foreign.status_code == 404
    own = await _assign(c, mine, mine["user_id"], mine["calendar"])
    assert own.status_code == 204


async def test_a_person_of_another_workspace_answers_as_one_who_exists_nowhere(
    c: AsyncClient,
) -> None:
    mine, theirs = await _workspace(c), await _workspace(c)
    before = await _written(mine)
    foreign = await _assign(c, mine, theirs["user_id"], mine["calendar"])
    assert await _written(mine) == before
    nowhere = await _assign(c, mine, str(uuid.uuid4()), mine["calendar"])
    assert foreign.status_code == 404
    assert _refusal(foreign) == _refusal(nowhere)

    # A member is assigned, and is a stranger again once the membership ends.
    await _joins(theirs["user_id"], mine)
    assert (await _assign(c, mine, theirs["user_id"], mine["calendar"])).status_code == 204
    await _leaves(theirs["user_id"], mine)
    gone = await _assign(c, mine, theirs["user_id"], mine["calendar"])
    assert _refusal(gone) == _refusal(foreign)


async def test_a_holiday_on_another_workspaces_calendar_leaves_the_day_to_its_owner(
    c: AsyncClient,
) -> None:
    mine, theirs = await _workspace(c), await _workspace(c)
    before = await _written(mine)

    answers = [
        await c.post(f"/calendars/{calendar}/holidays", headers=mine["headers"], json={"day": _DAY})
        for calendar in (theirs["calendar"], str(uuid.uuid4()))
    ]
    assert answers[0].status_code == 404
    assert _refusal(answers[0]) == _refusal(answers[1])
    assert await _written(mine) == before

    url = f"/calendars/{theirs['calendar']}/holidays"
    for _ in range(2):  # the second is a day already there, accepted as before
        added = await c.post(url, headers=theirs["headers"], json={"day": _DAY})
        assert added.status_code == 204
    assert (await c.get(url, headers=theirs["headers"])).json() == [{"day": _DAY}]


async def test_reading_and_removing_a_holiday_tell_nothing_of_another_workspace(
    c: AsyncClient,
) -> None:
    """The other two operations by id write no reference: they were right before."""
    mine, theirs = await _workspace(c), await _workspace(c)
    url = f"/calendars/{theirs['calendar']}/holidays"
    assert (await c.post(url, headers=theirs["headers"], json={"day": _DAY})).status_code == 204

    for calendar in (theirs["calendar"], str(uuid.uuid4())):
        at = f"/calendars/{calendar}/holidays"
        read = await c.get(at, headers=mine["headers"])
        assert (read.status_code, read.json()) == (200, [])
        assert (await c.delete(f"{at}/{_DAY}", headers=mine["headers"])).status_code == 204

    assert (await c.get(url, headers=theirs["headers"])).json() == [{"day": _DAY}]


async def test_over_mcp_the_same_references_are_refused(c: AsyncClient) -> None:
    mine, theirs = await _workspace(c), await _workspace(c)
    token, org = mine["token"], mine["workspace_id"]
    await stdio_agent(token, uuid.UUID(org))
    before = await _written(mine)
    nowhere = str(uuid.uuid4())

    async def refused(call: Any) -> str:
        with pytest.raises(NotFoundError) as refusal:
            await call
        return str(refusal.value)

    def assign(user_id: str, calendar_id: str) -> Any:
        return mcp_server.set_user_calendar(
            token=token,
            org_id=org,
            user_id=user_id,
            calendar_id=calendar_id,
            daily_capacity_h=8,
        )

    def close(calendar_id: str) -> Any:
        return mcp_server.add_holiday(token=token, org_id=org, calendar_id=calendar_id, day=_DAY)

    me, my_calendar = mine["user_id"], mine["calendar"]
    for theirs_call, nowhere_call in (
        (assign(me, theirs["calendar"]), assign(me, nowhere)),
        (assign(theirs["user_id"], my_calendar), assign(nowhere, my_calendar)),
        (close(theirs["calendar"]), close(nowhere)),
    ):
        assert await refused(theirs_call) == await refused(nowhere_call)
    assert await _written(mine) == before
