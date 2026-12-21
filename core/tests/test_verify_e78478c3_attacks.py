"""Adversarial verification of task e78478c3: routing by content of what an
inbound connector delivers (docs/adr/0107, migration 0066).

Each test states a property the delivery claims or the acceptance asks for,
against the real engine. Written by a verifier who did not author the change;
the helpers are the delivery's own (test_ingest_routing), so a failure here is
about the router, not about a different fixture.
"""

from __future__ import annotations

import datetime
import pathlib
import uuid

import pytest
import sqlalchemy.exc
from sqlalchemy import select, text, update
from test_ingest_routing import (  # type: ignore[import-not-found]
    LEDGER,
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
from mycelium_core.errors import UnprocessableError
from mycelium_core.models.ingest_connector import IngestConnector, IngestItem, RoutingState
from mycelium_core.models.note import Note
from mycelium_core.services import ingest_connectors as svc
from mycelium_core.services import ingest_routing as routing
from mycelium_core.services import notes as notes_svc
from mycelium_worker import ingest_routing as worker_routing

# The delivery's autouse fixture: the deterministic bag-of-words embedder.
__all__ = ["_fake_embedder"]


def _now() -> datetime.datetime:
    return datetime.datetime.now(datetime.UTC)


REPO = pathlib.Path(__file__).resolve().parents[2]


async def _version(w: object, cid: uuid.UUID) -> int:
    async with tenant_session(str(w.org), str(w.user)) as s:  # type: ignore[attr-defined]
        row = await s.get(IngestConnector, cid)
        assert row is not None
        return int(row.version)


# --- a. the visibility guard --------------------------------------------------------


async def test_a_project_of_another_workspace_cannot_be_allowed() -> None:
    w1, w2 = await _world(), await _world()
    cid, _ = await _connector(w1)
    async with tenant_session(str(w1.org), str(w1.user)) as s:
        with pytest.raises(UnprocessableError):
            await svc.update(
                s,
                org_id=w1.org,
                actor_id=w1.user,
                connector_id=cid,
                expected_version=await _version(w1, cid),
                route_project_ids=[w2.projects["phishing"]],
            )


async def test_the_database_refuses_an_allowed_project_of_another_workspace() -> None:
    # The service refuses it; does the table? The foreign key points at
    # tags(id) alone, and row-level security checks only the row's own org.
    w1, w2 = await _world(), await _world()
    cid, _ = await _connector(w1)
    with pytest.raises(sqlalchemy.exc.IntegrityError):
        async with tenant_session(str(w1.org), str(w1.user)) as s:
            await s.execute(
                text(
                    "INSERT INTO ingest_connector_route_projects (org_id, connector_id, "
                    "project_tag_id) VALUES (:o, :c, :t)"
                ),
                {"o": w1.org, "c": cid, "t": w2.projects["phishing"]},
            )


async def test_an_archived_allowed_project_receives_no_note() -> None:
    # A person allowed "phishing", later archived it. The router must not keep
    # filling a project nobody lists any more.
    w = await _world()
    _, raw = await _connector(w)
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            text("UPDATE tags SET status = 'archived' WHERE id = :t"),
            {"t": w.projects["phishing"]},
        )
    res = await _deliver(raw, "rec-archived", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    assert await _project_of(w, res.target_id) != w.projects["phishing"]


async def test_a_project_removed_from_the_list_after_a_decision() -> None:
    w = await _world()
    cid, raw = await _connector(w)
    first = await _deliver(raw, "rec-before", PHISHING)
    assert first.target_id is not None
    assert await _route(w, first.item_id) is RoutingState.routed
    async with tenant_session(str(w.org), str(w.user)) as s:
        await svc.update(
            s,
            org_id=w.org,
            actor_id=w.user,
            connector_id=cid,
            expected_version=await _version(w, cid),
            route_project_ids=[w.projects["ledger"]],
        )
    second = await _deliver(raw, "rec-after", PHISHING)
    assert second.target_id is not None
    assert await _route(w, second.item_id) is RoutingState.kept
    assert (await _item(w, second.item_id)).routing_reason == "not_allowed"
    # The earlier decision is history, not undone by the edit.
    assert await _project_of(w, first.target_id) == w.projects["phishing"]
    assert (await _item(w, first.item_id)).routing_state == RoutingState.routed.value


# --- b. off by default, on every path ------------------------------------------------


async def test_a_connector_row_written_without_the_column_does_not_route() -> None:
    # What migration 0066 leaves on every connector that existed before it:
    # the server default, and nothing queued on delivery.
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
        raw, cid = made.raw, made.connector.id
    async with tenant_session(str(w.org), str(w.user)) as s:
        default = (
            await s.execute(
                text(
                    "SELECT column_default FROM information_schema.columns "
                    "WHERE table_name = 'ingest_connectors' AND column_name = 'routing_enabled'"
                )
            )
        ).scalar_one()
        assert default == "false"
        assert (await s.get(IngestConnector, cid)).routing_enabled is False  # type: ignore[union-attr]
    res = await _deliver(raw, "rec-legacy", PHISHING)
    assert res.routing_state is None
    assert (await _item(w, res.item_id)).routing_state is None


def test_the_migration_backfills_nothing() -> None:
    src = (REPO / "core/migrations/versions/0066_ingest_routing.py").read_text()
    upgrade = src.split("def upgrade()")[1].split("def downgrade()")[0]
    assert "UPDATE ingest_items" not in upgrade
    assert "UPDATE ingest_connectors" not in upgrade
    assert 'routing_enabled", sa.Boolean(), nullable=False, server_default=sa.false()' in upgrade


# --- c. reversibility and the signal --------------------------------------------------


async def _agent_session(w: object):  # type: ignore[no-untyped-def]
    return tenant_session(
        str(w.org),  # type: ignore[attr-defined]
        str(w.user),  # type: ignore[attr-defined]
        actor_kind="mcp_token",
        actor_subject_id=str(uuid.uuid4()),
    )


async def test_an_agent_move_is_recorded_as_an_agent_not_as_the_person() -> None:
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-agent", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    async with await _agent_session(w) as s:
        await notes_svc.attach_tag(
            s, org_id=w.org, actor_id=w.user, note_id=res.target_id, tag_id=w.projects["ledger"]
        )
    [fb] = await _feedback(w, res.target_id)
    assert fb.action == "override"
    assert fb.signals_snapshot["caller"] == "agent"


async def test_the_three_moves_are_each_recorded_with_their_kind() -> None:
    # revert to fallback, then to the suggestion again, then to a third project.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-three", PHISHING)
    assert res.target_id is not None
    await _route(w, res.item_id)
    await _move_as_person(w, res.target_id, w.projects["inbox"])
    await _move_as_person(w, res.target_id, w.projects["phishing"])
    await _move_as_person(w, res.target_id, w.projects["ledger"])
    actions = [f.action for f in await _feedback(w, res.target_id)]
    assert actions[0] == "reject"
    assert actions[2] == "override"
    # Moving a routed note back to where the router had put it is the person
    # agreeing with the router: an "override" here would be a wrong label.
    assert actions[1] == "accept", actions


async def test_an_agent_move_is_not_a_centroid_label() -> None:
    # Module docstring of ingest_routing: "A note counts towards its project's
    # centroid only when a person placed it there, or it predates the router".
    # Three recordings kept in the fallback, then moved into "phishing" by an
    # agent: a model's placement, not a person's.
    w = await _world()
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(Note)
            .where(Note.title.like("phishing %"))
            .values(deleted_at=datetime.datetime.now(datetime.UTC))
        )
    _, raw = await _connector(w, allowed=())
    for i in range(3):
        res = await _deliver(raw, f"kept-{i}", f"{PHISHING} {i}")
        assert res.target_id is not None
        assert await _route(w, res.item_id) is RoutingState.kept
        async with await _agent_session(w) as s:
            await notes_svc.attach_tag(
                s,
                org_id=w.org,
                actor_id=w.user,
                note_id=res.target_id,
                tag_id=w.projects["phishing"],
            )
    probe = await _deliver(raw, "probe", PHISHING)
    assert probe.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        scored = await routing.score_projects(s, org_id=w.org, note_id=probe.target_id)
    assert scored is not None
    assert w.projects["phishing"] not in {c.project_id for c in scored}


