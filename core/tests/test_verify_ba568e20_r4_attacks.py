"""Adversarial verification, round 4, of task ba568e20: the one-project
triggers of migration 0081 pin ``app.current_org`` to the row's org for their
own reads and give the caller its value back.

Every write is raw SQL as the app role inside a tenant session. The rule
claimed: whatever the caller does with its org setting between the write and
the commit, a blob never commits in two projects; the caller reads back the
setting it chose, after a trigger fired, after a trigger raised and the error
was caught at a savepoint; and the row's ``org_id`` the triggers pin is the
one the policy bound to the statement's org.

Run by the verifier both on the test database as migrated (owner superuser)
and in the production posture of docs/adr/0015 (tables, partitions and
trigger functions owned by a NOSUPERUSER NOBYPASSRLS role, FORCE kept).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
from sqlalchemy.ext.asyncio import AsyncSession
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _token,
    _write,
)
from test_verify_ba568e20_r2_attacks import (  # type: ignore[import-not-found]
    _embedder,
    _generic_tag,
    _owner,
    _scalar,
)
from test_verify_ba568e20_r3_attacks import (  # type: ignore[import-not-found]
    _violations,
)

from mycelium_core.db import tenant_session

__all__ = ["_embedder"]

_INSERT_TAG = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)"
_SET_ORG = "SELECT set_config('app.current_org', :o, true)"
_SET_PROJECT = "SELECT set_config('app.current_project', :p, true)"
_MISMATCH = "at most one project"
_ORG = "SELECT current_setting('app.current_org', true)"


async def _org_setting(s: AsyncSession) -> str | None:
    value: str | None = (await s.execute(text(_ORG))).scalar_one()
    return value


# ------------------------------------------- rows written under several orgs


async def test_a_bad_row_in_one_org_is_caught_after_writes_in_two_orgs_and_a_third(
    _embedder: None,
) -> None:
    """One transaction writes a consistent tag in org B, a contradicting tag
    in org A, then points the setting at a third org. Each deferred check
    must read under its own row's org."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    p = await _project(a_org, a_user, "P")
    q = await _project(a_org, a_user, "Q")
    bp = await _project(b_org, b_user, "BP")
    a_blob = await _write(a_org, a_user, _token(), project=p, tags=[])
    b_blob = await _write(b_org, b_user, _token(), project=bp, tags=[])
    with pytest.raises(Exception, match=_MISMATCH):
        async with tenant_session(str(a_org), str(a_user)) as s:
            await s.execute(text(_SET_ORG), {"o": str(b_org)})
            await s.execute(text(_INSERT_TAG), {"b": b_blob, "o": b_org, "t": bp})
            await s.execute(text(_SET_ORG), {"o": str(a_org)})
            await s.execute(text(_INSERT_TAG), {"b": a_blob, "o": a_org, "t": q})
            await s.execute(text(_SET_ORG), {"o": str(uuid.uuid4())})
    assert await _violations(a_org, a_user, a_blob) is None


async def test_a_bad_row_in_the_second_org_is_caught_when_the_setting_is_cleared(
    _embedder: None,
) -> None:
    """The mirror: the contradicting row is the one written in the org the
    caller left last, and the scalar moves rather than the tag."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    ap = await _project(a_org, a_user, "AP")
    p = await _project(b_org, b_user, "P")
    q = await _project(b_org, b_user, "Q")
    a_blob = await _write(a_org, a_user, _token(), project=None, tags=[])
    b_blob = await _write(b_org, b_user, _token(), project=None, tags=[q])
    with pytest.raises(Exception, match=_MISMATCH):
        async with tenant_session(str(a_org), str(a_user)) as s:
            await s.execute(text(_INSERT_TAG), {"b": a_blob, "o": a_org, "t": ap})
            await s.execute(text(_SET_ORG), {"o": str(b_org)})
            await s.execute(
                text("UPDATE memory_blobs SET project_id = :p WHERE id = :b"), {"p": p, "b": b_blob}
            )
            await s.execute(text(_SET_ORG), {"o": ""})
    assert await _scalar(b_blob) is None
    assert await _violations(b_org, b_user, b_blob) is None
    assert _owner("SELECT 1 FROM memory_blob_tags WHERE blob_id = :b", b=a_blob) == []


async def test_consistent_rows_in_two_orgs_commit_with_the_setting_cleared(
    _embedder: None,
) -> None:
    """The pin must not refuse what is legal: a consistent tag in each of two
    orgs, the setting cleared before commit."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    ap = await _project(a_org, a_user, "AP")
    bp = await _project(b_org, b_user, "BP")
    a_blob = await _write(a_org, a_user, _token(), project=ap, tags=[])
    b_blob = await _write(b_org, b_user, _token(), project=bp, tags=[])
    async with tenant_session(str(a_org), str(a_user)) as s:
        await s.execute(text(_INSERT_TAG), {"b": a_blob, "o": a_org, "t": ap})
        await s.execute(text(_SET_ORG), {"o": str(b_org)})
        await s.execute(text(_INSERT_TAG), {"b": b_blob, "o": b_org, "t": bp})
        await s.execute(text(_SET_ORG), {"o": ""})
    assert [
        r[0] for r in _owner("SELECT tag_id FROM memory_blob_tags WHERE blob_id = :b", b=a_blob)
    ] == [ap]
    assert [
        r[0] for r in _owner("SELECT tag_id FROM memory_blob_tags WHERE blob_id = :b", b=b_blob)
    ] == [bp]


