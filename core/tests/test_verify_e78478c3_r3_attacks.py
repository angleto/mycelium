"""Adversarial verification of task e78478c3, third round (527cf416).

Written by a verifier who did not author the change. The delivery splits
the router in two transactions: a lock-free scoring, then a short one that
locks the note, then the item (SKIP LOCKED), asks the gate again and
applies. These tests attack the window between the two and the lock order
of the second one, against the real engine, with the delivery's fixtures.
"""

from __future__ import annotations

import asyncio
import datetime
import random
import uuid
from collections.abc import Awaitable, Callable

import pytest
from sqlalchemy import select, text
from test_ingest_routing import (  # type: ignore[import-not-found]
    LEDGER,
    PHISHING,
    _connector,
    _deliver,
    _fake_embedder,
    _feedback,
    _get_note,
    _item,
    _move_as_person,
    _project_of,
    _route,
    _world,
)

from mycelium_core.db import tenant_session
from mycelium_core.models.ingest_connector import IngestConnector, IngestItem, RoutingState
from mycelium_core.models.note import Note
from mycelium_core.services import ingest_connectors as svc
from mycelium_core.services import ingest_routing as routing
from mycelium_core.services import kg as kg_svc
from mycelium_core.services import note_erasure
from mycelium_core.services import note_parts as note_parts_svc
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import trash as trash_svc

__all__ = ["_fake_embedder"]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