# --- d. concurrency, failures ------------------------------------------------------------


async def test_a_person_who_moves_the_note_while_it_is_classified_wins(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # The router reads the note's project, then scores (a vector query over
    # the workspace), then moves. A person's move committed in between must
    # not be overwritten.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-race-person", PHISHING)
    assert res.target_id is not None
    note_id = res.target_id
    original = routing.score_projects

    async def scoring_while_the_person_moves(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        await _move_as_person(w, note_id, w.projects["ledger"])  # its own transaction
        return await original(session, org_id=org_id, note_id=note_id)

    monkeypatch.setattr(routing, "score_projects", scoring_while_the_person_moves)
    await _route(w, res.item_id)
    assert await _project_of(w, note_id) == w.projects["ledger"]


async def test_one_item_that_fails_does_not_stall_the_queue(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    # A statement timeout or a deadlock on the vector query is not a
    # DomainError. The item must be deferred like any failure, and the items
    # behind it decided.
    w = await _world()
    _, raw = await _connector(w)
    bad = await _deliver(raw, "rec-poison", PHISHING)
    good = await _deliver(raw, "rec-behind", LEDGER)
    assert bad.target_id is not None and good.target_id is not None
    async with tenant_session(str(w.org), str(w.user)) as s:
        await s.execute(
            update(IngestItem)
            .where(IngestItem.id == bad.item_id)
            .values(routing_due_at=_now() - datetime.timedelta(hours=1))
        )
    original = routing.score_projects

    async def timing_out(session, *, org_id, note_id):  # type: ignore[no-untyped-def]
        if note_id == bad.target_id:
            raise sqlalchemy.exc.OperationalError(
                "SELECT ...", {}, Exception("canceling statement due to statement timeout")
            )
        return await original(session, org_id=org_id, note_id=note_id)

    monkeypatch.setattr(routing, "score_projects", timing_out)
    for _ in range(3):  # three passes of the worker's own loop body
        await worker_routing.run_once()
    assert (await _item(w, good.item_id)).routing_state == RoutingState.routed.value
    assert (await _item(w, bad.item_id)).routing_attempts >= 1


# --- e/g. the thresholds and the model they were measured on ------------------------


async def test_thresholds_measured_on_bge_m3_are_not_applied_to_another_model() -> None:
    # MIN_SCORE and MIN_MARGIN were measured on bge-m3 vectors. The router
    # reads whatever vectors the index holds and records "centroid-bge-m3" as
    # the model of the decision whatever produced them.
    w = await _world()
    _, raw = await _connector(w)
    res = await _deliver(raw, "rec-model", PHISHING)
    assert res.target_id is not None
    state = await _route(w, res.item_id)
    async with tenant_session(str(w.org), str(w.user)) as s:
        models = set(
            (
                await s.execute(
                    text(
                        "SELECT DISTINCT b.model_id FROM memory_blobs b JOIN "
                        "note_part_index_pointer p ON p.blob_id = b.id WHERE p.note_id = :n"
                    ),
                    {"n": res.target_id},
                )
            )
            .scalars()
            .all()
        )
    assert models == {"fake-embed"}
    item = await _item(w, res.item_id)
    # Either the router refuses vectors of a model it was not calibrated on,
    # or the decision says which model's vectors it read.
    assert state is not RoutingState.routed or "fake-embed" in (item.routing_model or "")


def test_the_threshold_measurement_is_reproducible_from_the_repository() -> None:
    # ADR-0107 reports precision 0.955 at MIN_SCORE/MIN_MARGIN. Is there a
    # script in the repo that recomputes it (leave-one-out, centroid, head
    # chunk) from a workspace export? The evaluation tooling of this repo
    # lives in scripts/ and docs/eval/ (eval_baselines, the embedder rounds);
    # the router's own module and its tests only quote the result.
    hits = []
    for root in ("scripts", "docs/eval"):
        for p in (REPO / root).rglob("*"):
            if not p.is_file() or "__pycache__" in p.parts:
                continue
            body = p.read_text(errors="ignore")
            if "ingest_routing" in body or "centroid-bge-m3" in body or "MIN_MARGIN" in body:
                hits.append(p)
    assert hits, "no evaluation script for the routing thresholds in the repository"


def test_the_adr_thresholds_are_the_code_thresholds() -> None:
    adr = (REPO / "docs/adr/0107-an-inbound-connector-routes-by-content.md").read_text()
    assert f"at least {routing.MIN_SCORE}" in adr
    assert f"at least {routing.MIN_MARGIN}" in adr


# --- f. the shipped defaults leave a Plaud connector as it is -----------------------------


async def test_an_existing_plaud_connector_moves_nothing_after_deploy() -> None:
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
        raw = made.raw
    res = await _deliver(raw, "plaud-1", PHISHING)
    assert res.target_id is not None
    assert await routing.run_due(limit=10_000) >= 0
    assert await _project_of(w, res.target_id) == w.projects["inbox"]
    async with tenant_session(str(w.org), str(w.user)) as s:
        pending = (
            await s.execute(select(IngestItem).where(IngestItem.routing_state.is_not(None)))
        ).all()
    assert pending == []
