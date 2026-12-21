"""Adversarial verification, round 5, of task ba568e20: the BEFORE trigger
``memory_blob_tags_set_kind`` no longer pins ``app.current_org`` and reads
under the statement's org; the two deferred checks keep the pin.

The rule claimed by round 5: a caller of org A learns nothing about org B
from how a write on ``memory_blob_tags`` is refused. Every refusal below is
compared across three cases that must look the same to org A: a row naming
something of org B, a row naming something that does not exist, and (where
it applies) a row naming something of org B in a different state.

Run by the verifier both on the test database as migrated (owner superuser)
and in the production posture of docs/adr/0015 (tables, partitions and
trigger functions owned by a NOSUPERUSER NOBYPASSRLS role, FORCE kept).
"""

from __future__ import annotations

import uuid

import pytest
from sqlalchemy import text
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
    _tag_rows,
)
from test_verify_ba568e20_r3_attacks import (  # type: ignore[import-not-found]
    _violations,
)

from mycelium_core.db import tenant_session

__all__ = ["_embedder"]

_INSERT_TAG = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)"
_INSERT_TAG_KIND = (
    "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind) "
    "VALUES (:b, :o, :t, CAST(:k AS tag_kind))"
)
_SET_ORG = "SELECT set_config('app.current_org', :o, true)"


def _shape(exc: BaseException, *ids: object) -> tuple[str, str | None, str | None, str]:
    """What the caller can tell about a refusal: the exception class, the
    SQLSTATE and constraint found along its chain, and the message with the
    ids the caller itself supplied blanked out."""
    sqlstate: str | None = None
    constraint: str | None = None
    seen: BaseException | None = exc
    while seen is not None:
        sqlstate = sqlstate or getattr(seen, "sqlstate", None)
        diag = getattr(seen, "diag", None)
        constraint = constraint or getattr(seen, "constraint_name", None)
        if diag is not None:
            constraint = constraint or getattr(diag, "constraint_name", None)
        seen = getattr(seen, "orig", None) or seen.__cause__
    message = str(exc).split("[SQL:")[0]
    for i in ids:
        message = message.replace(str(i), "<id>")
    return type(exc).__name__, sqlstate, constraint, message


async def _refusal(
    org: uuid.UUID, user: uuid.UUID, sql: str, params: dict[str, object]
) -> tuple[str, str | None, str | None, str]:
    with pytest.raises(Exception) as caught:  # any refusal, compared below
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text(sql), params)
    return _shape(caught.value, *params.values())


# ------------------------------- c. existence across orgs, through every door


async def test_a_blob_of_another_org_looks_the_same_whether_it_has_a_project_or_not(
    _embedder: None,
) -> None:
    """Org A writes a row under its own org naming a blob id of org B and a
    project tag of its own. Every such row is refused (the composite FK
    binds a blob's tags to its org). The refusal must not depend on what
    org B's blob holds: with a project tag, without, or no blob at all."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    a_p = await _project(a_org, a_user, "AP")
    b_p = await _project(b_org, b_user, "BP")
    b_scoped = await _write(b_org, b_user, _token(), project=None, tags=[b_p])
    b_unscoped = await _write(b_org, b_user, _token(), project=None, tags=[])
    shapes = {
        "B blob with a project tag": await _refusal(
            a_org, a_user, _INSERT_TAG, {"b": b_scoped, "o": a_org, "t": a_p}
        ),
        "B blob without one": await _refusal(
            a_org, a_user, _INSERT_TAG, {"b": b_unscoped, "o": a_org, "t": a_p}
        ),
        "no blob": await _refusal(
            a_org, a_user, _INSERT_TAG, {"b": uuid.uuid4(), "o": a_org, "t": a_p}
        ),
    }
    assert len(set(shapes.values())) == 1, shapes


async def test_a_stated_project_kind_does_not_probe_another_orgs_blob(
    _embedder: None,
) -> None:
    """The same probe with no project tag at all: a generic tag of org A,
    the row stating ``tag_kind = 'project'``. The trigger keeps a stated
    kind (the FK on (tag_id, tag_kind) refuses it later), so the partial
    unique index sees a project row before any FK has run."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    a_g = await _generic_tag(a_org, a_user)
    b_p = await _project(b_org, b_user, "BP")
    b_scoped = await _write(b_org, b_user, _token(), project=None, tags=[b_p])
    b_unscoped = await _write(b_org, b_user, _token(), project=None, tags=[])
    params = {"o": a_org, "t": a_g, "k": "project"}
    shapes = {
        "B blob with a project tag": await _refusal(
            a_org, a_user, _INSERT_TAG_KIND, {"b": b_scoped, **params}
        ),
        "B blob without one": await _refusal(
            a_org, a_user, _INSERT_TAG_KIND, {"b": b_unscoped, **params}
        ),
        "no blob": await _refusal(a_org, a_user, _INSERT_TAG_KIND, {"b": uuid.uuid4(), **params}),
    }
    assert len(set(shapes.values())) == 1, shapes


