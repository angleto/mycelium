"""Routing by content of what an inbound connector delivers (docs/adr/0107).

Against the real engine: the classifier is a pgvector query over the vectors
the search index stores, the queue is claimed with ``FOR UPDATE SKIP LOCKED``,
and the guard on the allowed projects is a table with cascading keys. None of
the three exists in a double. The embedder is the deterministic bag of words
(``_fake_embedder``), so a note shares its vector with the notes that share
its words: the projects below have vocabularies that do not overlap.
"""

from __future__ import annotations

import asyncio
import datetime
import importlib.util
import sys
import uuid
from collections.abc import AsyncIterator, Iterator
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType

import numpy as np
import pytest
from _fake_embedder import FakeEmbedder
from sqlalchemy import select, text, update
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.embedder import set_embedder_override
from mycelium_core.errors import UnprocessableError
from mycelium_core.models.activity_log import ActivityLog
from mycelium_core.models.classification_feedback import (
    PROJECT_ROUTING,
    STORED_SUGGESTION_TYPES,
    ClassificationFeedback,
)
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestItem,
    IngestKind,
    RoutingReason,
    RoutingState,
)
from mycelium_core.models.memory_blob import MemoryBlob
from mycelium_core.models.note import Note, NoteKind
from mycelium_core.models.note_part_index_pointer import NotePartIndexPointer
from mycelium_core.models.note_tag import NoteTag
from mycelium_core.models.tag import Tag, TagKind
from mycelium_core.operations import OpCtx
from mycelium_core.operations import notes as notes_ops
from mycelium_core.operations.notes_views import NoteGetIn, NoteOut
from mycelium_core.services import ingest_connectors as svc
from mycelium_core.services import ingest_routing as routing
from mycelium_core.services import note_erasure, taxonomy
from mycelium_core.services import notes as notes_svc
from mycelium_core.services import trash as trash_svc
from mycelium_core.services.auth import signup

# Vocabularies with no word in common, so the bag-of-words vectors of two
# projects are orthogonal and a note written in one is unambiguous.
PHISHING = "phishing campaign template awareness simulation lure landing click"
LEDGER = "invoice ledger accounting fiscal receipt payable vat reconciliation"
GROCERY = "grocery milk eggs bread butter cheese apples bananas"
UNRELATED = "violin sonata orchestra cello rehearsal conductor tempo concerto"


#: The deterministic embedder's calibration. The router reads only vectors
#: of a calibrated model; the fake one gets the production model's
#: thresholds, which the vocabularies above clear or miss by construction.
FAKE = routing.Calibration(
    FakeEmbedder.model_id, min_score=routing.MIN_SCORE, min_margin=routing.MIN_MARGIN
)


@pytest.fixture(autouse=True)
def _fake_embedder(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    set_embedder_override(FakeEmbedder)
    monkeypatch.setitem(routing.CALIBRATIONS, FAKE.model_id, FAKE)
    try:
        yield
    finally:
        set_embedder_override(None)


class World:
    """A workspace with three projects of three notes each: ``phishing`` and
    ``ledger``, and ``inbox``, the connector's fallback."""

    def __init__(self, org: uuid.UUID, user: uuid.UUID) -> None:
        self.org = org
        self.user = user
        self.projects: dict[str, uuid.UUID] = {}
        self.inbox_tag: uuid.UUID | None = None


async def _world() -> World:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="Routing",
        )
    w = World(r.org_id, r.user_id)
    async with tenant_session(str(w.org), str(w.user)) as s:
        for name, words in (("phishing", PHISHING), ("ledger", LEDGER), ("inbox", GROCERY)):
            p = await taxonomy.create_project(s, org_id=w.org, actor_id=w.user, name=name)
            w.projects[name] = p.id
            for i in range(3):
                await notes_svc.create_note(
                    s,
                    org_id=w.org,
                    actor_id=w.user,
                    kind=NoteKind.text,
                    title=f"{name} {i}",
                    text=f"{words} {name}{i}",
                    project_id=p.id,
                )
        tag = await taxonomy.create_tag(
            s, org_id=w.org, actor_id=w.user, kind=TagKind.generic, name="inbox"
        )
        w.inbox_tag = tag.id
    return w


async def _connector(
    w: World,
    *,
    routing_on: bool = True,
    allowed: tuple[str, ...] = ("phishing", "ledger"),
) -> tuple[uuid.UUID, str]:
    async with tenant_session(str(w.org), str(w.user)) as s:
        made = await svc.create(
            s,
            org_id=w.org,
            actor_id=w.user,
            name="Plaud",
            source="zapier",
            default_project_tag_id=w.projects["inbox"],
            unplaced_tag_ids=[w.inbox_tag] if w.inbox_tag else [],
        )
        cid, raw = made.connector.id, made.raw
        if routing_on or allowed:
            await svc.update(
                s,
                org_id=w.org,
                actor_id=w.user,
                connector_id=cid,
                expected_version=int(made.connector.version),
                routing_enabled=routing_on,
                route_project_ids=[w.projects[a] for a in allowed],
            )
    return cid, raw


@asynccontextmanager
async def _as_connector(raw: str) -> AsyncIterator[tuple[AsyncSession, IngestConnector]]:
    princ = await svc.authenticate(raw)
    assert princ is not None
    async with tenant_session(
        str(princ.org_id),
        str(princ.acting_user_id),
        actor_kind="ingest_connector",
        actor_subject_id=str(princ.connector_id),
    ) as s:
        yield s, await svc.load_connector(s, principal=princ)