async def _route_with_window(
    monkeypatch: pytest.MonkeyPatch,
    w: object,
    item_id: uuid.UUID,
    meanwhile: Callable[[], Awaitable[None]],
) -> RoutingState | None:
    """Route the item; between the lock-free scoring and the locked apply,
    run ``meanwhile`` to completion (committed)."""
    original = routing.score_projects
    scored, release = asyncio.Event(), asyncio.Event()

    async def pausing(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        out = await original(session, org_id=org_id, note_id=note_id)
        scored.set()
        await release.wait()
        return out

    monkeypatch.setattr(routing, "score_projects", pausing)
    router = asyncio.create_task(_route(w, item_id))
    await asyncio.wait_for(scored.wait(), 20)
    await meanwhile()
    release.set()
    out = await asyncio.wait_for(router, 20)
    monkeypatch.setattr(routing, "score_projects", original)
    return out


async def _note_version(w: object, note_id: uuid.UUID) -> int:
    async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
        return int((await s.get(Note, note_id)).version)  # type: ignore[union-attr]


async def _note_row(w: object, note_id: uuid.UUID) -> Note | None:
    async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
        return (await s.execute(select(Note).where(Note.id == note_id))).scalar_one_or_none()


async def _connector_update(w: object, cid: uuid.UUID, **kw: object) -> None:
    async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
        c = await s.get(IngestConnector, cid)
        assert c is not None
        await svc.update(
            s,
            org_id=w.org,  # type: ignore[attr-defined]
            actor_id=w.user,  # type: ignore[attr-defined]
            connector_id=cid,
            expected_version=int(c.version),
            **kw,  # type: ignore[arg-type]
        )


# --- b. every change in the window ----------------------------------------------------


async def test_a_person_move_in_the_window_wins(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-move", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def move() -> None:
        await _move_as_person(w, note_id, w.projects["ledger"])

    await _route_with_window(monkeypatch, w, res.item_id, move)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("skipped", "placed_by_person")
    assert await _project_of(w, note_id) == w.projects["ledger"]


async def test_a_person_who_puts_the_note_back_in_the_fallback_in_the_window_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # ADR-0107 point 7: "A move committed while the router was scoring makes
    # the decision skipped/placed_by_person, and nothing is overwritten." The
    # person moves the note to ledger and then back into the fallback (inbox):
    # two moves, both committed, both recorded as feedback. The gate compares
    # only the note's current project with the fallback, sees "still in the
    # fallback" and the router moves the note out of where the person put it.
    # No serial order of the router (scoring at T1) and the person's two
    # moves ends with the note outside inbox.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-back", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def away_and_back() -> None:
        await _move_as_person(w, note_id, w.projects["ledger"])
        await _move_as_person(w, note_id, w.projects["inbox"])

    await _route_with_window(monkeypatch, w, res.item_id, away_and_back)
    fb = await _feedback(w, note_id)
    assert [f.override_value["project_tag_id"] for f in fb][:2] == [
        str(w.projects["ledger"]),
        str(w.projects["inbox"]),
    ]
    assert await _project_of(w, note_id) == w.projects["inbox"], (
        "the person's placement was overwritten"
    )
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("skipped", "placed_by_person")


async def test_a_note_erased_in_the_window_is_target_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-erase", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def erase() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await note_erasure.gdpr_erase_note(s, org_id=w.org, actor_id=w.user, note_id=note_id)

    await _route_with_window(monkeypatch, w, res.item_id, erase)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("skipped", "target_gone")
    assert item.note_id is None
    assert await _note_row(w, note_id) is None


async def test_a_note_trashed_in_the_window_is_not_moved(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-trash", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def trash() -> None:
        v = await _note_version(w, note_id)
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await notes_svc.soft_delete_note(
                s, org_id=w.org, actor_id=w.user, note_id=note_id, expected_version=v
            )

    await _route_with_window(monkeypatch, w, res.item_id, trash)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("skipped", "target_gone")
    assert await _project_of(w, note_id) == w.projects["inbox"]


@pytest.mark.parametrize("how", ["disabled", "revoked"])
async def test_routing_switched_off_in_the_window_moves_nothing(
    monkeypatch: pytest.MonkeyPatch, how: str
) -> None:
    w = await _world()
    cid, raw = await _connector(w)
    res = await _deliver(raw, f"r3-off-{how}", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def off() -> None:
        if how == "disabled":
            await _connector_update(w, cid, routing_enabled=False)
        else:
            async with tenant_session(str(w.org), str(w.user)) as s:
                await svc.revoke(s, org_id=w.org, actor_id=w.user, connector_id=cid)

    await _route_with_window(monkeypatch, w, res.item_id, off)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("kept", "disabled")
    assert await _project_of(w, note_id) == w.projects["inbox"]


async def test_a_project_archived_in_the_window_receives_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-archive", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def archive() -> None:
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(
                text("UPDATE tags SET status = 'archived' WHERE id = :t"),
                {"t": w.projects["phishing"]},
            )

    await _route_with_window(monkeypatch, w, res.item_id, archive)
    assert await _project_of(w, note_id) == w.projects["inbox"]
    item = await _item(w, res.item_id)
    assert item.routing_state == "kept"


async def test_a_project_removed_from_the_list_in_the_window_receives_nothing(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world()
    cid, raw = await _connector(w)
    res = await _deliver(raw, "r3-allow", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def shrink() -> None:
        await _connector_update(w, cid, route_project_ids=[w.projects["ledger"]])

    await _route_with_window(monkeypatch, w, res.item_id, shrink)
    assert await _project_of(w, note_id) == w.projects["inbox"]
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("kept", "not_allowed")


async def test_a_content_edit_in_the_window_is_a_serialisable_outcome(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Observation, not a claim of the delivery: the apply does not re-read
    # the vectors. The outcome equals "the router ran entirely before the
    # edit", a legal serial order, so this asserts that and nothing more.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-edit", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def edit() -> None:
        v = await _note_version(w, note_id)
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await notes_svc.update_note(
                s, org_id=w.org, actor_id=w.user, note_id=note_id, expected_version=v, text=LEDGER
            )

    await _route_with_window(monkeypatch, w, res.item_id, edit)
    item = await _item(w, res.item_id)
    assert item.routing_state == "routed"
    assert await _project_of(w, note_id) == w.projects["phishing"]


# --- SKIP LOCKED: a held item is looked at again, never dropped -----------------------


async def test_an_item_held_by_another_transaction_stays_due_and_is_decided_later(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-held", PHISHING)
    holding, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(
                select(IngestItem).where(IngestItem.id == res.item_id).with_for_update()
            )
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await holding.wait()
    assert await asyncio.wait_for(_route(w, res.item_id), 20) is None
    release.set()
    await holder
    item = await _item(w, res.item_id)
    assert item.routing_state == "pending"
    assert item.routing_attempts == 0
    assert item.routing_due_at is not None and item.routing_due_at <= _now()
    # Picked by the queue on the next pass, and decided.
    due = await routing.due(limit=10_000)
    assert res.item_id in {d.item_id for d in due}
    assert await _route(w, res.item_id) == RoutingState.routed


async def test_a_note_held_by_another_transaction_is_waited_for_not_dropped() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-note-held", PHISHING)
    holding, release = asyncio.Event(), asyncio.Event()

    async def hold() -> None:
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(select(Note).where(Note.id == res.target_id).with_for_update())
            holding.set()
            await release.wait()

    holder = asyncio.create_task(hold())
    await holding.wait()
    router = asyncio.create_task(_route(w, res.item_id))
    await asyncio.sleep(0.5)
    assert not router.done()
    release.set()
    await holder
    assert await asyncio.wait_for(router, 20) == RoutingState.routed


# --- concurrency: erasure, purge, merge against the router -----------------------------


async def _in_apply_or_waiting_on_a_lock(w: object, in_apply: asyncio.Event) -> None:
    """Return once ``in_apply`` is set or a backend of this database waits
    on a row lock (``pg_stat_activity.wait_event_type = 'Lock'``)."""
    while not in_apply.is_set():
        async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
            waiting = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE datname = current_database() AND wait_event_type = 'Lock'"
                    )
                )
            ).scalar_one()
        if waiting:
            return
        await asyncio.sleep(0.02)


async def test_an_erasure_that_dropped_the_blobs_does_not_deadlock_with_the_router(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The erasure deletes the note's memory_blobs first and the note row
    # last (note_erasure.gdpr_erase_note). The router, holding the note, moves it,
    # and a move re-scopes the note's blobs (tag_assignment.set_structural ->
    # note_search.rescope_note_blobs, an UPDATE on memory_blobs). Blobs then
    # note against note then blobs: the erasure, which waits first, is the
    # one Postgres cancels.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-blobs", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    blobs_gone, erase_go = asyncio.Event(), asyncio.Event()
    in_apply, apply_go = asyncio.Event(), asyncio.Event()
    original_kg = kg_svc.erase_by_source
    original_allowed = routing._allowed

    async def kg_pause(session, **kw):  # type: ignore[no-untyped-def]
        blobs_gone.set()
        await erase_go.wait()
        return await original_kg(session, **kw)

    async def allowed_pause(session, connector_id):  # type: ignore[no-untyped-def]
        in_apply.set()  # the note and the item are locked here
        await apply_go.wait()
        return await original_allowed(session, connector_id)

    monkeypatch.setattr(kg_svc, "erase_by_source", kg_pause)
    monkeypatch.setattr(routing, "_allowed", allowed_pause)

    async def erase() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await note_erasure.gdpr_erase_note(s, org_id=w.org, actor_id=w.user, note_id=note_id)

    eraser = asyncio.create_task(erase())
    await asyncio.wait_for(blobs_gone.wait(), 20)
    router = asyncio.create_task(_route(w, res.item_id))
    # Scaffolding, not assertion (fix round of e78478c3): the erasure now
    # locks the note before it drops the blobs, so the router cannot reach
    # its apply while the erasure is paused; it waits on the note's lock.
    # Waiting only for ``in_apply`` would block this coroutine on a
    # transaction it holds itself. Go on when the router is in its apply or
    # is waiting on a row lock, whichever comes first.
    await asyncio.wait_for(_in_apply_or_waiting_on_a_lock(w, in_apply), 20)
    erase_go.set()  # the erasure now asks for the note the router holds
    await asyncio.sleep(0.3)
    apply_go.set()  # the router now asks for the blobs the erasure holds
    outcome: list[object] = list(await asyncio.gather(router, eraser, return_exceptions=True))
    r_out, e_out = outcome
    assert not isinstance(e_out, BaseException), f"the erasure failed: {e_out!r}"
    assert not isinstance(r_out, BaseException), f"the router failed: {r_out!r}"


async def test_erasure_and_router_interleaved_twenty_times(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Random timing on both sides, each holding its transaction a random
    # time. Neither the erasure nor the router may fail; every item ends
    # decided or still pending-and-due, never lost.
    w = await _world()
    _, raw = await _connector(w)
    rnd = random.Random(20261208)  # noqa: S311
    original = routing.score_projects
    original_allowed = routing._allowed

    async def slow(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        await asyncio.sleep(rnd.uniform(0, 0.1))
        return await original(session, org_id=org_id, note_id=note_id)

    async def slow_allowed(session, connector_id):  # type: ignore[no-untyped-def]
        await asyncio.sleep(rnd.uniform(0, 0.1))
        return await original_allowed(session, connector_id)

    monkeypatch.setattr(routing, "score_projects", slow)
    monkeypatch.setattr(routing, "_allowed", slow_allowed)
    failures: list[str] = []
    for i in range(20):
        res = await _deliver(raw, f"r3-x20-{i}", PHISHING)
        note_id = res.target_id
        assert note_id is not None

        async def erase(nid: uuid.UUID = note_id) -> None:
            await asyncio.sleep(rnd.uniform(0, 0.15))
            async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
                await note_erasure.gdpr_erase_note(s, org_id=w.org, actor_id=w.user, note_id=nid)
                await asyncio.sleep(rnd.uniform(0, 0.1))

        outcome: list[object] = list(
            await asyncio.gather(_route(w, res.item_id), erase(), return_exceptions=True)
        )
        r_out, e_out = outcome
        if isinstance(e_out, BaseException):
            failures.append(f"{i} erasure: {type(e_out).__name__}: {str(e_out)[:120]}")
        if isinstance(r_out, BaseException):
            failures.append(f"{i} router: {type(r_out).__name__}: {str(r_out)[:120]}")
        if isinstance(e_out, BaseException):
            continue  # the note survived its erasure: counted above
        item = await _item(w, res.item_id)
        assert item.note_id is None
        if item.routing_state == "pending":
            assert await _route(w, res.item_id) == RoutingState.skipped
            item = await _item(w, res.item_id)
        assert item.routing_state in ("skipped", "routed"), item.routing_state
    assert failures == [], "\n".join(failures)


async def test_a_trash_purge_against_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-purge", PHISHING)
    note_id = res.target_id
    assert note_id is not None
    in_apply, apply_go = asyncio.Event(), asyncio.Event()
    original_allowed = routing._allowed

    async def allowed_pause(session, connector_id):  # type: ignore[no-untyped-def]
        in_apply.set()
        await apply_go.wait()
        return await original_allowed(session, connector_id)

    # The router decides on a note that is live; the person trashes it and
    # empties the bin while the router holds the note.
    monkeypatch.setattr(routing, "_allowed", allowed_pause)
    router = asyncio.create_task(_route(w, res.item_id))
    await asyncio.wait_for(in_apply.wait(), 20)

    async def trash_and_purge() -> None:
        v = await _note_version(w, note_id)
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await notes_svc.soft_delete_note(
                s, org_id=w.org, actor_id=w.user, note_id=note_id, expected_version=v
            )
            await trash_svc.empty_trash(s, org_id=w.org, actor_id=w.user)

    purger = asyncio.create_task(trash_and_purge())
    await asyncio.sleep(0.3)
    apply_go.set()
    outcome: list[object] = list(await asyncio.gather(router, purger, return_exceptions=True))
    r_out, p_out = outcome
    assert not isinstance(p_out, BaseException), f"the purge failed: {p_out!r}"
    assert not isinstance(r_out, BaseException), f"the router failed: {r_out!r}"
    assert await _note_row(w, note_id) is None
    item = await _item(w, res.item_id)
    assert item.note_id is None


async def test_a_purge_in_the_window_is_target_gone(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-purge-w", PHISHING)
    note_id = res.target_id
    assert note_id is not None

    async def trash_and_purge() -> None:
        v = await _note_version(w, note_id)
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await notes_svc.soft_delete_note(
                s, org_id=w.org, actor_id=w.user, note_id=note_id, expected_version=v
            )
            await trash_svc.empty_trash(s, org_id=w.org, actor_id=w.user)

    await _route_with_window(monkeypatch, w, res.item_id, trash_and_purge)
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_reason) == ("skipped", "target_gone")


async def test_a_merge_against_the_router(monkeypatch: pytest.MonkeyPatch) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-merge", PHISHING)
    other = await _deliver(raw, "r3-merge-target", LEDGER)
    note_id, target_id = res.target_id, other.target_id
    assert note_id is not None and target_id is not None
    in_apply, apply_go = asyncio.Event(), asyncio.Event()
    original_allowed = routing._allowed

    async def allowed_pause(session, connector_id):  # type: ignore[no-untyped-def]
        in_apply.set()
        await apply_go.wait()
        return await original_allowed(session, connector_id)

    monkeypatch.setattr(routing, "_allowed", allowed_pause)
    router = asyncio.create_task(_route(w, res.item_id))
    await asyncio.wait_for(in_apply.wait(), 20)

    async def merge() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await note_parts_svc.merge_notes(
                s,
                org_id=w.org,
                actor_id=w.user,
                source_note_id=note_id,
                target_note_id=target_id,
            )

    merger = asyncio.create_task(merge())
    await asyncio.sleep(0.3)
    apply_go.set()
    outcome: list[object] = list(await asyncio.gather(router, merger, return_exceptions=True))
    r_out, m_out = outcome
    assert not isinstance(m_out, BaseException), f"the merge failed: {m_out!r}"
    assert not isinstance(r_out, BaseException), f"the router failed: {r_out!r}"


async def test_a_merge_in_the_window_leaves_the_merged_note_alone(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-merge-w", PHISHING)
    other = await _deliver(raw, "r3-merge-w-target", LEDGER)
    note_id, target_id = res.target_id, other.target_id
    assert note_id is not None and target_id is not None

    async def merge() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await note_parts_svc.merge_notes(
                s,
                org_id=w.org,
                actor_id=w.user,
                source_note_id=note_id,
                target_note_id=target_id,
            )

    await _route_with_window(monkeypatch, w, res.item_id, merge)
    item = await _item(w, res.item_id)
    # The source is soft-deleted by the merge: nothing to route.
    assert (item.routing_state, item.routing_reason) == ("skipped", "target_gone")


# --- e. text columns end to end ---------------------------------------------------------


async def test_a_long_model_id_reads_back_whole_from_the_item_and_the_feedback(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    long_id = "org/" + "m" * 150  # memory_blobs.model_id is String(160)
    cal = routing.Calibration(long_id, min_score=routing.MIN_SCORE, min_margin=routing.MIN_MARGIN)
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "r3-long", PHISHING)
    note_id = res.target_id
    assert note_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text("UPDATE memory_blobs SET model_id = :m WHERE org_id = :o"),
            {"m": long_id, "o": w.org},
        )
    monkeypatch.setattr(routing, "CALIBRATIONS", {long_id: cal})
    assert await _route(w, res.item_id) == RoutingState.routed
    item = await _item(w, res.item_id)
    assert item.routing_model == cal.version and len(cal.version) > 64
    # The decision as REST and MCP serve it (NoteOut.ingest_routing).
    out = await _get_note(w, note_id)
    assert out.ingest_routing is not None and out.ingest_routing.model == cal.version
    await _move_as_person(w, note_id, w.projects["ledger"])
    fb = await _feedback(w, note_id)
    assert fb[-1].model_version == cal.version
