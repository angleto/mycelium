"""Adversarial verification of task bb7f1e6c: ``uq_memory_blob_tags_one_project``
is unique on ``(org_id, blob_id) WHERE tag_kind = 'project'``.

Two claims are attacked:

- the rule still holds: two overlapping project tags on one blob of one org
  serialise on the index, and the second is refused as
  ``memory.project_tag_mismatch`` by the ``db.py`` hook;
- no other oracle: a session of org A writing rows that name a blob id of
  org B gets the same refusal (class, SQLSTATE, constraint, message) whether
  B's blob carries a project tag, a project only on its scalar, a generic
  tag, nothing, or does not exist; through INSERT and UPDATE, with A's
  project tag, A's generic tag and A's generic tag stating ``project``; and
  an overlapping uncommitted write of B does not make A wait.

Run by the verifier on the test database as migrated and in the production
posture of docs/adr/0015 (tables, partitions and functions owned by a
NOSUPERUSER NOBYPASSRLS role, FORCE kept).
"""

from __future__ import annotations

import asyncio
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
)
from test_verify_ba568e20_r3_attacks import (  # type: ignore[import-not-found]
    _violations,
)
from test_verify_ba568e20_r5_attacks import (  # type: ignore[import-not-found]
    _refusal,
)

from mycelium_core.db import tenant_session
from mycelium_core.errors import UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.services import memory as memory_svc

__all__ = ["_embedder"]

_INSERT = "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id) VALUES (:b, :o, :t)"
_INSERT_KIND = (
    "INSERT INTO memory_blob_tags (blob_id, org_id, tag_id, tag_kind) "
    "VALUES (:b, :o, :t, CAST(:k AS tag_kind))"
)
_MOVE = "UPDATE memory_blob_tags SET blob_id = :b WHERE blob_id = :a AND tag_id = :t"
_MOVE_KIND = (
    "UPDATE memory_blob_tags SET blob_id = :b, tag_kind = CAST(:k AS tag_kind) "
    "WHERE blob_id = :a AND tag_id = :t"
)
# How long a write must stay blocked to count as waiting on a lock.
_WAIT_S = 1.5


async def _targets_of_b() -> tuple[uuid.UUID, uuid.UUID, dict[str, uuid.UUID]]:
    """Org B with one blob in every state org A might want to tell apart."""
    b_org, b_user = await _org()
    b_p = await _project(b_org, b_user, "BP")
    b_g = await _generic_tag(b_org, b_user)
    targets = {
        "B blob with a project tag": await _write(
            b_org, b_user, _token(), project=None, tags=[b_p]
        ),
        "B blob with a project tag and scalar": await _write(
            b_org, b_user, _token(), project=b_p, tags=[b_p]
        ),
        "B blob with a scalar project only": await _write(
            b_org, b_user, _token(), project=b_p, tags=[]
        ),
        "B blob with a generic tag": await _write(
            b_org, b_user, _token(), project=None, tags=[b_g]
        ),
        "B blob bare": await _write(b_org, b_user, _token(), project=None, tags=[]),
        "no blob": uuid.uuid4(),
    }
    return b_org, b_user, targets


# ------------------------------------------- c. no oracle, every tag, both doors


@pytest.mark.parametrize("tag", ["A project", "A generic", "A generic stated project"])
async def test_an_insert_naming_bs_blob_is_refused_alike_in_every_state(
    _embedder: None, tag: str
) -> None:
    a_org, a_user = await _org()
    t = await (_project(a_org, a_user, "AP") if tag == "A project" else _generic_tag(a_org, a_user))
    _b_org, _b_user, targets = await _targets_of_b()
    sql, extra = (
        (_INSERT_KIND, {"k": "project"}) if tag == "A generic stated project" else (_INSERT, {})
    )
    shapes = {
        name: await _refusal(a_org, a_user, sql, {"b": x, "o": a_org, "t": t, **extra})
        for name, x in targets.items()
    }
    assert len(set(shapes.values())) == 1, shapes
    for x in targets.values():
        assert (
            _owner(
                "SELECT 1 FROM memory_blob_tags WHERE blob_id = :b AND org_id = :o", b=x, o=a_org
            )
            == []
        )


@pytest.mark.parametrize("tag", ["A project", "A generic", "A generic stated project"])
async def test_an_update_moving_onto_bs_blob_is_refused_alike_in_every_state(
    _embedder: None, tag: str
) -> None:
    a_org, a_user = await _org()
    t = await (_project(a_org, a_user, "AP") if tag == "A project" else _generic_tag(a_org, a_user))
    a_blob = await _write(a_org, a_user, _token(), project=None, tags=[t])
    _b_org, _b_user, targets = await _targets_of_b()
    sql, extra = (
        (_MOVE_KIND, {"k": "project"}) if tag == "A generic stated project" else (_MOVE, {})
    )
    shapes = {
        name: await _refusal(a_org, a_user, sql, {"b": x, "a": a_blob, "t": t, **extra})
        for name, x in targets.items()
    }
    assert len(set(shapes.values())) == 1, shapes
    # Nothing moved: A's row is where it was.
    assert _owner(
        "SELECT 1 FROM memory_blob_tags WHERE blob_id = :a AND tag_id = :t", a=a_blob, t=t
    ) == [(1,)]


