"""The one-project rule of migration 0081 holds for an UPDATE of any column
of ``memory_blob_tags``, not only of ``tag_id`` (task ba568e20, round 2).

The round-2 verification (``test_verify_ba568e20_r2_attacks``) asserts the
end state of three bypasses. These tests pin what each branch added by the
correction refuses, and how: the BEFORE trigger now fires on any UPDATE and
excludes the updated row by its whole old key, and ``tag_kind`` is filled
when absent and otherwise judged by ``fk_memory_blob_tags_tag_kind``.

Observed failing before the correction (2026-12-11, test database at 0083
with the first version of 0081): every test below except
``test_the_tags_own_kind_decides_the_one_project_check``, which the first
version passed by overwriting the stated kind. Each of them is also the
test that kills one mutant of the correction; the commit that introduced
this file lists which.
"""

from __future__ import annotations

import uuid
from collections.abc import Iterator

import pytest
import sqlalchemy as sa
from _fake_embedder import FakeEmbedder
from sqlalchemy import text
from test_verify_ba568e20_attacks import (  # type: ignore[import-not-found]
    _org,
    _project,
    _token,
    _write,
)

from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode

_KIND_FK = "fk_memory_blob_tags_tag_kind"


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


def _owner(sql: str, **params: object) -> list[sa.Row[tuple[object, ...]]]:
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.begin() as conn:
            res = conn.execute(sa.text(sql), params)
            return list(res) if res.returns_rows else []
    finally:
        engine.dispose()


def _rows(blob: uuid.UUID) -> list[tuple[uuid.UUID, str]]:
    rows = _owner(
        "SELECT tag_id, tag_kind::text FROM memory_blob_tags WHERE blob_id = :b ORDER BY 1",
        b=blob,
    )
    return [(r[0], r[1]) for r in rows]  # type: ignore[misc]


def _names_both(err: UnprocessableError, a: uuid.UUID, b: uuid.UUID) -> None:
    """The trigger's refusal (MW006) names the two project tags; the unique
    index's, which a missed check falls through to, names neither."""
    assert err.code is MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    assert err.params["project_id"] == "none", err.params
    tags = str(err.params["project_tags"])
    assert str(a) in tags and str(b) in tags, err.params


async def test_moving_a_project_tag_onto_a_blob_with_another_names_both(
    _embedder: None,
) -> None:
    """``SET blob_id`` alone fires the BEFORE trigger."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    src = await _write(org, user, _token(), project=None, tags=[q])
    dst = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(UnprocessableError) as caught:
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET blob_id = :d WHERE blob_id = :s AND tag_id = :q",
            d=dst,
            s=src,
            q=q,
        )
    _names_both(caught.value, p, q)
    assert _rows(dst) == [(p, "project")]
    assert _rows(src) == [(q, "project")]


async def test_moving_and_retagging_at_once_is_checked_against_the_old_key(
    _embedder: None,
) -> None:
    """The updated row is excluded by blob and tag together: excluding it by
    its old tag alone skips the destination's tag of the same id."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    src = await _write(org, user, _token(), project=None, tags=[p])
    dst = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(UnprocessableError) as caught:
        await _raw(
            org,
            user,
            "UPDATE memory_blob_tags SET blob_id = :d, tag_id = :q "
            "WHERE blob_id = :s AND tag_id = :p",
            d=dst,
            s=src,
            p=p,
            q=q,
        )
    _names_both(caught.value, p, q)
    assert _rows(dst) == [(p, "project")]


async def test_an_update_stating_another_kind_is_refused_not_corrected(
    _embedder: None,
) -> None:
    """Refused for the app role and for the owner alike: the key binds every
    role, which a revocation of UPDATE would not."""
    org, user = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    relabel = "UPDATE memory_blob_tags SET tag_kind = 'generic' WHERE blob_id = :b AND tag_id = :p"
    with pytest.raises(sa.exc.IntegrityError, match=_KIND_FK):
        await _raw(org, user, relabel, b=blob, p=p)
    with pytest.raises(sa.exc.IntegrityError, match=_KIND_FK):
        _owner(relabel, b=blob, p=p)
    assert _rows(blob) == [(p, "project")]


async def test_an_insert_stating_another_kind_is_refused(_embedder: None) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=None, tags=[])
    with pytest.raises(sa.exc.IntegrityError, match=_KIND_FK):
        await _raw(
            org,
            user,
            "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind) "
            "VALUES (:b, :o, :p, 'generic')",
            b=blob,
            o=org,
            p=p,
        )
    assert _rows(blob) == []


async def test_the_tags_own_kind_decides_the_one_project_check(_embedder: None) -> None:
    """A second project tag stating itself generic is refused as a second
    project tag, before the key sees the false kind."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[p])
    with pytest.raises(UnprocessableError) as caught:
        await _raw(
            org,
            user,
            "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind) "
            "VALUES (:b, :o, :q, 'generic')",
            b=blob,
            o=org,
            q=q,
        )
    _names_both(caught.value, p, q)
    assert _rows(blob) == [(p, "project")]
