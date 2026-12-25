"""The sweep takes the releases past their time and no other (task b2b4f38b).

What the function of the database refuses and whom it reaches is in
``core/tests/test_method_release_tables.py``.
"""

from __future__ import annotations

import os
import uuid
from collections.abc import Awaitable, Mapping

import pytest
import sqlalchemy as sa
from sqlalchemy import select
from tests_methods import Who, lock_of, make_note, make_project, signup, upload_of

from mycelium_core.archive import Content
from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.methods import MethodRelease
from mycelium_core.services import methods
from mycelium_worker import main, methods_retention


async def _made(who: Who, project: uuid.UUID, version: str) -> MethodRelease:
    note = await make_note(who, project, f"Rules of {version}.\n")
    return await _build(who, project, upload_of(await lock_of(who, {"R.md": note}), version))


async def _build(who: Who, project: uuid.UUID, uploaded: Mapping[str, Content]) -> MethodRelease:
    async with who.session() as s:
        return await methods.build(
            s, org_id=who.org, actor_id=who.user, project_id=project, uploaded=uploaded
        )


async def _activate(who: Who, release: MethodRelease) -> None:
    async with who.session() as s:
        now = await methods.bundle_for(s)
        await methods.activate(
            s,
            org_id=who.org,
            actor_id=who.user,
            release_id=release.id,
            manifest_sha256=release.manifest_sha256,
            replaces=now.activation.id if now.release and now.activation else None,
        )


def _age(who: Who, days: int) -> None:
    """Past the triggers, which keep a release as it was written."""
    engine = sa.create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])
    with engine.begin() as c:
        c.execute(sa.text("SET LOCAL session_replication_role = replica"))
        for sql in (
            "UPDATE method_releases SET created_at = created_at - make_interval(days => :d)"
            " WHERE person_id = :p",
            "UPDATE method_activations SET ended_at = ended_at - make_interval(days => :d)"
            " WHERE person_id = :p",
        ):
            c.execute(sa.text(sql), {"d": days, "p": who.user})
    engine.dispose()


async def _left(who: Who) -> dict[str, str | None]:
    """The rows there are, each with why it is empty."""
    async with who.session() as s:
        rows = await s.execute(select(MethodRelease.declared_version, MethodRelease.emptied_why))
    return {version: why for version, why in rows}


async def _refused(work: Awaitable[object]) -> MessageCode:
    with pytest.raises(DomainError) as refused:
        await work
    return refused.value.code


async def test_a_release_past_its_time_goes_and_the_active_one_stays(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = await signup()
    project = await make_project(who)
    await _made(who, project, "never")
    await _activate(who, await _made(who, project, "replaced"))
    await _activate(who, await _made(who, project, "active"))
    monkeypatch.setattr(methods_retention, "_all_workspaces", _only(who.org))

    _age(who, 31)
    await _made(who, project, "new")
    assert await methods_retention.run_once() == 1
    assert await _left(who) == {"replaced": None, "active": None, "new": None}
    _age(who, 60)  # 91 days for the first three, 60 for the last
    assert await methods_retention.run_once() == 2
    assert await _left(who) == {"replaced": "expired", "active": None}


async def test_an_expired_release_says_so_and_can_be_made_again(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Before, its activation went with it, and a person who had stopped the
    methods 91 days ago read that no release had ever been approved."""
    who = await signup()
    project = await make_project(who)
    uploaded = upload_of(await lock_of(who, {"R.md": await make_note(who, project, "One.\n")}))
    release = await _build(who, project, uploaded)
    await _activate(who, release)
    async with who.session() as s:
        open_ = (await methods.bundle_for(s)).activation
        assert open_ is not None
        await methods.stop(s, org_id=who.org, actor_id=who.user, activation_id=open_.id)
    monkeypatch.setattr(methods_retention, "_all_workspaces", _only(who.org))
    _age(who, 91)
    assert await methods_retention.run_once() == 1

    async with who.session() as s:
        found = await methods.bundle_for(s)
        assert (found.release, found.why_none) == (None, methods.NoBundle.stopped)
        assert found.activation is not None and found.activation.release_id == release.id
        row = await methods.get(s, release_id=release.id)
        assert await _refused(methods.diff(s, row, None)) is MessageCode.METHODS_EXPIRED
    assert await _refused(_activate(who, release)) is MessageCode.METHODS_EXPIRED
    again = await _build(who, project, uploaded)
    assert again.id != release.id and again.manifest_sha256 == release.manifest_sha256
    await _activate(who, again)
    async with who.session() as s:
        assert (await methods.bundle_for(s)).release is not None


def _only(org: uuid.UUID):  # type: ignore[no-untyped-def]
    async def workspaces() -> list[uuid.UUID]:
        return [org]

    return workspaces


async def test_a_workspace_that_fails_leaves_the_others_done(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    who = await signup()
    await _made(who, await make_project(who), "never")
    _age(who, 31)
    broken = uuid.uuid4()

    async def both() -> list[uuid.UUID]:
        return [broken, who.org]

    async def owner(org: uuid.UUID) -> uuid.UUID:
        if org == broken:
            raise RuntimeError("no owner to read")
        return who.user

    monkeypatch.setattr(methods_retention, "_all_workspaces", both)
    monkeypatch.setattr(methods_retention, "_owner_of", owner)
    assert await methods_retention.run_once() == 1
    assert await _left(who) == {}


def test_the_worker_runs_it() -> None:
    assert methods_retention.run_forever in main._enabled_jobs()