async def _deliver(
    raw: str, ref: str, body: str, *, project: uuid.UUID | None = None
) -> svc.DeliveryResult:
    async with _as_connector(raw) as (s, connector):
        return await svc.deliver(
            s,
            connector=connector,
            delivery=svc.Delivery(
                kind=IngestKind.note,
                external_ref=ref,
                title="Recording",
                text=body,
                project_tag_id=project,
            ),
        )


async def _item(w: World, item_id: uuid.UUID) -> IngestItem:
    async with tenant_session(str(w.org), str(w.user)) as s:
        return (await s.execute(select(IngestItem).where(IngestItem.id == item_id))).scalar_one()


async def _route(w: World, item_id: uuid.UUID) -> RoutingState | None:
    item = await _item(w, item_id)
    return await routing.route_one(
        routing.Due(
            item_id=item.id, org_id=w.org, connector_id=item.connector_id, acting_user_id=w.user
        )
    )


async def _project_of(w: World, note_id: uuid.UUID) -> uuid.UUID | None:
    async with tenant_session(str(w.org), str(w.user)) as s:
        return await notes_svc.project_tag_for_note(s, note_id=note_id)


async def _tag_names(w: World, note_id: uuid.UUID) -> set[str]:
    async with tenant_session(str(w.org), str(w.user)) as s:
        tags = (await notes_svc.tags_by_note(s, note_ids=[note_id])).get(note_id, [])
    return {t.name for t in tags if t.kind is TagKind.generic}


async def _move_as_person(w: World, note_id: uuid.UUID, project: uuid.UUID) -> None:
    # ``human_api`` with no subject is a person's own session (services.caller).
    async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
        await notes_svc.attach_tag(
            s, org_id=w.org, actor_id=w.user, note_id=note_id, tag_id=project
        )


async def _feedback(w: World, note_id: uuid.UUID) -> list[ClassificationFeedback]:
    async with tenant_session(str(w.org), str(w.user)) as s:
        return list(
            (
                await s.execute(
                    select(ClassificationFeedback)
                    .where(ClassificationFeedback.node_id == note_id)
                    .order_by(ClassificationFeedback.ts)
                )
            )
            .scalars()
            .all()
        )


# --- 1. on or off, per connector -------------------------------------------------


async def test_routing_is_off_by_default_and_nothing_is_queued() -> None:
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        made = await svc.create(
            s,
            org_id=w.org,
            actor_id=w.user,
            name="Plaud",
            source="zapier",
            default_project_tag_id=w.projects["inbox"],
        )
        assert made.connector.routing_enabled is False
        raw = made.raw
    res = await _deliver(raw, "rec-off", PHISHING)
    assert res.routing_state is None
    item = await _item(w, res.item_id)
    assert item.routing_state is None
    assert res.target_id is not None
    assert await _project_of(w, res.target_id) == w.projects["inbox"]


async def test_a_clear_match_into_an_allowed_project_is_routed_and_recorded() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-1", f"{PHISHING} weekly")
    assert res.routing_state is RoutingState.pending
    assert res.target_id is not None
    # The delivery answered before any routing: the note is in the fallback.
    assert await _project_of(w, res.target_id) == w.projects["inbox"]
    assert await _tag_names(w, res.target_id) == {"inbox"}

    assert await _route(w, res.item_id) is RoutingState.routed

    assert await _project_of(w, res.target_id) == w.projects["phishing"]
    # "inbox" was there because the note fell into the fallback; it did not.
    assert await _tag_names(w, res.target_id) == set()
    item = await _item(w, res.item_id)
    assert item.routing_state == RoutingState.routed.value
    assert item.routing_reason == RoutingReason.confident.value
    assert item.routing_model == FAKE.version
    assert item.routing_suggested_project_id == w.projects["phishing"]
    assert item.routing_fallback_project_id == w.projects["inbox"]
    assert item.routing_score is not None and item.routing_score >= routing.MIN_SCORE
    assert item.routing_margin is not None and item.routing_margin >= routing.MIN_MARGIN
    assert item.routing_decided_at is not None and item.routing_due_at is None
    # The router's own move is not feedback.
    assert await _feedback(w, res.target_id) == []
    async with tenant_session(str(w.org), str(w.user)) as s:
        audit_rows = (
            (
                await s.execute(
                    select(ActivityLog).where(
                        ActivityLog.entity == "ingest_item", ActivityLog.entity_id == item.id
                    )
                )
            )
            .scalars()
            .all()
        )
    assert [a.action for a in audit_rows] == ["route"]
    assert audit_rows[0].actor_kind == "ingest_connector"


async def test_a_note_close_to_no_project_stays_in_the_fallback_with_its_suggestion() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-vague", UNRELATED)
    assert res.target_id is not None
    assert await _route(w, res.item_id) is RoutingState.kept
    item = await _item(w, res.item_id)
    assert item.routing_reason == RoutingReason.below_threshold.value
    assert item.routing_suggested_project_id is not None
    assert await _project_of(w, res.target_id) == w.projects["inbox"]
    assert await _tag_names(w, res.target_id) == {"inbox"}