async def test_a_tag_row_cannot_be_written_for_a_blob_of_another_org(
    _embedder: None,
) -> None:
    """Blob in A, setting B: the row names org A (refused by the policy) or
    org B (refused by the composite key). Either way nothing lands."""
    a_org, a_user = await _org()
    b_org, _b_user = await _org()
    p = await _project(a_org, a_user, "P")
    q = await _project(a_org, a_user, "Q")
    blob = await _write(a_org, a_user, _token(), project=p, tags=[])
    for row_org in (a_org, b_org):
        with pytest.raises(Exception):  # noqa: B017
            async with tenant_session(str(a_org), str(a_user)) as s:
                await s.execute(text(_SET_ORG), {"o": str(b_org)})
                await s.execute(text(_INSERT_TAG), {"b": blob, "o": row_org, "t": q})
                await s.execute(text(_SET_ORG), {"o": ""})
    assert await _violations(a_org, a_user, blob) is None


async def test_the_checks_see_siblings_written_under_an_armed_project(
    _embedder: None,
) -> None:
    """The scalar is set while the project setting is armed on another
    project, then a contradicting tag is written under a third, then the org
    is cleared. The checks clear the project and pin the org."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    r = await _project(org, user, "R")
    blob = await _write(org, user, _token(), project=None, tags=[])
    with pytest.raises(Exception, match=_MISMATCH):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                text("UPDATE memory_blobs SET project_id = :p WHERE id = :b"), {"p": p, "b": blob}
            )
            await s.execute(text(_SET_PROJECT), {"p": str(r)})
            await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": q})
            await s.execute(text(_SET_ORG), {"o": ""})
    assert await _violations(org, user, blob) is None


# --------------------------------------------- the caller's setting survives


async def test_the_setting_is_given_back_when_a_deferred_check_raises_at_a_savepoint(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=p, tags=[])
    elsewhere = str(uuid.uuid4())
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SAVEPOINT v"))
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": q})
        await s.execute(text(_SET_ORG), {"o": elsewhere})
        with pytest.raises(Exception, match=_MISMATCH):
            await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        await s.execute(text("ROLLBACK TO SAVEPOINT v"))
        # rolled back to the savepoint: the setting the session had there
        assert await _org_setting(s) == str(org)
    assert await _violations(org, user, blob) is None
    # The savepoint taken while the setting differs from the row's org: the
    # value restored must be the caller's, not the row's the trigger pinned.
    with pytest.raises(Exception, match=_MISMATCH):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": q})
            await s.execute(text(_SET_ORG), {"o": elsewhere})
            await s.execute(text("SAVEPOINT w"))
            with pytest.raises(Exception, match=_MISMATCH):
                await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
            await s.execute(text("ROLLBACK TO SAVEPOINT w"))
            assert await _org_setting(s) == elsewhere
            await s.execute(text("SET CONSTRAINTS ALL DEFERRED"))
    assert await _violations(org, user, blob) is None


async def test_the_setting_is_given_back_when_the_before_trigger_raises_at_a_savepoint(
    _embedder: None,
) -> None:
    """A second project tag: the BEFORE trigger pins, then raises."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SAVEPOINT v"))
        with pytest.raises(Exception, match=_MISMATCH):
            await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": q})
        await s.execute(text("ROLLBACK TO SAVEPOINT v"))
        assert await _org_setting(s) == str(org)
    assert await _violations(org, user, blob) is None


async def test_the_app_setting_holds_for_the_next_statement_after_each_trigger(
    _embedder: None,
) -> None:
    """The app's own SET LOCAL survives every kind of trigger firing: the
    BEFORE on insert and on update, and both deferred checks fired early.
    Also with the setting never set in the session before (a fresh backend
    reaches the triggers with the placeholder unknown)."""
    org, user = await _org()
    p = await _project(org, user, "P")
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=None, tags=[])
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text("SET LOCAL app.current_org = '" + str(org) + "'"))
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": p})
        assert await _org_setting(s) == str(org)
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": g})
        await s.execute(
            text("UPDATE memory_blob_tags SET created_at = created_at WHERE blob_id = :b"),
            {"b": blob},
        )
        assert await _org_setting(s) == str(org)
        await s.execute(
            text("UPDATE memory_blobs SET project_id = :p WHERE id = :b"), {"p": p, "b": blob}
        )
        await s.execute(text("SET CONSTRAINTS ALL IMMEDIATE"))
        assert await _org_setting(s) == str(org)
        # the next statement is scoped by the caller's org, not by a leak
        n = (
            await s.execute(
                text("SELECT count(*) FROM memory_blob_tags WHERE blob_id = :b"), {"b": blob}
            )
        ).scalar_one()
        assert n == 2
    assert await _violations(org, user, blob) is None


# ------------------------------------- the BEFORE trigger and the row's org


async def test_the_before_trigger_reads_nothing_of_an_org_the_statement_is_not_in(
    _embedder: None,
) -> None:
    """The pin's premise: the row's org_id is the one the policy's WITH CHECK
    bound to the statement's org. For the BEFORE trigger it is not yet:
    PostgreSQL runs BEFORE ROW triggers before the WITH CHECK options. A
    caller in org A inserting a row that names org B makes the trigger read
    org B's tags and blob tags, and its error names org B's project tag.

    The statement is refused either way; what must not happen is that the
    refusal depends on, or carries, org B's data."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    b_p = await _project(b_org, b_user, "BP")
    b_q = await _project(b_org, b_user, "BQ")
    b_blob = await _write(b_org, b_user, _token(), project=None, tags=[b_p])
    with pytest.raises(Exception) as caught:
        async with tenant_session(str(a_org), str(a_user)) as s:
            await s.execute(text(_INSERT_TAG), {"b": b_blob, "o": b_org, "t": b_q})
    message = str(caught.value)
    assert str(b_p) not in message, f"org A read org B's project tag: {message}"
    # Round 3's trigger read under the statement's org, saw no tag of org B
    # and refused with the generic foreign-key error, whatever org B holds.
    assert "at most one project" not in message, message
