"""Adversarial verification, round 3, of task ba568e20: the one-project rule
held by the database after the any-column triggers and the composite foreign
key of migration 0081.

Every write is raw SQL: as the app role inside a tenant session unless the
test says it runs as the owner. The rule claimed: a blob names at most one
project, a project tag never contradicts the scalar, and no UPDATE of any
column of ``memory_blob_tags`` or of ``memory_blobs.project_id`` gets past
the database, whatever role issues it.
"""

from __future__ import annotations

import contextlib
import uuid

import pytest
import sqlalchemy as sa
from sqlalchemy import text
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _project_tags_of,
    _search,
    _token,
    _write,
)
from test_verify_ba568e20_r2_attacks import (  # type: ignore[import-not-found]
    _embedder,
    _generic_tag,
    _owner,
    _raw,
    _scalar,
    _tag_rows,
)

from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session

__all__ = ["_embedder"]


async def _raw_txn(org: uuid.UUID, user: uuid.UUID, *stmts: tuple[str, dict[str, object]]) -> None:
    """Several statements in one tenant transaction, committed at the end."""
    async with tenant_session(str(org), str(user)) as s:
        for sql, params in stmts:
            await s.execute(text(sql), params)


async def _violations(org: uuid.UUID, user: uuid.UUID, blob: uuid.UUID) -> str | None:
    """None when the blob obeys the rule; otherwise a description of the breach."""
    rows = await _tag_rows(blob)
    scalar = await _scalar(blob)
    tags = await _project_tags_of(org, user, blob)
    state = f"scalar={scalar} rows={rows}"
    if len(tags) > 1:
        return "two project tags: " + state
    if scalar is not None and any(t != scalar for t in tags):
        return "a project tag contradicts the scalar: " + state
    if any(stored != real for _t, stored, real in rows):
        return "a stored kind differs from the tag's: " + state
    return None


_INSERT_TAG = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)"
_SWITCH_ORG = "SELECT set_config('app.current_org', :o, true)"


# ---------------------------------------------- the deferred checks and RLS


async def test_the_tag_check_at_commit_is_not_blinded_by_switching_the_org(
    _embedder: None,
) -> None:
    """The deferred tag check reads the blob's scalar under the policy of
    memory_blobs, as the invoker, at commit. The app role chooses the org
    GUC; pointing it elsewhere after the insert hides the blob from the check.
    """
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    blob = await _write(org, user, word, project=p, tags=[])
    with contextlib.suppress(Exception):  # the refusal is the expected outcome
        await _raw_txn(
            org,
            user,
            (_INSERT_TAG, {"b": blob, "o": org, "t": q}),
            (_SWITCH_ORG, {"o": str(uuid.uuid4())}),
        )
    in_p, in_q = await _search(org, user, p, word), await _search(org, user, q, word)
    breach = await _violations(org, user, blob)
    assert breach is None, f"{breach} in_p={blob in in_p} in_q={blob in in_q}"


async def test_the_scalar_check_at_commit_is_not_blinded_by_switching_the_org(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[q])
    with contextlib.suppress(Exception):
        await _raw_txn(
            org,
            user,
            ("UPDATE memory_blobs SET project_id = :p WHERE id = :b", {"p": p, "b": blob}),
            (_SWITCH_ORG, {"o": str(uuid.uuid4())}),
        )
    assert await _violations(org, user, blob) is None


async def test_the_tag_check_at_commit_is_not_blinded_by_clearing_the_org(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=p, tags=[p])
    with contextlib.suppress(Exception):
        await _raw_txn(
            org,
            user,
            ("UPDATE memory_blob_tags SET tag_id = :q WHERE blob_id = :b", {"q": q, "b": blob}),
            (_SWITCH_ORG, {"o": ""}),
        )
    assert await _violations(org, user, blob) is None


# ------------------------------------------------- every column of the row