async def test_a_note_whose_best_project_is_the_fallback_stays_there() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-groceries", GROCERY)
    assert await _route(w, res.item_id) is RoutingState.kept
    item = await _item(w, res.item_id)
    assert item.routing_reason == RoutingReason.fallback_best.value
    assert item.routing_suggested_project_id == w.projects["inbox"]


async def test_a_project_named_by_the_sender_is_not_routed() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-placed", PHISHING, project=w.projects["ledger"])
    assert res.routing_state is None
    assert (await _item(w, res.item_id)).routing_state is None


async def test_switching_routing_off_while_a_note_waits_keeps_it() -> None:
    w = await _world()
    cid, raw = await _connector(w)
    res = await _deliver(raw, "rec-wait", PHISHING)
    async with tenant_session(str(w.org), str(w.user)) as s:
        row = await s.get(IngestConnector, cid)
        assert row is not None
        await svc.update(
            s,
            org_id=w.org,
            actor_id=w.user,
            connector_id=cid,
            expected_version=int(row.version),
            routing_enabled=False,
        )
    assert await _route(w, res.item_id) is RoutingState.kept
    assert (await _item(w, res.item_id)).routing_reason == RoutingReason.disabled.value
    assert res.target_id is not None
    assert await _project_of(w, res.target_id) == w.projects["inbox"]


# --- 2. only into the projects the connector allows -------------------------------


async def test_a_confident_match_into_a_project_not_allowed_stays_with_the_suggestion() -> None:
    w = await _world()
    _, raw = await _connector(w, allowed=("ledger",))
    res = await _deliver(raw, "rec-guarded", PHISHING)
    assert await _route(w, res.item_id) is RoutingState.kept
    item = await _item(w, res.item_id)
    assert item.routing_reason == RoutingReason.not_allowed.value
    assert item.routing_suggested_project_id == w.projects["phishing"]
    assert item.routing_score is not None and item.routing_score >= routing.MIN_SCORE
    assert res.target_id is not None
    assert await _project_of(w, res.target_id) == w.projects["inbox"]


async def test_routing_on_with_no_allowed_project_moves_nothing() -> None:
    w = await _world()
    _, raw = await _connector(w, allowed=())
    res = await _deliver(raw, "rec-none-allowed", LEDGER)
    assert await _route(w, res.item_id) is RoutingState.kept
    assert (await _item(w, res.item_id)).routing_reason == RoutingReason.not_allowed.value


async def test_the_allowed_list_takes_projects_only_and_forgets_a_deleted_one() -> None:
    w = await _world()
    cid, _ = await _connector(w)
    async with tenant_session(str(w.org), str(w.user)) as s:
        spare = await taxonomy.create_project(s, org_id=w.org, actor_id=w.user, name="spare")
        spare_id = spare.id
        row = await s.get(IngestConnector, cid)
        assert row is not None
        version = int(row.version)
        with pytest.raises(UnprocessableError):
            await svc.update(
                s,
                org_id=w.org,
                actor_id=w.user,
                connector_id=cid,
                expected_version=version,
                route_project_ids=[w.inbox_tag] if w.inbox_tag else [],
            )
    async with tenant_session(str(w.org), str(w.user)) as s:
        await svc.update(
            s,
            org_id=w.org,
            actor_id=w.user,
            connector_id=cid,
            expected_version=version,
            route_project_ids=[spare_id, w.projects["ledger"], spare_id],
        )
    async with tenant_session(str(w.org), str(w.user)) as s:
        # Deduplicated, ordered by name.
        assert (await svc.route_projects_of(s, [cid]))[cid] == [w.projects["ledger"], spare_id]
        await s.execute(text("DELETE FROM tags WHERE id = :t"), {"t": spare_id})
    async with tenant_session(str(w.org), str(w.user)) as s:
        assert (await svc.route_projects_of(s, [cid]))[cid] == [w.projects["ledger"]]


# --- 3. the decision is recorded, visible, reversible, and a move is a signal -----


async def _get_note(w: World, note_id: uuid.UUID) -> NoteOut:
    async with tenant_session(str(w.org), str(w.user)) as s:
        ctx = OpCtx(session=s, org_id=w.org, actor_id=w.user)
        return await notes_ops.get(ctx, NoteGetIn(note_id=note_id))


async def test_the_decision_is_visible_on_the_note() -> None:
    w = await _world()
    cid, raw = await _connector(w)
    res = await _deliver(raw, "rec-visible", PHISHING)
    assert res.target_id is not None
    pending = await _get_note(w, res.target_id)
    assert pending.ingest_routing is not None
    assert pending.ingest_routing.state is RoutingState.pending
    await _route(w, res.item_id)
    out = (await _get_note(w, res.target_id)).ingest_routing
    assert out is not None
    assert (out.connector_id, out.connector_name, out.state) == (cid, "Plaud", RoutingState.routed)
    assert out.reason is RoutingReason.confident
    assert out.model == FAKE.version
    assert out.suggested_project_id == w.projects["phishing"]
    assert out.fallback_project_id == w.projects["inbox"]
    assert out.score is not None and out.margin is not None and out.decided_at is not None


