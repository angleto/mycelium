"""Adversarial verification of task e78478c3, second round (beb3a0ae).

Written by a verifier who did not author the change, against the real engine,
reusing the delivery's own fixtures (test_ingest_routing) so a failure is
about the router, not about a different world. Each test names the claim of
the delivery it attacks.
"""

from __future__ import annotations

import asyncio
import datetime
import os
import random
import uuid

import pytest
import sqlalchemy.exc
from sqlalchemy import create_engine, select, text, update
from test_ingest_routing import (  # type: ignore[import-not-found]
    PHISHING,
    _connector,
    _deliver,
    _fake_embedder,
    _feedback,
    _item,
    _move_as_person,
    _project_of,
    _route,
    _world,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.ingest_connector import IngestItem, RoutingState
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.services import ingest_routing as routing
from mycelium_core.services import notes as notes_svc
from mycelium_worker import ingest_routing as worker_routing

# The delivery's autouse fixture: the deterministic bag-of-words embedder.
__all__ = ["_fake_embedder"]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


def _owner_engine():  # type: ignore[no-untyped-def]
    # The owner role: no row-level security in the way, only the constraints.
    return create_engine(os.environ["MYCELIUM_DATABASE_URL_SYNC"])


async def _make_due(w: object, item_id: uuid.UUID) -> None:
    async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
        await s.execute(
            update(IngestItem)
            .where(IngestItem.id == item_id, IngestItem.routing_state == "pending")
            .values(routing_due_at=_now() - datetime.timedelta(hours=1))
        )


# --- b. the composite keys (claim 1, defect 8) ----------------------------------------


async def test_the_owner_role_cannot_insert_a_route_into_another_workspace() -> None:
    w1, w2 = await _world(), await _world()
    cid, _ = await _connector(w1)
    eng = _owner_engine()
    try:
        with pytest.raises(sqlalchemy.exc.IntegrityError), eng.begin() as c:
            c.execute(
                text(
                    "INSERT INTO ingest_connector_route_projects (org_id, connector_id, "
                    "project_tag_id) VALUES (:o, :c, :t)"
                ),
                {"o": w1.org, "c": cid, "t": w2.projects["phishing"]},
            )
        # The other way round: the row claims the project's workspace, the
        # connector is of another one.
        with pytest.raises(sqlalchemy.exc.IntegrityError), eng.begin() as c:
            c.execute(
                text(
                    "INSERT INTO ingest_connector_route_projects (org_id, connector_id, "
                    "project_tag_id) VALUES (:o, :c, :t)"
                ),
                {"o": w2.org, "c": cid, "t": w2.projects["phishing"]},
            )
    finally:
        eng.dispose()


async def test_no_side_of_a_route_can_change_workspace() -> None:
    w1, w2 = await _world(), await _world()
    cid, _ = await _connector(w1)  # allows phishing and ledger of w1
    eng = _owner_engine()
    try:
        for stmt, params in (
            (
                "UPDATE ingest_connector_route_projects SET org_id = :o2 WHERE connector_id = :c",
                {"o2": w2.org, "c": cid},
            ),
            (
                "UPDATE tags SET org_id = :o2 WHERE id = :t",
                {"o2": w2.org, "t": w1.projects["phishing"]},
            ),
            ("UPDATE ingest_connectors SET org_id = :o2 WHERE id = :c", {"o2": w2.org, "c": cid}),
        ):
            with pytest.raises(sqlalchemy.exc.IntegrityError), eng.begin() as c:
                c.execute(text(stmt), params)
    finally:
        eng.dispose()


async def test_a_decision_cannot_name_a_project_of_another_workspace() -> None:
    # The same migration adds routing_suggested_project_id and
    # routing_fallback_project_id on ingest_items, keyed on tags(id) alone.
    # The rule defect 8 fixed for the allowed list ("the table itself refuses
    # a project of another workspace, whoever writes the row") applies to the
    # decision recorded on the item as much.
    w1, w2 = await _world(), await _world()
    _, raw = await _connector(w1)
    res = await _deliver(raw, "rec-xws", PHISHING)
    for col in ("routing_suggested_project_id", "routing_fallback_project_id"):
        with pytest.raises(sqlalchemy.exc.IntegrityError):
            async with tenant_session(str(w1.org), str(w1.user)) as s:
                await s.execute(
                    text(f"UPDATE ingest_items SET {col} = :t WHERE id = :i"),  # noqa: S608
                    {"t": w2.projects["phishing"], "i": res.item_id},
                )


# --- c. the fallback race (claim 2, defect 1) ------------------------------------------


async def test_eight_routers_and_eight_people_at_once(monkeypatch: pytest.MonkeyPatch) -> None:
    # Eight notes, each routed by its own worker while a person moves it to
    # "ledger" at a random moment. Whatever the order, the note ends where
    # the person put it, and the item and the feedback tell the same story.
    w = await _world()
    _, raw = await _connector(w)
    delivered = [await _deliver(raw, f"rec-race8-{i}", PHISHING) for i in range(8)]
    original = routing.score_projects
    rnd = random.Random(1234)  # noqa: S311 (timing jitter, not a secret)

    async def slow(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        await asyncio.sleep(rnd.uniform(0, 0.15))
        return await original(session, org_id=org_id, note_id=note_id)

    monkeypatch.setattr(routing, "score_projects", slow)

    async def person(note_id: uuid.UUID) -> None:
        await asyncio.sleep(rnd.uniform(0, 0.25))
        await _move_as_person(w, note_id, w.projects["ledger"])

    jobs = []
    for d in delivered:
        assert d.target_id is not None
        jobs.append(_route(w, d.item_id))
        jobs.append(person(d.target_id))
    out = await asyncio.gather(*jobs, return_exceptions=True)
    errors = [o for o in out if isinstance(o, BaseException)]
    assert errors == []
    for d in delivered:
        assert d.target_id is not None
        assert await _project_of(w, d.target_id) == w.projects["ledger"]
        item = await _item(w, d.item_id)
        fb = await _feedback(w, d.target_id)
        assert len(fb) == 1, [(f.action, f.suggestion_value) for f in fb]
        if item.routing_state == RoutingState.skipped.value:
            assert item.routing_reason == "placed_by_person"
            assert fb[0].suggestion_value["decision"] == "pending"
        else:
            assert item.routing_state == RoutingState.routed.value
            assert fb[0].suggestion_value["decision"] == "routed"
            assert fb[0].action == "override"


async def test_an_erasure_while_the_router_scores_does_not_deadlock(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The delivery fixes one lock order: the router holds the item, then
    # takes the note (routing_feedback docstring: "a mover that holds the
    # note's lock must not wait on the item's"). Erasing a note deletes its
    # row (lock on the note) and the foreign key SET NULL then writes the
    # item (waits on the item): the opposite order. The person's erasure
    # must not be the one that fails.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-erase-race", PHISHING)
    assert res.target_id is not None
    note_id = res.target_id
    scored, release = asyncio.Event(), asyncio.Event()
    original = routing.score_projects

    async def pausing(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        out = await original(session, org_id=org_id, note_id=note_id)
        scored.set()
        await release.wait()
        return out

    monkeypatch.setattr(routing, "score_projects", pausing)

    async def erase() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await notes_svc.gdpr_erase_note(s, org_id=w.org, actor_id=w.user, note_id=note_id)

    router = asyncio.create_task(_route(w, res.item_id))
    await scored.wait()
    eraser = asyncio.create_task(erase())
    await asyncio.sleep(0.3)  # the erasure is now waiting on the item
    release.set()
    outcome: list[object] = list(await asyncio.gather(router, eraser, return_exceptions=True))
    r_out, e_out = outcome
    assert not isinstance(e_out, BaseException), f"the erasure failed: {e_out!r}"
    assert not isinstance(r_out, BaseException), f"the router failed: {r_out!r}"


# --- d. queue isolation (claim 3, defect 2) --------------------------------------------


@pytest.mark.parametrize(
    "error",
    [
        sqlalchemy.exc.InterfaceError("SELECT", {}, Exception("connection is closed")),
        TimeoutError("statement took too long"),
        RuntimeError("anything"),
    ],
    ids=["connection", "timeout", "runtime"],
)
async def test_any_error_of_one_item_leaves_the_others_decided(
    monkeypatch: pytest.MonkeyPatch, error: Exception
) -> None:
    w = await _world()
    _, raw = await _connector(w)
    bad = await _deliver(raw, "rec-bad", PHISHING)
    good = await _deliver(raw, "rec-good", PHISHING)
    await _make_due(w, bad.item_id)  # first in the queue
    original = routing.score_projects

    async def failing(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        if note_id == bad.target_id:
            raise error
        return await original(session, org_id=org_id, note_id=note_id)

    monkeypatch.setattr(routing, "score_projects", failing)
    await worker_routing.run_once()
    assert (await _item(w, good.item_id)).routing_state == RoutingState.routed.value
    b = await _item(w, bad.item_id)
    assert (b.routing_state, b.routing_attempts) == (RoutingState.pending.value, 1)
    assert b.routing_due_at is not None and b.routing_due_at > _now()


async def test_a_cancellation_is_not_swallowed_and_the_item_stays_due(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # CancelledError is a BaseException: a worker being shut down must stop,
    # and the item it was deciding must roll back to pending, still due.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-cancel", PHISHING)
    await _make_due(w, res.item_id)

    async def cancelled(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        raise asyncio.CancelledError

    monkeypatch.setattr(routing, "score_projects", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await routing.run_due(limit=10_000)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_attempts) == (RoutingState.pending.value, 0)
    assert item.routing_due_at is not None and item.routing_due_at <= _now()
    assert await _project_of(w, res.target_id) == w.projects["inbox"]  # type: ignore[arg-type]


async def test_a_poison_item_ends_kept_after_its_attempts(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-poison-forever", PHISHING)

    async def always(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        raise sqlalchemy.exc.OperationalError("SELECT", {}, Exception("deadlock detected"))

    monkeypatch.setattr(routing, "score_projects", always)
    for _ in range(routing.MAX_ATTEMPTS + 2):
        await _make_due(w, res.item_id)
        await worker_routing.run_once()
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("kept", "failed")
    assert item.routing_attempts == routing.MAX_ATTEMPTS
    assert item.routing_due_at is None


# --- e. thresholds per model (claim 5, defect 4) --------------------------------------


async def test_a_calibrated_model_with_a_long_id_records_its_decision(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # memory_blobs.model_id is String(160); Calibration.version is
    # "centroid-head1-v2:" + model_id, written to ingest_items.routing_model
    # and classification_feedback.model_version, both String(64). A model id
    # longer than 46 characters cannot record a single decision.
    long_id = "sentence-transformers/paraphrase-multilingual-mpnet-base-v2"
    assert len(long_id) <= 160
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-long-model", PHISHING)
    async with tenant_session(str(w.org), str(w.user)) as s:
        blob_ids = select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.org_id == w.org)
        await s.execute(
            update(MemoryBlob).where(MemoryBlob.id.in_(blob_ids)).values(model_id=long_id)
        )
    cal = routing.Calibration(long_id, min_score=routing.MIN_SCORE, min_margin=routing.MIN_MARGIN)
    monkeypatch.setattr(routing, "CALIBRATIONS", {long_id: cal})
    assert await _route(w, res.item_id) is RoutingState.routed
    assert (await _item(w, res.item_id)).routing_model == cal.version


async def test_an_old_model_centroid_is_never_compared_with_a_new_model_vector() -> None:
    # The embedding model changes: the notes of "phishing" still carry the
    # old model's vectors. The new note must not be scored against them.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-model-change", PHISHING)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text(
                "UPDATE memory_blobs SET model_id = 'old-model' WHERE id IN ("
                " SELECT p.blob_id FROM note_part_index_pointer p"
                " JOIN note_tags nt ON nt.note_id = p.note_id"
                " WHERE p.org_id = :o AND nt.tag_id = :p)"
            ),
            {"o": w.org, "p": w.projects["phishing"]},
        )
        scored = await routing.score_projects(s, org_id=w.org, note_id=res.target_id)  # type: ignore[arg-type]
    assert scored is not None
    assert w.projects["phishing"] not in {c.project_id for c in scored}
    assert await _route(w, res.item_id) is RoutingState.kept