async def test_an_update_that_keeps_the_key_and_changes_nothing_is_accepted(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=p, tags=[p, g])
    before = await _tag_rows(blob)
    await _raw(org, user, "UPDATE memory_blob_tags SET tag_id = tag_id WHERE blob_id = :b", b=blob)
    await _raw(
        org, user, "UPDATE memory_blob_tags SET tag_kind = tag_kind WHERE blob_id = :b", b=blob
    )
    await _raw(
        org,
        user,
        "UPDATE memory_blob_tags SET created_at = created_at - interval '1 day' WHERE blob_id = :b",
        b=blob,
    )
    await _raw(org, user, "UPDATE memory_blob_tags SET org_id = org_id WHERE blob_id = :b", b=blob)
    assert await _tag_rows(blob) == before
    assert await _violations(org, user, blob) is None


async def test_moving_a_tag_row_to_another_org_is_refused(_embedder: None) -> None:
    org, user = await _org()
    other, _u2 = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=p, tags=[p])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(
            org, user, "UPDATE memory_blob_tags SET org_id = :o WHERE blob_id = :b", o=other, b=blob
        )
    # as the owner, past RLS: the composite FK to the blob and the tag's org hold
    with pytest.raises(Exception):  # noqa: B017
        _owner("UPDATE memory_blob_tags SET org_id = :o WHERE blob_id = :b", o=other, b=blob)
    assert await _violations(org, user, blob) is None


async def test_swapping_blob_id_between_two_rows_in_one_statement_is_checked(
    _embedder: None,
) -> None:
    """Two blobs with scalars P and Q and matching tags. One statement swaps
    the rows' blobs: each blob ends with the other project's tag."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    a = await _write(org, user, _token(), project=p, tags=[p])
    b = await _write(org, user, _token(), project=q, tags=[q])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET blob_id = CASE WHEN blob_id = :a THEN :b ELSE :a END "
            "WHERE blob_id IN (:a, :b) AND tag_id IN (:p, :q)",
            a=a,
            b=b,
            p=p,
            q=q,
        )
    assert await _violations(org, user, a) is None
    assert await _violations(org, user, b) is None


async def test_swapping_project_tags_between_two_unscoped_blobs_keeps_one_each(
    _embedder: None,
) -> None:
    """No scalars: the swap ends consistent. Refused or accepted, each blob
    must still carry one project tag and the rows must be intact."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    a = await _write(org, user, _token(), project=None, tags=[p])
    b = await _write(org, user, _token(), project=None, tags=[q])
    with contextlib.suppress(Exception):  # a conservative refusal is acceptable here
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET tag_id = CASE WHEN tag_id = :p THEN :q ELSE :p END "
            "WHERE blob_id IN (:a, :b) AND tag_id IN (:p, :q)",
            a=a,
            b=b,
            p=p,
            q=q,
        )
    for blob in (a, b):
        assert await _violations(org, user, blob) is None
        assert len(await _project_tags_of(org, user, blob)) == 1


async def test_moving_two_project_rows_onto_one_blob_in_one_statement_is_refused(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    a = await _write(org, user, _token(), project=None, tags=[p])
    b = await _write(org, user, _token(), project=None, tags=[q])
    c = await _write(org, user, _token(), project=None, tags=[])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET blob_id = :c WHERE blob_id IN (:a, :b)",
            a=a,
            b=b,
            c=c,
        )
    for blob in (a, b, c):
        assert await _violations(org, user, blob) is None


# ------------------------------------------------------- deferred ordering


async def test_statements_consistent_only_at_commit_are_accepted(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=p, tags=[p])
    await _raw_txn(
        org,
        user,
        ("UPDATE memory_blob_tags SET tag_id = :q WHERE blob_id = :b", {"q": q, "b": blob}),
        ("UPDATE memory_blobs SET project_id = :q WHERE id = :b", {"q": q, "b": blob}),
    )
    assert await _scalar(blob) == q
    assert await _project_tags_of(org, user, blob) == {q}