async def test_moving_a_routed_note_back_is_recorded_as_a_rejection() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-undo", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    await _move_as_person(w, res.target_id, w.projects["inbox"])
    assert await _project_of(w, res.target_id) == w.projects["inbox"]
    [fb] = await _feedback(w, res.target_id)
    assert (fb.suggestion_type, fb.action) == (PROJECT_ROUTING, "reject")
    assert fb.suggestion_value["project_tag_id"] == str(w.projects["phishing"])
    assert fb.override_value == {"project_tag_id": str(w.projects["inbox"])}
    assert fb.model_version == FAKE.version
    assert fb.user_id == w.user
    assert fb.signals_snapshot["item_id"] == str(res.item_id)
    assert fb.signals_snapshot["caller"] == "person"


async def test_moving_a_routed_note_elsewhere_is_an_override() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-elsewhere", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    await _move_as_person(w, res.target_id, w.projects["ledger"])
    [fb] = await _feedback(w, res.target_id)
    assert fb.action == "override"
    assert fb.override_value == {"project_tag_id": str(w.projects["ledger"])}


async def test_following_the_suggestion_of_a_kept_note_is_an_acceptance() -> None:
    w = await _world()
    _, raw = await _connector(w, allowed=("ledger",))
    res = await _deliver(raw, "rec-accept", PHISHING)
    assert res.target_id is not None
    assert await _route(w, res.item_id) is RoutingState.kept
    await _move_as_person(w, res.target_id, w.projects["phishing"])
    [fb] = await _feedback(w, res.target_id)
    assert fb.action == "accept"
    assert fb.suggestion_value["decision"] == RoutingState.kept.value


async def test_a_move_by_the_system_is_not_feedback() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-system", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    async with tenant_session(str(w.org), str(w.user), actor_kind="system") as s:
        await notes_svc.attach_tag(
            s, org_id=w.org, actor_id=w.user, note_id=res.target_id, tag_id=w.projects["inbox"]
        )
    assert await _feedback(w, res.target_id) == []


async def test_a_person_who_moved_the_note_first_decides() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-first", PHISHING)
    assert res.target_id is not None
    await _move_as_person(w, res.target_id, w.projects["ledger"])
    # Not a decision yet, but a label: recorded against the pending item.
    [fb] = await _feedback(w, res.target_id)
    assert (fb.action, fb.suggestion_value["decision"]) == ("override", "pending")
    assert fb.override_value == {"project_tag_id": str(w.projects["ledger"])}
    assert await _route(w, res.item_id) is RoutingState.skipped
    assert (await _item(w, res.item_id)).routing_reason == RoutingReason.placed_by_person.value
    assert await _project_of(w, res.target_id) == w.projects["ledger"]


async def test_the_router_does_not_learn_from_its_own_decisions() -> None:
    # Three phishing notes the router itself routed would, if they counted,
    # be a centroid for "phishing" made of the router's own guesses. A
    # workspace whose only phishing notes are routed ones has no phishing
    # centroid at all.
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(Note)
            .where(Note.title.like("phishing %"))
            .values(deleted_at=datetime.datetime.now(datetime.UTC))
        )
    _, raw = await _connector(w)
    routed: list[uuid.UUID] = []
    for i in range(3):
        res = await _deliver(raw, f"seed-{i}", f"{PHISHING} {LEDGER}")
        assert res.target_id is not None
        async with tenant_session(str(w.org), str(w.user)) as s:
            # Recorded as routed into phishing without a person: the shape the
            # router leaves.
            await notes_svc.attach_tag(
                s,
                org_id=w.org,
                actor_id=w.user,
                note_id=res.target_id,
                tag_id=w.projects["phishing"],
            )
            await s.execute(
                update(IngestItem)
                .where(IngestItem.id == res.item_id)
                .values(
                    routing_state=RoutingState.routed.value,
                    routing_reason=RoutingReason.confident.value,
                    routing_suggested_project_id=w.projects["phishing"],
                    routing_decided_at=datetime.datetime.now(datetime.UTC),
                    routing_due_at=None,
                )
            )
        routed.append(res.target_id)
    res = await _deliver(raw, "probe", PHISHING)
    assert res.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        scored = await routing.score_projects(s, org_id=w.org, note_id=res.target_id)
    assert scored is not None
    assert w.projects["phishing"] not in {c.project_id for c in scored}


# --- the queue: idempotent, re-delivery, tombstones ---------------------------------


async def test_an_item_is_decided_once_even_by_two_workers_at_once() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-race", PHISHING)
    item = await _item(w, res.item_id)
    job = routing.Due(item.id, w.org, item.connector_id, w.user)
    first, second = await asyncio.gather(routing.route_one(job), routing.route_one(job))
    assert sorted([first, second], key=str) == sorted([RoutingState.routed, None], key=str)
    # And a later pass finds nothing to do.
    assert await routing.route_one(job) is None
    async with tenant_session(str(w.org), str(w.user)) as s:
        n = (
            await s.execute(
                select(ActivityLog).where(
                    ActivityLog.entity == "ingest_item",
                    ActivityLog.entity_id == item.id,
                    ActivityLog.action == "route",
                )
            )
        ).all()
    assert len(n) == 1


async def test_the_worker_pass_finds_a_due_item_and_not_a_future_one() -> None:
    w = await _world()
    _, raw = await _connector(w)
    now_res = await _deliver(raw, "rec-due", PHISHING)
    later_res = await _deliver(raw, "rec-later", LEDGER)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(IngestItem)
            .where(IngestItem.id == later_res.item_id)
            .values(
                routing_due_at=datetime.datetime.now(datetime.UTC) + datetime.timedelta(hours=1)
            )
        )
    ids = {d.item_id for d in await routing.due(limit=10_000)}
    assert now_res.item_id in ids
    assert later_res.item_id not in ids
    await routing.run_due(limit=10_000)
    assert (await _item(w, now_res.item_id)).routing_state == RoutingState.routed.value
    assert (await _item(w, later_res.item_id)).routing_state == RoutingState.pending.value