async def test_an_update_naming_bs_org_and_blob_is_refused_alike(_embedder: None) -> None:
    """The row moved to org B and B's blob at once: the WITH CHECK must
    refuse it before either index or key can tell the states apart."""
    a_org, a_user = await _org()
    a_p = await _project(a_org, a_user, "AP")
    a_blob = await _write(a_org, a_user, _token(), project=None, tags=[a_p])
    b_org, _b_user, targets = await _targets_of_b()
    sql = "UPDATE memory_blob_tags SET blob_id = :b, org_id = :o WHERE blob_id = :a AND tag_id = :t"
    shapes = {
        name: await _refusal(a_org, a_user, sql, {"b": x, "o": b_org, "a": a_blob, "t": a_p})
        for name, x in targets.items()
    }
    assert len(set(shapes.values())) == 1, shapes


async def test_a_scalar_update_of_bs_blob_reaches_nothing(_embedder: None) -> None:
    """``memory_blobs.project_id`` from org A on B's blob ids: the policy
    hides B's rows, so every state answers the same: zero rows, no error."""
    a_org, a_user = await _org()
    a_p = await _project(a_org, a_user, "AP")
    _b_org, _b_user, targets = await _targets_of_b()
    counts = {}
    for name, x in targets.items():
        async with tenant_session(str(a_org), str(a_user)) as s:
            res = await s.execute(
                text("UPDATE memory_blobs SET project_id = :p WHERE id = :b"), {"p": a_p, "b": x}
            )
            counts[name] = res.rowcount  # type: ignore[attr-defined]
    assert set(counts.values()) == {0}, counts


# -------------------------------- c. no timing oracle: B's open write, A's probe


@pytest.mark.parametrize("door", ["insert", "insert stated project"])
async def test_bs_uncommitted_project_tag_does_not_make_a_wait(_embedder: None, door: str) -> None:
    """Org B holds open a transaction that adds a project tag to its blob X.
    Org A writes a row naming X meanwhile. With a key of blob_id alone A
    would wait on B's uncommitted index entry, and the wait itself would be
    the oracle. A must be refused at once, as for a blob with nothing."""
    a_org, a_user = await _org()
    a_t = await (_project(a_org, a_user, "AP") if door == "insert" else _generic_tag(a_org, a_user))
    b_org, b_user = await _org()
    b_p = await _project(b_org, b_user, "BP")
    x = await _write(b_org, b_user, _token(), project=None, tags=[])
    sql, extra = (_INSERT, {}) if door == "insert" else (_INSERT_KIND, {"k": "project"})
    held = asyncio.Event()
    release = asyncio.Event()

    async def b_holds() -> None:
        async with tenant_session(str(b_org), str(b_user)) as s:
            await s.execute(text(_INSERT), {"b": x, "o": b_org, "t": b_p})
            held.set()
            await release.wait()

    holder = asyncio.create_task(b_holds())
    try:
        await asyncio.wait_for(held.wait(), 10)
        probe = asyncio.create_task(
            _refusal(a_org, a_user, sql, {"b": x, "o": a_org, "t": a_t, **extra})
        )
        done, _ = await asyncio.wait({probe}, timeout=_WAIT_S)
        assert probe in done, "org A waited on org B's uncommitted project tag"
        shape_open = probe.result()
    finally:
        release.set()
        await holder
    shape_bare = await _refusal(
        a_org, a_user, sql, {"b": uuid.uuid4(), "o": a_org, "t": a_t, **extra}
    )
    assert shape_open == shape_bare


# -------------------------------------------- b. + d. the rule under overlap


@pytest.mark.parametrize("second_door", ["service", "raw insert", "raw update of a generic row"])
async def test_two_overlapping_project_tags_on_one_blob_serialise_and_the_second_fails(
    _embedder: None, second_door: str
) -> None:
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    g = await _generic_tag(org, user)
    blob = await _write(org, user, _token(), project=None, tags=[g])

    s1_cm = tenant_session(str(org), str(user))
    s1 = await s1_cm.__aenter__()

    async def first_write() -> None:
        await s1.execute(text(_INSERT), {"b": blob, "o": org, "t": p})

    async def second() -> None:
        async with tenant_session(str(org), str(user)) as s:
            if second_door == "service":
                await memory_svc.attach_blob_tag(
                    s, org_id=org, actor_id=user, blob_id=blob, tag_id=q
                )
            elif second_door == "raw insert":
                await s.execute(text(_INSERT), {"b": blob, "o": org, "t": q})
            else:
                await s.execute(
                    text(
                        "UPDATE memory_blob_tags SET tag_id = :q, tag_kind = 'project' "
                        "WHERE blob_id = :b AND tag_id = :g"
                    ),
                    {"q": q, "b": blob, "g": g},
                )

    held = asyncio.Event()
    release = asyncio.Event()

    async def holder() -> None:
        try:
            await first_write()
            held.set()
            await release.wait()
        finally:
            await s1_cm.__aexit__(None, None, None)

    task1 = asyncio.create_task(holder())
    await asyncio.wait_for(held.wait(), 10)
    task2 = asyncio.create_task(second())
    done, _ = await asyncio.wait({task2}, timeout=_WAIT_S)
    assert task2 not in done, "the second project tag did not wait on the first"
    release.set()
    await task1
    with pytest.raises(UnprocessableError) as caught:
        await asyncio.wait_for(task2, 10)
    assert caught.value.code == MessageCode.MEMORY_PROJECT_TAG_MISMATCH
    rows = _owner(
        "SELECT tag_id FROM memory_blob_tags WHERE blob_id = :b AND tag_kind = 'project'", b=blob
    )
    assert [r[0] for r in rows] == [p]
    assert await _violations(org, user, blob) is None