async def test_an_update_moving_a_row_onto_another_orgs_blob_looks_the_same(
    _embedder: None,
) -> None:
    """The UPDATE door of the same probe: org A moves its own project row
    onto a blob id of org B."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    a_p = await _project(a_org, a_user, "AP")
    a_blob = await _write(a_org, a_user, _token(), project=None, tags=[a_p])
    b_p = await _project(b_org, b_user, "BP")
    b_scoped = await _write(b_org, b_user, _token(), project=None, tags=[b_p])
    b_unscoped = await _write(b_org, b_user, _token(), project=None, tags=[])
    move = "UPDATE memory_blob_tags SET blob_id = :b WHERE blob_id = :a AND tag_id = :t"
    shapes = {
        name: await _refusal(a_org, a_user, move, {"b": target, "a": a_blob, "t": a_p})
        for name, target in (
            ("B blob with a project tag", b_scoped),
            ("B blob without one", b_unscoped),
            ("no blob", uuid.uuid4()),
        )
    }
    assert len(set(shapes.values())) == 1, shapes


async def test_a_tag_of_another_org_looks_the_same_as_no_tag(_embedder: None) -> None:
    """Org A tags its own blob with a tag id of org B, then with one that
    does not exist; and names org B on the row, with B's tag, then with a
    missing one. Round 5's BEFORE trigger reads under the statement's org."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    a_blob = await _write(a_org, a_user, _token(), project=None, tags=[])
    b_p = await _project(b_org, b_user, "BP")
    b_blob = await _write(b_org, b_user, _token(), project=None, tags=[])
    own_org = {
        name: await _refusal(a_org, a_user, _INSERT_TAG, {"b": a_blob, "o": a_org, "t": t})
        for name, t in (("B's tag", b_p), ("no tag", uuid.uuid4()))
    }
    assert len(set(own_org.values())) == 1, own_org
    b_named = {
        name: await _refusal(a_org, a_user, _INSERT_TAG, {"b": b_blob, "o": b_org, "t": t})
        for name, t in (("B's tag", b_p), ("no tag", uuid.uuid4()))
    }
    assert len(set(b_named.values())) == 1, b_named


# ------------------------------------- c. set_kind under the statement's org


async def test_the_before_trigger_still_fills_the_kind_of_a_plain_insert(
    _embedder: None,
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=None, tags=[])
    async with tenant_session(str(org), str(user)) as s:
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": p})
        await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": g})
    kinds = {t: (stored, real) for t, stored, real in await _tag_rows(blob)}
    assert kinds == {p: ("project", "project"), g: ("generic", "generic")}
    assert await _violations(org, user, blob) is None


@pytest.mark.parametrize("setting", ["", "other"])
async def test_an_insert_under_a_cleared_or_foreign_setting_fails_closed(
    _embedder: None, setting: str
) -> None:
    """The org setting cleared, or pointed at another org, when a correct row
    of org A is inserted: the trigger cannot see A's tag. It must refuse, and
    nothing of the row may be committed."""
    org, user = await _org()
    other, _ = await _org()
    p = await _project(org, user, "P")
    blob = await _write(org, user, _token(), project=None, tags=[])
    value = "" if setting == "" else str(other)
    with pytest.raises(Exception) as caught:  # which refusal is recorded
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text(_SET_ORG), {"o": value})
            await s.execute(text(_INSERT_TAG), {"b": blob, "o": org, "t": p})
    _cls, sqlstate, _c, _m = _shape(caught.value)
    assert sqlstate in {"23503", "42501"}, _shape(caught.value)
    assert _owner("SELECT 1 FROM memory_blob_tags WHERE blob_id = :b", b=blob) == []


async def test_an_update_to_a_second_project_is_refused_by_the_before_trigger(
    _embedder: None,
) -> None:
    """The UPDATE path of set_kind: a generic row relabelled as a second
    project tag, kind stated, on a blob that has one."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=None, tags=[p, g])
    with pytest.raises(Exception, match="at most one project"):
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(
                text(
                    "UPDATE memory_blob_tags SET tag_id = :q, tag_kind = 'project' "
                    "WHERE blob_id = :b AND tag_id = :g"
                ),
                {"q": q, "b": blob, "g": g},
            )
    assert await _violations(org, user, blob) is None


# ------------------------------------------- d. deferred checks keep the pin


async def test_a_deferred_refusal_names_only_the_writing_orgs_data(_embedder: None) -> None:
    """Rows written under org A, the setting moved to org B before COMMIT,
    where B holds a blob in a project. The deferred check reads under A and
    its message names A's scalar and tag, nothing of B."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    p = await _project(a_org, a_user, "P")
    q = await _project(a_org, a_user, "Q")
    b_p = await _project(b_org, b_user, "BP")
    b_blob = await _write(b_org, b_user, _token(), project=b_p, tags=[])
    a_blob = await _write(a_org, a_user, _token(), project=p, tags=[])
    with pytest.raises(Exception, match="at most one project") as caught:
        async with tenant_session(str(a_org), str(a_user)) as s:
            await s.execute(text(_INSERT_TAG), {"b": a_blob, "o": a_org, "t": q})
            await s.execute(text(_SET_ORG), {"o": str(b_org)})
    message = str(caught.value)
    assert str(b_p) not in message and str(b_blob) not in message, message
    assert await _violations(a_org, a_user, a_blob) is None