async def test_a_redelivery_neither_requeues_nor_moves_a_routed_note_back() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-again", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    decided = await _item(w, res.item_id)

    same = await _deliver(raw, "rec-again", PHISHING)
    assert same.routing_state is RoutingState.routed  # read from the item, not the snapshot
    changed = await _deliver(raw, "rec-again", f"{PHISHING} resummarised")
    assert changed.routing_state is RoutingState.routed

    after = await _item(w, res.item_id)
    assert after.routing_state == RoutingState.routed.value
    assert after.routing_decided_at == decided.routing_decided_at
    assert await _project_of(w, res.target_id) == w.projects["phishing"]


async def test_a_deleted_note_is_a_tombstone_and_is_not_routed() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-binned", PHISHING)
    assert res.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        note = await s.get(Note, res.target_id)
        assert note is not None
        await notes_svc.soft_delete_note(
            s,
            org_id=w.org,
            actor_id=w.user,
            note_id=res.target_id,
            expected_version=int(note.version),
        )
    assert await _route(w, res.item_id) is RoutingState.skipped
    assert (await _item(w, res.item_id)).routing_reason == RoutingReason.target_gone.value


async def test_an_erased_note_leaves_a_tombstone_that_is_not_routed() -> None:
    # The erasure deletes the note row; the item's key goes NULL (SET NULL),
    # which is the tombstone that keeps a re-delivery from bringing it back.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-erased", PHISHING)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(update(IngestItem).where(IngestItem.id == res.item_id).values(note_id=None))
    assert await _route(w, res.item_id) is RoutingState.skipped
    item = await _item(w, res.item_id)
    assert (item.routing_reason, item.routing_suggested_project_id) == (
        RoutingReason.target_gone.value,
        None,
    )


async def _blocked_by(pid: int) -> None:
    """Return once some backend waits on a lock held by backend ``pid``."""
    while True:
        async with admin_session() as s:
            blocked = (
                await s.execute(
                    text(
                        "SELECT count(*) FROM pg_stat_activity"
                        " WHERE CAST(:pid AS int) = ANY(pg_blocking_pids(pid))"
                    ),
                    {"pid": pid},
                )
            ).scalar_one()
        if blocked:
            return
        await asyncio.sleep(0.02)


@pytest.mark.parametrize("deleter", ["erasure", "purge"])
async def test_a_deletion_locks_the_note_before_it_touches_the_notes_blobs(deleter: str) -> None:
    # One lock order for every path that writes a note's rows: the note
    # first. A move (and the router's move) holds the note and then
    # re-scopes the note's blobs; a deletion that took the blobs first and
    # the note last deadlocked with it, and Postgres cancelled the erasure.
    # Here a transaction holds the note; the deletion must wait on the note
    # without having locked a single blob of it yet.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, f"rec-order-{deleter}", PHISHING)
    note_id = res.target_id
    assert note_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        blob_ids = [
            str(b)
            for b in (
                await s.execute(
                    select(NotePartIndexPointer.blob_id).where(
                        NotePartIndexPointer.note_id == note_id
                    )
                )
            )
            .scalars()
            .all()
        ]
    assert blob_ids, "the delivered note has no search blob to fight over"

    async def delete_it() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            if deleter == "erasure":
                await note_erasure.gdpr_erase_note(
                    s, org_id=w.org, actor_id=w.user, note_id=note_id
                )
            else:
                await trash_svc.purge_rows(s, task_ids=[], note_ids=[note_id])

    async with tenant_session(str(w.org), str(w.user)) as holder:
        await holder.execute(select(Note.id).where(Note.id == note_id).with_for_update())
        holder_pid = (await holder.execute(text("SELECT pg_backend_pid()"))).scalar_one()
        deletion = asyncio.create_task(delete_it())
        await asyncio.wait_for(_blocked_by(holder_pid), 20)
        async with tenant_session(str(w.org), str(w.user)) as probe:
            free = (
                await probe.execute(
                    text(
                        "SELECT count(*) FROM (SELECT id FROM memory_blobs"
                        " WHERE id = ANY(CAST(:ids AS uuid[])) FOR UPDATE NOWAIT) b"
                    ),
                    {"ids": blob_ids},
                )
            ).scalar_one()
        assert free == len(blob_ids)
    await asyncio.wait_for(deletion, 20)
    async with tenant_session(str(w.org), str(w.user)) as s:
        assert await s.get(Note, note_id) is None


async def test_a_note_without_a_vector_is_retried_then_kept() -> None:
    w = await _world()
    _, raw = await _connector(w)
    set_embedder_override(None)
    res = await _deliver(raw, "rec-novector", PHISHING)
    set_embedder_override(FakeEmbedder)
    async with tenant_session(str(w.org), str(w.user)) as s:
        # What an embedder that timed out leaves: blobs with no vector.
        await s.execute(
            text(
                "UPDATE memory_blobs SET embedding = NULL WHERE id IN ("
                "SELECT blob_id FROM note_part_index_pointer WHERE note_id = :n)"
            ),
            {"n": res.target_id},
        )
    for attempt in range(1, routing.MAX_ATTEMPTS):
        assert await _route(w, res.item_id) is None
        item = await _item(w, res.item_id)
        assert (item.routing_state, item.routing_attempts) == ("pending", attempt)
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(
                update(IngestItem)
                .where(IngestItem.id == res.item_id)
                .values(routing_due_at=datetime.datetime.now(datetime.UTC))
            )
    assert await _route(w, res.item_id) is RoutingState.kept
    assert (await _item(w, res.item_id)).routing_reason == RoutingReason.no_embedding.value