async def test_statements_inconsistent_only_at_commit_are_refused(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(Exception):  # noqa: B017
        await _raw_txn(
            org,
            user,
            ("UPDATE memory_blobs SET project_id = :p WHERE id = :b", {"p": p, "b": blob}),
            ("UPDATE memory_blob_tags SET tag_id = :q WHERE blob_id = :b", {"q": q, "b": blob}),
        )
    assert await _violations(org, user, blob) is None
    assert await _scalar(blob) is None


async def test_checking_immediately_does_not_skip_the_check(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=p, tags=[])
    with pytest.raises(Exception):  # noqa: B017
        await _raw_txn(
            org,
            user,
            ("SET CONSTRAINTS ALL IMMEDIATE", {}),
            (_INSERT_TAG, {"b": blob, "o": org, "t": q}),
        )
    assert await _violations(org, user, blob) is None


# ------------------------------------------------------------- owner role


async def test_the_owner_cannot_relabel_or_move_a_row_either(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    g = await _generic_tag(org, user)
    a = await _write(org, user, _token(), project=p, tags=[p, g])
    b = await _write(org, user, _token(), project=None, tags=[q])
    for sql, params in (
        (
            "UPDATE memory_blob_tags SET tag_kind = 'generic' WHERE blob_id = :a AND tag_id = :p",
            {"a": a, "p": p},
        ),
        (
            "UPDATE memory_blob_tags SET tag_kind = 'project' WHERE blob_id = :a AND tag_id = :g",
            {"a": a, "g": g},
        ),
        (
            "UPDATE memory_blob_tags SET blob_id = :a WHERE blob_id = :b AND tag_id = :q",
            {"a": a, "b": b, "q": q},
        ),
        (
            "UPDATE memory_blob_tags SET tag_id = :q WHERE blob_id = :a AND tag_id = :p",
            {"a": a, "p": p, "q": q},
        ),
    ):
        with pytest.raises(Exception):  # noqa: B017
            _owner(sql, **params)
    assert await _violations(org, user, a) is None
    assert await _violations(org, user, b) is None


# --------------------------------------------------- the app role's reach


def _app_engine() -> sa.Engine:
    url = sa.engine.make_url(get_settings().database_url).set(drivername="postgresql+psycopg")
    return sa.create_engine(url)


@pytest.mark.parametrize(
    "sql",
    [
        "SET session_replication_role = replica",
        "ALTER TABLE memory_blob_tags DISABLE TRIGGER ALL",
        "ALTER TABLE memory_blob_tags DISABLE TRIGGER trg_memory_blob_tags_set_kind",
        "ALTER TABLE memory_blob_tags DROP CONSTRAINT fk_memory_blob_tags_tag_kind",
        "ALTER TABLE memory_blobs DISABLE TRIGGER trg_memory_blobs_scalar_agrees_with_tags",
        "ALTER TABLE memory_blobs_p0 DISABLE TRIGGER ALL",
        "DROP TRIGGER trg_tags_kind_is_immutable ON tags",
        "CREATE OR REPLACE FUNCTION memory_blob_tags_set_kind() RETURNS trigger "
        "LANGUAGE plpgsql AS $$BEGIN RETURN NEW; END$$",
        "ALTER TABLE memory_blob_tags NO FORCE ROW LEVEL SECURITY",
    ],
)
def test_the_app_role_cannot_switch_the_rule_off(sql: str) -> None:
    engine = _app_engine()
    try:
        with engine.connect() as conn:
            assert conn.execute(sa.text("SELECT current_user")).scalar() == "mycelium_app"
            with pytest.raises(sa.exc.DBAPIError):
                conn.execute(sa.text(sql))
            conn.rollback()
    finally:
        engine.dispose()


async def test_a_tag_keeps_its_kind_with_a_named_refusal(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    await _write(org, user, _token(), project=p, tags=[p])
    with pytest.raises(Exception, match="a tag keeps its kind"):
        await _raw(org, user, "UPDATE tags SET kind = 'generic' WHERE id = :p", p=p)
