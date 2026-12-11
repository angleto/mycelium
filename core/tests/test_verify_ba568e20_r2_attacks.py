"""Adversarial verification, round 2, of task ba568e20: the one-project rule
held by the database (migration 0081).

Every write here is raw SQL as the app role inside a tenant session, i.e.
what any code path (a future service, a script, a bug) can issue without
going through ``memory_svc``. The rule claimed: a blob names at most one
project, and a project tag never contradicts the scalar, "held by the
database". The denormalised ``memory_blob_tags.tag_kind`` is claimed not to
drift because "a tag keeps its kind".
"""

from __future__ import annotations

import asyncio
import contextlib
import uuid
from collections.abc import Iterator
from typing import Any

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from sqlalchemy import text
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _project_tags_of,
    _search,
    _token,
    _write,
)

from mycelium_core.config import get_settings
from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.models.tag import TagKind
from mycelium_core.services import taxonomy


@pytest.fixture
def _embedder() -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    try:
        yield
    finally:
        set_embedder_override(None)


async def _raw(org: uuid.UUID, user: uuid.UUID, sql: str, **params: object) -> None:
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text(sql), params)


def _owner(sql: str, **params: object) -> list[sa.Row[Any]]:
    """Run as the owner role (sees every row; RLS opens to it)."""
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            res = conn.execute(sa.text(sql), params)
            return list(res) if res.returns_rows else []
    finally:
        engine.dispose()


async def _tag_rows(blob: uuid.UUID) -> list[tuple[uuid.UUID, str, str]]:
    """(tag_id, denormalised kind, the tag's real kind), as the owner."""
    rows = _owner(
        "SELECT bt.tag_id, bt.tag_kind::text, t.kind::text FROM memory_blob_tags bt "
        "JOIN tags t ON t.id = bt.tag_id WHERE bt.blob_id = :b ORDER BY 1",
        b=blob,
    )
    return [(r[0], r[1], r[2]) for r in rows]


async def _scalar(blob: uuid.UUID) -> uuid.UUID | None:
    rows = _owner("SELECT project_id FROM memory_blobs WHERE id = :b", b=blob)
    assert len(rows) == 1
    value: uuid.UUID | None = rows[0][0]
    return value


async def _generic_tag(org: uuid.UUID, user: uuid.UUID) -> uuid.UUID:
    async with tenant_session(str(org), str(user)) as s:
        tag = await taxonomy.create_tag(
            s, org_id=org, actor_id=user, kind=TagKind.generic, name=_token()
        )
        return tag.id


# ------------------------------------------------------------ b. raw SQL rule


async def test_raw_insert_of_a_second_project_tag_is_refused(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(Exception):  # noqa: B017 - any refusal by the database
        await _raw(
            org,
            user,
            "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)",
            b=blob,
            o=org,
            t=q,
        )
    assert await _project_tags_of(org, user, blob) == {p}


async def test_raw_insert_of_a_tag_against_the_scalar_is_refused(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=p, tags=[])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(
            org,
            user,
            "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)",
            b=blob,
            o=org,
            t=q,
        )
    assert await _project_tags_of(org, user, blob) == set()


async def test_raw_update_of_the_scalar_against_a_tag_is_refused(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[q])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(org, user, "UPDATE memory_blobs SET project_id = :p WHERE id = :b", p=p, b=blob)
    assert await _scalar(blob) is None
    # and from one scalar to another, with the tag naming the first
    blob2 = await _write(org, user, _token(), project=q, tags=[q])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(org, user, "UPDATE memory_blobs SET project_id = :p WHERE id = :b", p=p, b=blob2)
    assert await _scalar(blob2) == q


async def _two_overlapping(
    org: uuid.UUID, user: uuid.UUID, first_sql: str, second_sql: str, params: dict[str, object]
) -> BaseException | None:
    """A runs ``first_sql`` and holds its transaction open; B runs
    ``second_sql`` in its own transaction, started as a task. A commits once
    B is finished or blocked by A. Returns what B raised."""
    async with tenant_session(str(org), str(user)) as a:
        await a.execute(text(first_sql), params)
        a_pid = (await a.execute(text("SELECT pg_backend_pid()"))).scalar_one()

        async def second() -> None:
            async with tenant_session(str(org), str(user)) as b:
                await b.execute(text(second_sql), params)

        task = asyncio.create_task(second())
        async with admin_session() as probe:
            for _ in range(200):
                if task.done():
                    break
                blocked = (
                    await probe.execute(
                        text(
                            "SELECT count(*) FROM pg_stat_activity "
                            "WHERE :pid = ANY(pg_blocking_pids(pid))"
                        ),
                        {"pid": a_pid},
                    )
                ).scalar_one()
                if blocked:
                    break
                await asyncio.sleep(0.05)
    try:
        await task
    except Exception as exc:
        return exc
    return None


async def test_two_overlapping_raw_transactions_tagging_two_projects(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[])
    ins = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :{})"
    second = await _two_overlapping(
        org, user, ins.format("p"), ins.format("q"), {"b": blob, "o": org, "p": p, "q": q}
    )
    assert second is not None, "the second overlapping transaction committed"
    assert await _project_tags_of(org, user, blob) == {p}