async def test_a_pulled_recording_waits_for_its_summary() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-pulled", PHISHING)
    until = datetime.datetime.now(datetime.UTC) + datetime.timedelta(days=1)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(IngestItem)
            .where(IngestItem.id == res.item_id)
            .values(pull_state={"missing": ["summary"]}, recheck_until=until)
        )
    assert await _route(w, res.item_id) is None
    item = await _item(w, res.item_id)
    assert item.routing_state == "pending"
    assert item.routing_due_at is not None and item.routing_due_at > datetime.datetime.now(
        datetime.UTC
    )
    assert item.routing_attempts == 0


# --- what the database admits ------------------------------------------------------


async def test_the_feedback_types_the_code_writes_are_the_ones_the_database_admits() -> None:
    async with admin_session() as s:
        clause = (
            await s.execute(
                text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint "
                    "WHERE conname = 'ck_classification_feedback_suggestion_type'"
                )
            )
        ).scalar_one()
    admitted = {part.split("'")[1] for part in clause.split("::") if "'" in part}
    assert admitted == set(STORED_SUGGESTION_TYPES)


async def test_a_pending_item_must_carry_a_due_time() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-shape", PHISHING)
    with pytest.raises(Exception, match="routing_shape"):
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(
                update(IngestItem).where(IngestItem.id == res.item_id).values(routing_due_at=None)
            )


# --- the measurement scores as the router does ---------------------------------------


def _load_eval_script() -> ModuleType:
    path = Path(__file__).resolve().parents[2] / "scripts" / "eval_ingest_routing.py"
    spec = importlib.util.spec_from_file_location("eval_ingest_routing", path)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve their module by name
    spec.loader.exec_module(mod)
    return mod


async def test_the_evaluation_script_scores_as_the_router_does() -> None:
    # The thresholds are measured by scripts/eval_ingest_routing.py on arrays;
    # the router applies them to a pgvector query. Both must compute the same
    # cosines, or the measured precision describes another classifier. Leave
    # one out on the script's side is the router excluding the note itself.
    ev = _load_eval_script()
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await notes_svc.create_note(
            s,
            org_id=w.org,
            actor_id=w.user,
            kind=NoteKind.text,
            title="phishing 3",
            text=f"{PHISHING} {LEDGER} mixed",
            project_id=w.projects["phishing"],
        )
    # The index writes a note's vectors when its transaction commits.
    async with tenant_session(str(w.org), str(w.user)) as s:
        rows = (
            await s.execute(
                select(NotePartIndexPointer.note_id, MemoryBlob.embedding, NoteTag.tag_id)
                .join(
                    MemoryBlob,
                    (MemoryBlob.id == NotePartIndexPointer.blob_id)
                    & (MemoryBlob.org_id == NotePartIndexPointer.org_id),
                )
                .join(NoteTag, NoteTag.note_id == NotePartIndexPointer.note_id)
                .join(Tag, (Tag.id == NoteTag.tag_id) & (Tag.kind == TagKind.project))
                .where(
                    NotePartIndexPointer.org_id == w.org,
                    NotePartIndexPointer.chunk_index < routing.HEAD_CHUNKS,
                )
                .order_by(NotePartIndexPointer.note_id)
            )
        ).all()
        index: dict[uuid.UUID, int] = {}
        notes: list[dict[str, object]] = []
        for note_id, _, tag_id in rows:
            if note_id not in index:
                index[note_id] = len(notes)
                notes.append({"id": str(note_id), "kind": "text", "project": [str(tag_id), "x"]})
        corpus = ev.Corpus(
            notes,
            np.asarray([list(r[1]) for r in rows], dtype=np.float32),
            np.asarray([index[r[0]] for r in rows], dtype=np.int32),
            FakeEmbedder.model_id,
        )
        by_note = {notes[o.index]["id"]: o for o in ev.leave_one_out(corpus)}
        compared = 0
        for note_id in index:
            scored = await routing.score_projects(s, org_id=w.org, note_id=note_id)
            assert scored is not None
            mine = by_note[str(note_id)].top
            assert [c.project_id for c in scored[:2]] == [c.project_id for c in mine]
            assert [c.notes for c in scored[:2]] == [c.notes for c in mine]
            for a, b in zip(scored[:2], mine, strict=True):
                assert abs(a.score - b.score) < 1e-5
            compared += 1
    assert compared == 10


# --- second round: the rules the verification asked for ------------------------------


async def test_an_archived_project_cannot_be_allowed() -> None:
    w = await _world()
    cid, _ = await _connector(w)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text("UPDATE tags SET status = 'archived' WHERE id = :t"),
            {"t": w.projects["ledger"]},
        )
        row = await s.get(IngestConnector, cid)
        assert row is not None
        with pytest.raises(UnprocessableError):
            await svc.update(
                s,
                org_id=w.org,
                actor_id=w.user,
                connector_id=cid,
                expected_version=int(row.version),
                route_project_ids=[w.projects["ledger"]],
            )