async def test_the_second_project_tag_commits_when_the_first_rolls_back(_embedder: None) -> None:
    """The control: the wait is on the first's index entry, not a refusal
    decided in advance."""
    org, user = await _org()
    p = await _project(org, user, "P")
    q = await _project(org, user, "Q")
    blob = await _write(org, user, _token(), project=None, tags=[])
    s1_cm = tenant_session(str(org), str(user))
    s1 = await s1_cm.__aenter__()
    held = asyncio.Event()
    release = asyncio.Event()

    class _Rollback(Exception):
        pass

    async def holder() -> None:
        try:
            await s1.execute(text(_INSERT), {"b": blob, "o": org, "t": p})
            held.set()
            await release.wait()
            raise _Rollback
        except _Rollback as exc:
            await s1_cm.__aexit__(type(exc), exc, exc.__traceback__)

    async def second() -> None:
        async with tenant_session(str(org), str(user)) as s:
            await s.execute(text(_INSERT), {"b": blob, "o": org, "t": q})

    task1 = asyncio.create_task(holder())
    await asyncio.wait_for(held.wait(), 10)
    task2 = asyncio.create_task(second())
    done, _ = await asyncio.wait({task2}, timeout=_WAIT_S)
    assert task2 not in done
    release.set()
    await task1
    await asyncio.wait_for(task2, 10)
    rows = _owner(
        "SELECT tag_id FROM memory_blob_tags WHERE blob_id = :b AND tag_kind = 'project'", b=blob
    )
    assert [r[0] for r in rows] == [q]


# ---------------------------------------------------- e. index as migrated


def test_the_index_is_keyed_on_org_then_blob_where_project() -> None:
    rows = _owner(
        "SELECT indexdef FROM pg_indexes WHERE indexname = 'uq_memory_blob_tags_one_project'"
    )
    assert rows == [
        (
            "CREATE UNIQUE INDEX uq_memory_blob_tags_one_project ON public.memory_blob_tags "
            "USING btree (org_id, blob_id) WHERE (tag_kind = 'project'::tag_kind)",
        )
    ]


# ------------------------- the premise: does a blob id name one org only?


async def test_a_blob_id_of_another_org_can_be_reused_and_each_blob_keeps_its_own_project(
    _embedder: None,
) -> None:
    """ADR-0114 decision 3, the migration and the commit justify the new key
    with "a blob's id belongs to one workspace". The schema does not say so:
    ``pk_memory_blobs`` is ``(id, org_id)`` and the table is partitioned by
    org, so the app role of org A can insert a blob with the id of a blob of
    org B. Measured here. What must hold is the rule per blob, a blob being
    ``(id, org_id)``: A's blob takes a project tag whether B's has one or
    not, and B can still tag its own after A did (a key of blob_id alone
    refused one of the two, an oracle and an interference across orgs)."""
    a_org, a_user = await _org()
    b_org, b_user = await _org()
    a_p = await _project(a_org, a_user, "AP")
    b_p = await _project(b_org, b_user, "BP")
    b_q = await _project(b_org, b_user, "BQ")
    b_scoped = await _write(b_org, b_user, _token(), project=None, tags=[b_p])
    b_bare = await _write(b_org, b_user, _token(), project=None, tags=[])
    for x in (b_scoped, b_bare):
        async with tenant_session(str(a_org), str(a_user)) as s:
            await s.execute(
                text(
                    "INSERT INTO memory_blobs (id, org_id, text, namespace) "
                    "VALUES (:x, :o, 'same id', 'agent')"
                ),
                {"x": x, "o": a_org},
            )
            await s.execute(text(_INSERT), {"b": x, "o": a_org, "t": a_p})
    async with tenant_session(str(b_org), str(b_user)) as s:
        await s.execute(text(_INSERT), {"b": b_bare, "o": b_org, "t": b_q})
    rows = _owner(
        "SELECT org_id, blob_id, tag_id FROM memory_blob_tags "
        "WHERE blob_id IN (:s, :b) AND tag_kind = 'project'",
        s=b_scoped,
        b=b_bare,
    )
    assert sorted(rows) == sorted(
        [(a_org, b_scoped, a_p), (a_org, b_bare, a_p), (b_org, b_scoped, b_p), (b_org, b_bare, b_q)]
    )