@pytest.mark.parametrize("tag_first", [True, False])
async def test_overlapping_raw_tag_and_scalar_update(_embedder: None, tag_first: bool) -> None:
    """A writes tag Q on a NULL-scalar blob, B sets the scalar to P (or the
    other order). Whatever commits, the blob must not end with scalar P and
    tag Q."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[])
    ins = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :q)"
    upd = "UPDATE memory_blobs SET project_id = :p WHERE id = :b"
    params: dict[str, object] = {"b": blob, "o": org, "p": p, "q": q}
    first, then = (ins, upd) if tag_first else (upd, ins)
    with contextlib.suppress(Exception):  # a refusal is what the claim needs
        await _two_overlapping(org, user, first, then, params)
    scalar = await _scalar(blob)
    tags = await _project_tags_of(org, user, blob)
    assert not (scalar == p and q in tags), f"scalar={scalar} tags={tags}"


# ------------------------------------------------------- b. denormalised kind


async def test_the_denormalised_kind_cannot_be_rewritten_by_the_app_role(
    _embedder: None,
) -> None:
    """The kind copy is set by a BEFORE trigger on INSERT and on UPDATE OF
    tag_id. An UPDATE that names only ``tag_kind`` does not fire it. If the
    app role can relabel a project tag row as generic, the partial unique
    index and the scalar-side trigger (both read ``tag_kind``) stop seeing
    it, and a second project tag goes in."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    blob = await _write(org, user, word, project=None, tags=[p])
    with contextlib.suppress(Exception):  # a refusal is what the claim needs
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET tag_kind = 'generic' WHERE blob_id = :b AND tag_id = :p",
            b=blob,
            p=p,
        )
    with contextlib.suppress(Exception):  # a refusal is what the claim needs
        await _raw(
            org,
            user,
            "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :q)",
            b=blob,
            o=org,
            q=q,
        )
    rows = await _tag_rows(blob)
    in_p, in_q = await _search(org, user, p, word), await _search(org, user, q, word)
    state = f"rows={rows} in_p={blob in in_p} in_q={blob in in_q}"
    assert len(await _project_tags_of(org, user, blob)) <= 1, state
    assert not (blob in in_p and blob in in_q), state
    assert all(stored == real for _t, stored, real in rows), state


async def test_a_generic_row_cannot_be_relabelled_project(_embedder: None) -> None:
    """The opposite drift: a generic tag row stamped 'project' takes the
    blob's one project slot, and the real project tag is then refused."""
    org, user = await _org()
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=None, tags=[g])
    with contextlib.suppress(Exception):  # a refusal is what the claim needs
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET tag_kind = 'project' WHERE blob_id = :b AND tag_id = :g",
            b=blob,
            g=g,
        )
    rows = await _tag_rows(blob)
    assert all(stored == real for _t, stored, real in rows), f"kind drifted: {rows}"


async def test_moving_a_tag_row_to_another_blob_is_checked(_embedder: None) -> None:
    """``UPDATE memory_blob_tags SET blob_id`` does not fire the triggers,
    which listen to INSERT and UPDATE OF tag_id only. A Q tag row moved onto
    a blob whose scalar is P leaves that blob contradicting itself."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    word = _token()
    src = await _write(org, user, _token(), project=None, tags=[q])
    dst = await _write(org, user, word, project=p, tags=[])
    with contextlib.suppress(Exception):  # a refusal is what the claim needs
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET blob_id = :d WHERE blob_id = :s AND tag_id = :q",
            d=dst,
            s=src,
            q=q,
        )
    scalar = await _scalar(dst)
    tags = await _project_tags_of(org, user, dst)
    in_p, in_q = await _search(org, user, p, word), await _search(org, user, q, word)
    state = f"scalar={scalar} tags={tags} in_p={dst in in_p} in_q={dst in in_q}"
    assert not (scalar == p and q in tags), state
    assert dst not in in_q, state


async def test_a_tag_keeps_its_kind_and_its_deletion_cascades(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(Exception):  # noqa: B017
        await _raw(org, user, "UPDATE tags SET kind = 'generic' WHERE id = :p", p=p)
    assert await _tag_rows(blob) == [(p, "project", "project")]
    _owner("DELETE FROM tags WHERE id = :p", p=p)
    assert await _tag_rows(blob) == []