async def test_a_note_with_vectors_of_an_uncalibrated_model_is_not_scored(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The thresholds are cosines measured on one model: on another model's
    # vectors the router waits for vectors it can read, then keeps the note.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-uncalibrated", PHISHING)
    monkeypatch.delitem(routing.CALIBRATIONS, FAKE.model_id)
    assert await _route(w, res.item_id) is None
    item = await _item(w, res.item_id)
    assert (item.routing_state, item.routing_attempts, item.routing_model) == ("pending", 1, None)


async def test_a_centroid_reads_only_the_vectors_of_the_calibrated_model() -> None:
    # The ledger notes' vectors relabelled as another model's: the centroid
    # must not mix them in, so ledger has no centroid at all.
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text(
                "UPDATE memory_blobs SET model_id = 'other-model' WHERE id IN ("
                "SELECT p.blob_id FROM note_part_index_pointer p JOIN note_tags nt "
                "ON nt.note_id = p.note_id WHERE nt.tag_id = :t)"
            ),
            {"t": w.projects["ledger"]},
        )
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-mixed", LEDGER)
    assert res.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        scored = await routing.score_projects(s, org_id=w.org, note_id=res.target_id)
    assert scored is not None
    assert scored.calibration == FAKE
    assert {c.project_id for c in scored} == {w.projects["phishing"], w.projects["inbox"]}


async def test_two_moves_of_one_note_are_serialised() -> None:
    # The router's conditional move holds the note's row lock until it
    # commits. A person's move started meanwhile waits, then reads the
    # project the router wrote and replaces it: one project, the person's.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-serial", PHISHING)
    assert res.target_id is not None
    note_id = res.target_id
    router_moved = asyncio.Event()
    release = asyncio.Event()

    async def router() -> bool:
        async with tenant_session(
            str(w.org),
            str(w.user),
            actor_kind="ingest_connector",
            actor_subject_id=str(uuid.uuid4()),
        ) as s:
            moved = await notes_svc.move_if_in(
                s,
                org_id=w.org,
                actor_id=w.user,
                note_id=note_id,
                from_project=w.projects["inbox"],
                to_project=w.projects["phishing"],
            )
            router_moved.set()
            await release.wait()
            return moved

    first = asyncio.create_task(router())
    await router_moved.wait()
    person = asyncio.create_task(_move_as_person(w, note_id, w.projects["ledger"]))
    await asyncio.sleep(0.5)
    assert not person.done(), "the person's move did not wait for the router's lock"
    release.set()
    assert await first is True
    await person
    async with tenant_session(str(w.org), str(w.user)) as s:
        projects = (
            (
                await s.execute(
                    select(NoteTag.tag_id)
                    .join(Tag, Tag.id == NoteTag.tag_id)
                    .where(NoteTag.note_id == note_id, Tag.kind == TagKind.project)
                )
            )
            .scalars()
            .all()
        )
    assert projects == [w.projects["ledger"]]


async def test_the_router_skips_a_note_moved_after_it_read_the_fallback() -> None:
    # The conditional move itself: the fallback it expects is gone.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-moved", PHISHING)
    assert res.target_id is not None
    await _move_as_person(w, res.target_id, w.projects["ledger"])
    async with tenant_session(str(w.org), str(w.user)) as s:
        moved = await notes_svc.move_if_in(
            s,
            org_id=w.org,
            actor_id=w.user,
            note_id=res.target_id,
            from_project=w.projects["inbox"],
            to_project=w.projects["phishing"],
        )
    assert moved is False
    assert await _project_of(w, res.target_id) == w.projects["ledger"]


async def test_a_person_labels_a_note_for_the_centroid_and_an_agent_unlabels_it() -> None:
    # Three recordings kept in the fallback and moved into "phishing" by a
    # person make a phishing centroid; one later moved again by an agent
    # stops counting.
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(Note)
            .where(Note.title.like("phishing %"))
            .values(deleted_at=datetime.datetime.now(datetime.UTC))
        )
    _, raw = await _connector(w, allowed=())
    placed: list[uuid.UUID] = []
    for i in range(3):
        res = await _deliver(raw, f"labelled-{i}", f"{PHISHING} {i}")
        assert res.target_id is not None
        assert await _route(w, res.item_id) is RoutingState.kept
        await _move_as_person(w, res.target_id, w.projects["phishing"])
        placed.append(res.target_id)
    probe = await _deliver(raw, "probe-labelled", PHISHING)
    assert probe.target_id is not None

    async def phishing_notes() -> int | None:
        async with tenant_session(str(w.org), str(w.user)) as s:
            scored = await routing.score_projects(s, org_id=w.org, note_id=probe.target_id)  # type: ignore[arg-type]
        assert scored is not None
        return next((c.notes for c in scored if c.project_id == w.projects["phishing"]), None)

    assert await phishing_notes() == 3
    async with tenant_session(
        str(w.org), str(w.user), actor_kind="mcp_token", actor_subject_id=str(uuid.uuid4())
    ) as s:
        await notes_svc.attach_tag(
            s, org_id=w.org, actor_id=w.user, note_id=placed[0], tag_id=w.projects["ledger"]
        )
        await notes_svc.attach_tag(
            s, org_id=w.org, actor_id=w.user, note_id=placed[0], tag_id=w.projects["phishing"]
        )
    # Back where the person had put it, but by an agent: two notes, no centroid.
    assert await phishing_notes() is None


async def test_the_router_takes_the_note_before_the_item() -> None:
    # The erasure locks the note (it deletes the row) and then writes the
    # item (the foreign key sets note_id NULL). The router must take the two
    # in that order: holding the item while it waits on the note is a
    # deadlock with the erasure, and Postgres cancels one of the two.
    # Observed failing (DeadlockDetectedError) with route_one locking the item
    # FOR UPDATE before the note, on this file's revision.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-lock-order", PHISHING)
    assert res.target_id is not None
    note_id = res.target_id
    locked, release = asyncio.Event(), asyncio.Event()

    async def eraser() -> None:
        async with tenant_session(str(w.org), str(w.user), actor_kind="human_api") as s:
            await s.execute(select(Note.id).where(Note.id == note_id).with_for_update())
            locked.set()
            await release.wait()
            await s.execute(text("DELETE FROM notes WHERE id = :n"), {"n": note_id})

    erasing = asyncio.create_task(eraser())
    await locked.wait()
    router = asyncio.create_task(_route(w, res.item_id))
    await asyncio.sleep(0.5)  # the router has scored and waits on the note
    assert not router.done()
    release.set()
    e_out, r_out = await asyncio.gather(erasing, router, return_exceptions=True)
    assert not isinstance(e_out, BaseException), f"the erasure failed: {e_out!r}"
    assert r_out is RoutingState.skipped
    item = await _item(w, res.item_id)
    assert (item.note_id, item.routing_reason) == (None, RoutingReason.target_gone.value)


async def test_a_decision_of_a_long_model_id_is_recorded_and_so_is_the_move_after_it(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # Calibration.version is a prefix and memory_blobs.model_id (up to 160
    # characters); the item records it and a later move copies it into the
    # feedback. Observed failing with classification_feedback.model_version
    # left at varchar(64): the person's move raised StringDataRightTruncation.
    long_id = "m" * 160
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-long-model-move", PHISHING)
    assert res.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        blob_ids = select(NotePartIndexPointer.blob_id).where(NotePartIndexPointer.org_id == w.org)
        await s.execute(
            update(MemoryBlob).where(MemoryBlob.id.in_(blob_ids)).values(model_id=long_id)
        )
    cal = routing.Calibration(long_id, min_score=routing.MIN_SCORE, min_margin=routing.MIN_MARGIN)
    monkeypatch.setattr(routing, "CALIBRATIONS", {long_id: cal})
    assert await _route(w, res.item_id) is RoutingState.routed
    await _move_as_person(w, res.target_id, w.projects["ledger"])
    [fb] = await _feedback(w, res.target_id)
    assert fb.model_version == cal.version


async def test_deleting_a_project_a_decision_names_keeps_the_decision() -> None:
    # The keys are composite with org_id and SET NULL names the project
    # column alone: the decision stays, without the project, in its
    # workspace. Observed failing with a bare SET NULL (org_id is NOT NULL).
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-project-deleted", PHISHING)
    assert await _route(w, res.item_id) is RoutingState.routed
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(text("DELETE FROM tags WHERE id = :t"), {"t": w.projects["phishing"]})
    item = await _item(w, res.item_id)
    assert (item.org_id, item.routing_state, item.routing_suggested_project_id) == (
        w.org,
        RoutingState.routed.value,
        None,
    )
    assert item.routing_fallback_project_id == w.projects["inbox"]


async def test_the_router_does_not_wait_on_an_item_a_redelivery_holds() -> None:
    # A re-delivery of the same reference locks the item and then writes the
    # note: the other order. The router, holding the note, must not wait on
    # the item, or the two deadlock; it leaves the item due for the next pass.
    # Observed failing (DeadlockDetectedError) with the item taken FOR UPDATE
    # without SKIP LOCKED, on this file's revision.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-redelivery-order", PHISHING)
    assert res.target_id is not None
    note_id = res.target_id
    locked, release = asyncio.Event(), asyncio.Event()

    async def redelivery() -> None:
        async with tenant_session(str(w.org), str(w.user)) as s:
            await s.execute(
                select(IngestItem.id).where(IngestItem.id == res.item_id).with_for_update()
            )
            locked.set()
            await release.wait()
            await s.execute(select(Note.id).where(Note.id == note_id).with_for_update())

    redelivering = asyncio.create_task(redelivery())
    await locked.wait()
    # The router has to finish while the re-delivery still holds the item:
    # that is what "does not wait on it" means, and it needs no clock. A
    # fixed sleep before releasing (the first version) let a router that
    # reached the item after the sleep find it free and route it, which CI
    # measured on the integration of 2.6 (run 48176471724) once the caller's
    # classification made each call slower. A router that waits on the item
    # hangs here until the timeout instead.
    try:
        r_out = await asyncio.wait_for(_route(w, res.item_id), timeout=30)
    finally:
        release.set()
    d_out = (await asyncio.gather(redelivering, return_exceptions=True))[0]
    assert not isinstance(d_out, BaseException), f"the re-delivery failed: {d_out!r}"
    assert r_out is None
    item = await _item(w, res.item_id)
    assert item.routing_state == RoutingState.pending.value
    assert await _route(w, res.item_id) is RoutingState.routed
