"""Rewrite the references written before ADR-0096 into the ``@`` form, in
every body the platform shows as markdown (task 17013870).

What is rewritten in one body is decided by
:func:`mycelium_core.services.reference_migration.plan_body`; this module
walks the bodies, answers its questions from the database and reports.

The bodies (the census of step 1 of the task):

* ``note_part``: the parts of every note, the bin and the notes waiting for
  review included, reported apart;
* ``task``: every task description;
* ``comment`` and ``suggestion``: the text of an annotation, and the text a
  suggestion proposes, which is spliced into its document when accepted;
* ``checklist``: the text and the body of a checklist item;
* ``turn``: the turns of a conversation note.

What is shown as markdown and is not here, and why: titles (plain text),
agent session messages (plain text), the garden's readings (computed from
note parts on every request, not stored).

An annotation anchors on its document by quoting it (``anchor_quote``, with
``anchor_prefix``/``anchor_suffix``, and a suggestion's ``original_text``).
A rewrite inside a quoted stretch changes the text the quote must find, so
for every open annotation on a document that changes the report says
whether its anchor is untouched, rewritten with the same edits, or cut by
one.

The dry run reads in READ ONLY transactions: nothing can be written, by
this code or by a listener that fires on a read.

Run (backend image, same DB URL as the app):

    python -m mycelium_core.migrate_references --dry-run --out /tmp/refs
"""

from __future__ import annotations

import argparse
import asyncio
import json
import logging
import sys
import uuid
from collections.abc import AsyncIterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

from sqlalchemy import func, select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import get_sessionmaker, tenant_session
from mycelium_core.errors import DomainError
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.body_reference import BodyReference, BodyReferenceSource
from mycelium_core.models.entity_revision import EntityRevision
from mycelium_core.models.note import Note, NoteTurn
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.reference_migration_ledger import ReferenceMigrationLedger
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.models.user import User
from mycelium_core.services import annotations as annotations_svc
from mycelium_core.services import body_references as refs_svc
from mycelium_core.services import entity_revisions as revisions_svc
from mycelium_core.services import note_parts as note_parts_svc
from mycelium_core.services import task_checklist as checklist_svc
from mycelium_core.services import tasks as tasks_svc
from mycelium_core.services.note_effective import effective_note_clause
from mycelium_core.services.reference_extract import Reference
from mycelium_core.services.reference_migration import (
    ANCHOR_FIELDS,
    BodyPlan,
    Edit,
    Known,
    Resolved,
    move_anchor,
    plan_body,
)

logger = logging.getLogger("mycelium.migrate_references")

SAMPLE_LINES = 3


@dataclass(slots=True)
class Doc:
    """One body to plan."""

    source: str
    id: uuid.UUID
    label: str
    body: str
    known: Known = field(default_factory=dict)
    # Where the body lives, for a person to open it.
    route: str = ""
    # Not in the visible perimeter: a note in the bin or waiting for review.
    hidden: bool = False
    # The annotations anchored on this body, when it is a document.
    anchors: list[Annotation] = field(default_factory=list)


def _line_of(body: str, at: int) -> tuple[int, int]:
    s = body.rfind("\n", 0, at) + 1
    e = body.find("\n", at)
    return s, (len(body) if e < 0 else e)


def samples(plan: BodyPlan, n: int = SAMPLE_LINES) -> list[dict[str, str]]:
    """Up to ``n`` lines that change, before and after."""
    out: list[dict[str, str]] = []
    seen: set[int] = set()
    shift = 0
    for e in plan.edits:
        s, end = _line_of(plan.body, e.start)
        if s in seen:
            shift += len(e.new) - len(e.old)
            continue
        seen.add(s)
        before = plan.body[s:end]
        # The same line in the new body: every edit before it moved it.
        ns = s + shift
        ne = plan.new_body.find("\n", ns)
        after = plan.new_body[ns : (len(plan.new_body) if ne < 0 else ne)]
        out.append({"before": before.rstrip("\r"), "after": after.rstrip("\r")})
        shift += len(e.new) - len(e.old)
        if len(out) >= n:
            break
    return out


def anchor_fields(ann: Annotation) -> dict[str, str | None]:
    return {f: getattr(ann, f) for f in ANCHOR_FIELDS}


def anchor_effect(body: str, edits: list[Edit], ann: Annotation) -> str:
    """What the rewrite does to one annotation's anchor: ``untouched``,
    ``rewritten`` (each edit it overlaps lies inside its prefix, its quote
    or its suffix, so the same edits rewrite the anchor), ``cut`` (an edit
    straddles the edge of one of them) or ``unlocated`` (the anchor does not
    find its text today either). The writer moves the anchor by the same
    rule (:func:`reference_migration.move_anchor`)."""
    if ann.anchor_domain != "source" and (ann.anchor_quote or ann.original_text):
        return "unlocated"
    return move_anchor(body, edits, anchor_fields(ann)).effect


@dataclass(slots=True)
class Report:
    docs: list[dict[str, Any]] = field(default_factory=list)
    totals: dict[str, Any] = field(default_factory=dict)

    def add(self, org_id: uuid.UUID, doc: Doc, plan: BodyPlan, anchors: dict[str, int]) -> None:
        if not plan.edits and not plan.skips:
            return
        by_syntax: dict[str, int] = {}
        for e in plan.edits:
            by_syntax[e.syntax] = by_syntax.get(e.syntax, 0) + 1
        self.docs.append(
            {
                "org_id": str(org_id),
                "source": doc.source,
                "id": str(doc.id),
                "label": doc.label,
                "route": doc.route,
                "hidden": doc.hidden,
                "edits": len(plan.edits),
                "by_syntax": by_syntax,
                "skips": [
                    {"old": k.old, "reason": k.reason, "line": _line(plan.body, k.start)}
                    for k in plan.skips
                ],
                "lost": sorted(f"{k}:{i}" for k, i in plan.lost),
                "anchors": anchors,
                "samples": samples(plan),
            }
        )


def _line(body: str, at: int) -> str:
    s, e = _line_of(body, at)
    return body[s:e].rstrip("\r")


# ----------------------------------------------------------- the bodies


async def _docs(session: AsyncSession, org_id: uuid.UUID) -> AsyncIterator[Doc]:
    effective = select(Note.id).where(Note.org_id == org_id, effective_note_clause())
    effective_ids = set((await session.execute(effective)).scalars().all())
    parts = (
        await session.execute(
            select(NotePart, Note.title)
            .join(Note, Note.id == NotePart.note_id)
            .where(NotePart.org_id == org_id)
            .order_by(NotePart.note_id, NotePart.ord)
        )
    ).all()
    anchors = await _anchors(session, org_id)
    for part, title in parts:
        yield Doc(
            source="note_part",
            id=part.id,
            label=f"{title or '(senza titolo)'}{f' / {part.title}' if part.title else ''}",
            body=part.body or "",
            known=await refs_svc.recorded_targets(
                session, source_kind="note_part", source_id=part.id, body=part.body
            ),
            route=f"/notes/{part.note_id}",
            hidden=part.note_id not in effective_ids,
            anchors=anchors.get(("note_part", part.id), []),
        )
    tasks = (await session.execute(select(Task).where(Task.org_id == org_id))).scalars().all()
    for task in tasks:
        yield Doc(
            source="task",
            id=task.id,
            label=task.title,
            body=task.description or "",
            known=await refs_svc.recorded_targets(
                session, source_kind="task", source_id=task.id, body=task.description
            ),
            route=f"/tasks/{task.id}",
            hidden=task.deleted_at is not None,
            anchors=anchors.get(("task_description", task.id), []),
        )
    for group in anchors.values():
        for ann in group:
            where = f"/tasks/{ann.task_id}" if ann.task_id else ""
            yield Doc(
                source=ann.kind,
                id=ann.id,
                label=f"{ann.kind} {str(ann.id)[:8]}",
                body=ann.body or "",
                route=where,
            )
            if ann.kind == "suggestion" and ann.proposed_text:
                yield Doc(
                    source="suggestion_text",
                    id=ann.id,
                    label=f"suggestion {str(ann.id)[:8]}",
                    body=ann.proposed_text,
                    route=where,
                )
    items = (
        (await session.execute(select(TaskChecklistItem).where(TaskChecklistItem.org_id == org_id)))
        .scalars()
        .all()
    )
    for item in items:
        route = (
            f"/tasks/{item.task_id}"
            if item.task_id
            else (f"/notes/{item.note_id}" if item.note_id else "")
        )
        yield Doc(source="checklist", id=item.id, label=item.text[:60], body=item.text, route=route)
        if item.body:
            yield Doc(
                source="checklist_body",
                id=item.id,
                label=item.text[:60],
                body=item.body,
                route=route,
            )
    turns = (
        (await session.execute(select(NoteTurn).where(NoteTurn.org_id == org_id))).scalars().all()
    )
    for turn in turns:
        yield Doc(
            source="turn",
            id=turn.id,
            label=f"turn {turn.ord}",
            body=turn.content or "",
            route=f"/notes/{turn.note_id}",
            hidden=turn.note_id not in effective_ids,
        )


async def _anchors(
    session: AsyncSession, org_id: uuid.UUID
) -> dict[tuple[str, uuid.UUID], list[Annotation]]:
    """Every live annotation, by the document it is anchored on."""
    rows = (
        (
            await session.execute(
                select(Annotation).where(
                    Annotation.org_id == org_id, Annotation.deleted_at.is_(None)
                )
            )
        )
        .scalars()
        .all()
    )
    out: dict[tuple[str, uuid.UUID], list[Annotation]] = {}
    for ann in rows:
        doc = ann.note_part_id if ann.doc_kind == "note_part" else ann.task_id
        if doc is not None:
            out.setdefault((ann.doc_kind, doc), []).append(ann)
    return out


# ----------------------------------------------------------- workspaces


async def _orgs_with_actor() -> dict[uuid.UUID, uuid.UUID]:
    """Every workspace, with a user to act as (an owner when there is one).

    ``organizations`` and ``memberships`` are FORCE-RLS on the tenant GUCs,
    so they are not listed directly: the ``users`` table is not org-scoped,
    and the SECURITY DEFINER ``list_user_organizations`` (migration 0014)
    answers each user's workspaces, as the workspace switcher asks it."""
    sm = get_sessionmaker()
    async with sm() as s, s.begin():
        user_ids = (await s.execute(select(User.id))).scalars().all()
        org_actor: dict[uuid.UUID, uuid.UUID] = {}
        owners: set[uuid.UUID] = set()
        for uid in user_ids:
            rows = (
                await s.execute(
                    text("SELECT org_id, role FROM list_user_organizations(:u)"), {"u": str(uid)}
                )
            ).all()
            for org_id, role in rows:
                if role == "owner" and org_id not in owners:
                    org_actor[org_id] = uid
                    owners.add(org_id)
                elif org_id not in owners and org_id not in org_actor:
                    org_actor[org_id] = uid
    return org_actor


async def dry_run_org(org_id: uuid.UUID, actor_id: uuid.UUID, report: Report) -> None:
    async with tenant_session(str(org_id), str(actor_id)) as session:
        await session.execute(text("SET LOCAL transaction_read_only = on"))
        cache: dict[tuple[str, str, str | None], Resolved | None] = {}

        async def resolve(ref: Reference) -> Resolved | None:
            key = (ref.syntax, ref.token, ref.mention_kind)
            if key not in cache:
                cache[key] = await refs_svc.resolve_reference(session, ref)
            return cache[key]

        async for doc in _docs(session, org_id):
            plan = await plan_body(doc.body, resolve, known=doc.known)
            effects: dict[str, int] = {}
            if plan.edits:
                for ann in doc.anchors:
                    if ann.status != "open":
                        continue
                    eff = anchor_effect(plan.body, plan.edits, ann)
                    effects[eff] = effects.get(eff, 0) + 1
            report.add(org_id, doc, plan, effects)


# ----------------------------------------------------------- the write

SUMMARY = "Migrazione: riferimenti riscritti nella forma @ (task 17013870)"
UNDO_SUMMARY = "Migrazione annullata: riferimenti riportati alla forma di prima (task 17013870)"

WRITABLE = (
    "note_part",
    "task",
    "comment",
    "suggestion",
    "suggestion_text",
    "checklist",
    "checklist_body",
)


class Refused(Exception):
    """A body the migration leaves as it is, for a person, and why."""


@dataclass(slots=True)
class Outcome:
    source: str
    id: uuid.UUID
    status: str  # written | unchanged | refused | undone
    edits: int = 0
    reason: str = ""


@dataclass(slots=True)
class _Live:
    """A body as it is now, and what writing it needs."""

    text: str
    version: int
    known: Known = field(default_factory=dict)
    anchored: list[Annotation] = field(default_factory=list)


def _is_document(source: str) -> bool:
    """A body the projection covers and annotations anchor on."""
    return source in ("note_part", "task")


async def _live(session: AsyncSession, org_id: uuid.UUID, source: str, doc_id: uuid.UUID) -> _Live:
    if source == "note_part":
        part = await session.get(NotePart, doc_id)
        if part is None:
            raise Refused("missing")
        body = part.body or ""
        return _Live(
            body,
            int(part.version),
            await refs_svc.recorded_targets(
                session, source_kind="note_part", source_id=doc_id, body=part.body
            ),
            await _anchored(session, org_id, "note_part", doc_id),
        )
    if source == "task":
        task = await session.get(Task, doc_id)
        if task is None:
            raise Refused("missing")
        return _Live(
            task.description or "",
            int(task.version),
            await refs_svc.recorded_targets(
                session, source_kind="task", source_id=doc_id, body=task.description
            ),
            await _anchored(session, org_id, "task_description", doc_id),
        )
    if source in ("comment", "suggestion", "suggestion_text"):
        ann = await session.get(Annotation, doc_id)
        if ann is None or ann.deleted_at is not None:
            raise Refused("missing")
        text_ = ann.proposed_text if source == "suggestion_text" else ann.body
        return _Live(text_ or "", int(ann.version))
    if source in ("checklist", "checklist_body"):
        item = await session.get(TaskChecklistItem, doc_id)
        if item is None:
            raise Refused("missing")
        return _Live((item.text if source == "checklist" else item.body) or "", int(item.version))
    raise Refused(f"{source} is not rewritten")


async def _anchored(
    session: AsyncSession, org_id: uuid.UUID, doc_kind: str, doc_id: uuid.UUID
) -> list[Annotation]:
    col = Annotation.note_part_id if doc_kind == "note_part" else Annotation.task_id
    rows = await session.execute(
        select(Annotation)
        .where(
            Annotation.org_id == org_id,
            Annotation.doc_kind == doc_kind,
            col == doc_id,
            Annotation.deleted_at.is_(None),
        )
        .order_by(Annotation.id)
    )
    return list(rows.scalars().all())


async def _latest_system_revision(
    session: AsyncSession, entity_kind: str, entity_id: uuid.UUID
) -> uuid.UUID | None:
    return (
        await session.execute(
            select(EntityRevision.id)
            .where(
                EntityRevision.entity_kind == entity_kind,
                EntityRevision.entity_id == entity_id,
                EntityRevision.channel == "system",
            )
            .order_by(EntityRevision.started_at.desc())
            .limit(1)
        )
    ).scalar_one_or_none()


async def _store(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    source: str,
    doc_id: uuid.UUID,
    version: int,
    new_text: str,
) -> uuid.UUID | None:
    """Write one body through the platform's own path for it, as a new
    version on the ``system`` channel. Returns the revision it made, when
    the body has a history."""
    if source == "note_part":
        await note_parts_svc.update_part(
            session,
            org_id=org_id,
            actor_id=actor_id,
            part_id=doc_id,
            expected_version=version,
            body=new_text,
            channel="system",
        )
        note_id = (
            await session.execute(select(NotePart.note_id).where(NotePart.id == doc_id))
        ).scalar_one()
        return await _latest_system_revision(session, "note", note_id)
    if source == "task":
        await tasks_svc.update_task(
            session,
            org_id=org_id,
            actor_id=actor_id,
            task_id=doc_id,
            expected_version=version,
            values={"description": new_text},
            channel="system",
        )
        return await _latest_system_revision(session, "task", doc_id)
    if source in ("comment", "suggestion", "suggestion_text"):
        column = "proposed_text" if source == "suggestion_text" else "body"
        _v, revision = await annotations_svc.rewrite_by_system(
            session,
            org_id=org_id,
            actor_id=actor_id,
            annotation_id=doc_id,
            expected_version=version,
            values={column: new_text},
        )
        return revision
    if source in ("checklist", "checklist_body"):
        await checklist_svc.update_item(
            session,
            org_id=org_id,
            actor_id=actor_id,
            item_id=doc_id,
            expected_version=version,
            text=new_text if source == "checklist" else None,
            body=new_text if source == "checklist_body" else None,
        )
        return None
    raise Refused(f"{source} is not rewritten")


async def _resolved_targets(
    session: AsyncSession, source: str, doc_id: uuid.UUID
) -> set[tuple[str, uuid.UUID]]:
    """What the projection says a document names: its resolved rows."""
    col = BodyReferenceSource.note_part_id if source == "note_part" else BodyReferenceSource.task_id
    rows = await session.execute(
        select(BodyReference.target_kind, BodyReference.target_id)
        .join(BodyReferenceSource, BodyReferenceSource.id == BodyReference.source_id)
        .where(col == doc_id, BodyReference.status == "resolved")
    )
    return {(k, i) for k, i in rows.all() if k is not None and i is not None}


async def _project_now(session: AsyncSession, source: str, doc_id: uuid.UUID) -> None:
    now = (await session.execute(select(func.now()))).scalar_one()
    if source == "note_part":
        await refs_svc.project_part(session, part_id=doc_id, first_seen_at=now)
    else:
        await refs_svc.project_task(session, task_id=doc_id, first_seen_at=now)


async def _move_anchors(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    plan: BodyPlan,
    anchored: list[Annotation],
) -> list[dict[str, Any]]:
    """Move the anchors the rewrite overlaps with the text. Planned before
    anything is written: one anchor the rewrite would cut refuses the whole
    body."""
    moves: list[tuple[Annotation, dict[str, str | None]]] = []
    for ann in anchored:
        if ann.anchor_domain != "source":
            continue
        mv = move_anchor(plan.body, plan.edits, anchor_fields(ann))
        if mv.effect == "cut":
            raise Refused(f"the rewrite cuts the anchor of annotation {ann.id}")
        if mv.effect == "rewritten" and mv.fields:
            moves.append((ann, mv.fields))
    out: list[dict[str, Any]] = []
    for ann, fields in moves:
        before = {k: getattr(ann, k) for k in fields}
        _v, revision = await annotations_svc.rewrite_by_system(
            session,
            org_id=org_id,
            actor_id=actor_id,
            annotation_id=ann.id,
            expected_version=int(ann.version),
            values=fields,
        )
        await revisions_svc.set_summary(session, revision_id=revision, summary=SUMMARY)
        out.append({"id": str(ann.id), "before": before, "after": fields})
    return out


async def write_doc(
    org_id: uuid.UUID, actor_id: uuid.UUID, source: str, doc_id: uuid.UUID
) -> Outcome:
    """Rewrite one body, in its own transaction, as the platform.

    The body is planned again on what it is now (an edit since the dry run
    is seen), written through its own service as a new version with the
    migration's label, its anchors moved with it, recorded in the ledger,
    and checked before commit: the stored text is the planned one, and for
    a document the projection, recomputed, names at least what it named.
    Anything that fails rolls the body back whole and is reported."""
    try:
        async with tenant_session(str(org_id), str(actor_id), actor_kind="system") as session:
            return await _write_in(session, org_id, actor_id, source, doc_id)
    except Refused as exc:
        return Outcome(source, doc_id, "refused", reason=str(exc))
    except DomainError as exc:
        return Outcome(source, doc_id, "refused", reason=f"{type(exc).__name__}: {exc}")


async def _write_in(
    session: AsyncSession,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    source: str,
    doc_id: uuid.UUID,
) -> Outcome:
    if source not in WRITABLE:
        raise Refused(f"{source} is not rewritten")
    cache: dict[tuple[str, str, str | None], Resolved | None] = {}

    async def resolve(ref: Reference) -> Resolved | None:
        key = (ref.syntax, ref.token, ref.mention_kind)
        if key not in cache:
            cache[key] = await refs_svc.resolve_reference(session, ref)
        return cache[key]

    live = await _live(session, org_id, source, doc_id)
    plan = await plan_body(live.text, resolve, known=live.known)
    if not plan.edits:
        return Outcome(source, doc_id, "unchanged")
    if plan.lost:
        raise Refused("the rewrite would name less: " + ", ".join(sorted(map(str, plan.lost))))
    before = await _resolved_targets(session, source, doc_id) if _is_document(source) else set()
    revision = await _store(
        session,
        org_id=org_id,
        actor_id=actor_id,
        source=source,
        doc_id=doc_id,
        version=live.version,
        new_text=plan.new_body,
    )
    session.expire_all()
    stored = (await _live(session, org_id, source, doc_id)).text
    if stored != plan.new_body:
        raise Refused("the stored text is not the planned one")
    moved = await _move_anchors(
        session, org_id=org_id, actor_id=actor_id, plan=plan, anchored=live.anchored
    )
    if revision is not None:
        await revisions_svc.set_summary(session, revision_id=revision, summary=SUMMARY)
    session.add(
        ReferenceMigrationLedger(
            org_id=org_id,
            source=source,
            doc_id=doc_id,
            before=live.text,
            after=plan.new_body,
            edits=len(plan.edits),
            anchors=moved,
        )
    )
    await session.flush()
    if _is_document(source):
        await _project_now(session, source, doc_id)
        after = await _resolved_targets(session, source, doc_id)
        if not before <= after:
            missing = ", ".join(f"{k}:{i}" for k, i in sorted(before - after))
            raise Refused(f"the projection lost {missing}")
    return Outcome(source, doc_id, "written", edits=len(plan.edits))


async def undo_doc(
    org_id: uuid.UUID, actor_id: uuid.UUID, source: str, doc_id: uuid.UUID
) -> Outcome:
    """Take back the rewrite of one body: the text before, and the anchors
    as they were, written as a new version. Only when nobody wrote over the
    rewrite since; otherwise refused, and the body is left as it is."""
    try:
        async with tenant_session(str(org_id), str(actor_id), actor_kind="system") as session:
            row = (
                await session.execute(
                    select(ReferenceMigrationLedger).where(
                        ReferenceMigrationLedger.org_id == org_id,
                        ReferenceMigrationLedger.source == source,
                        ReferenceMigrationLedger.doc_id == doc_id,
                        ReferenceMigrationLedger.undone_at.is_(None),
                    )
                )
            ).scalar_one_or_none()
            if row is None:
                raise Refused("not rewritten by the migration")
            live = await _live(session, org_id, source, doc_id)
            if live.text != row.after:
                raise Refused("changed since the rewrite")
            anns = {str(a.id): a for a in live.anchored}
            for move in row.anchors:
                ann = anns.get(move["id"])
                if ann is None or any(getattr(ann, k) != v for k, v in move["after"].items()):
                    raise Refused(f"the anchor of annotation {move['id']} changed since")
            revision = await _store(
                session,
                org_id=org_id,
                actor_id=actor_id,
                source=source,
                doc_id=doc_id,
                version=live.version,
                new_text=row.before,
            )
            for move in row.anchors:
                ann = anns[move["id"]]
                await session.refresh(ann)
                await annotations_svc.rewrite_by_system(
                    session,
                    org_id=org_id,
                    actor_id=actor_id,
                    annotation_id=ann.id,
                    expected_version=int(ann.version),
                    values=move["before"],
                )
            if revision is not None:
                await revisions_svc.set_summary(session, revision_id=revision, summary=UNDO_SUMMARY)
            row.undone_at = (await session.execute(select(func.now()))).scalar_one()
            await session.flush()
            return Outcome(source, doc_id, "undone", edits=row.edits)
    except Refused as exc:
        return Outcome(source, doc_id, "refused", reason=str(exc))
    except DomainError as exc:
        return Outcome(source, doc_id, "refused", reason=f"{type(exc).__name__}: {exc}")


async def write_org(org_id: uuid.UUID, actor_id: uuid.UUID, report: Report) -> list[Outcome]:
    """Plan every body (read only), then write each one that changes in its
    own transaction."""
    await dry_run_org(org_id, actor_id, report)
    todo = [
        (d["source"], uuid.UUID(d["id"]))
        for d in report.docs
        if d["org_id"] == str(org_id) and d["edits"]
    ]
    return [await write_doc(org_id, actor_id, src, did) for src, did in todo]


def totals(report: Report) -> dict[str, Any]:
    t: dict[str, Any] = {
        "documents_changed": 0,
        "edits": 0,
        "by_source": {},
        "by_syntax": {},
        "skips": {},
        "hidden_documents_changed": 0,
        "documents_with_lost": 0,
        "anchors": {},
    }
    for d in report.docs:
        if d["edits"]:
            t["documents_changed"] += 1
            t["by_source"][d["source"]] = t["by_source"].get(d["source"], 0) + 1
            if d["hidden"]:
                t["hidden_documents_changed"] += 1
        t["edits"] += d["edits"]
        for k, v in d["by_syntax"].items():
            t["by_syntax"][k] = t["by_syntax"].get(k, 0) + v
        for s in d["skips"]:
            t["skips"][s["reason"]] = t["skips"].get(s["reason"], 0) + 1
        if d["lost"]:
            t["documents_with_lost"] += 1
        for k, v in d["anchors"].items():
            t["anchors"][k] = t["anchors"].get(k, 0) + v
    return t


def _write(path: Path, payload: str) -> None:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(payload)


async def main_async(out: Path) -> int:
    """The dry run: plan every body and report, writing nothing."""
    report = Report()
    orgs = await _orgs_with_actor()
    for org_id, actor_id in orgs.items():
        await dry_run_org(org_id, actor_id, report)
    report.totals = totals(report)
    payload = json.dumps(
        {"totals": report.totals, "docs": report.docs}, ensure_ascii=False, indent=1
    )
    await asyncio.to_thread(_write, out / "report.json", payload)
    logger.info("dry run: %s", json.dumps(report.totals, ensure_ascii=False))
    # A document that would name less after the rewrite is a defect of the
    # rewrite, not a finding to review.
    return 1 if report.totals["documents_with_lost"] else 0


def outcome_totals(outcomes: list[Outcome]) -> dict[str, Any]:
    t: dict[str, Any] = {"by_status": {}, "edits": 0, "refused": {}}
    for o in outcomes:
        t["by_status"][o.status] = t["by_status"].get(o.status, 0) + 1
        if o.status in ("written", "undone"):
            t["edits"] += o.edits
        if o.status == "refused":
            key = o.reason.split(":")[0]
            t["refused"][key] = t["refused"].get(key, 0) + 1
    return t


def _outcomes_json(outcomes: list[Outcome]) -> str:
    return json.dumps(
        {
            "totals": outcome_totals(outcomes),
            "outcomes": [
                {
                    "source": o.source,
                    "id": str(o.id),
                    "status": o.status,
                    "edits": o.edits,
                    "reason": o.reason,
                }
                for o in outcomes
            ],
        },
        ensure_ascii=False,
        indent=1,
    )


def _parse_only(values: list[str]) -> set[tuple[str, uuid.UUID]]:
    out: set[tuple[str, uuid.UUID]] = set()
    for v in values:
        source, _, raw = v.partition(":")
        out.add((source, uuid.UUID(raw)))
    return out


async def write_async(out: Path, *, limit: int | None, only: set[tuple[str, uuid.UUID]]) -> int:
    """The write: plan, then rewrite each body that changes, ``limit`` at
    most, or only the ``only`` ones when given."""
    outcomes: list[Outcome] = []
    orgs = await _orgs_with_actor()
    for org_id, actor_id in orgs.items():
        report = Report()
        await dry_run_org(org_id, actor_id, report)
        for d in report.docs:
            if not d["edits"]:
                continue
            key = (d["source"], uuid.UUID(d["id"]))
            if only and key not in only:
                continue
            if limit is not None and len(outcomes) >= limit:
                break
            outcomes.append(await write_doc(org_id, actor_id, *key))
    await asyncio.to_thread(_write, out / "write.json", _outcomes_json(outcomes))
    logger.info("write: %s", json.dumps(outcome_totals(outcomes), ensure_ascii=False))
    return 0


async def undo_async(out: Path, *, only: set[tuple[str, uuid.UUID]], every: bool) -> int:
    """Take back the rewrite of the ``only`` bodies, or of every body the
    ledger holds as rewritten."""
    outcomes: list[Outcome] = []
    orgs = await _orgs_with_actor()
    for org_id, actor_id in orgs.items():
        async with tenant_session(str(org_id), str(actor_id)) as session:
            await session.execute(text("SET LOCAL transaction_read_only = on"))
            rows = (
                await session.execute(
                    select(ReferenceMigrationLedger.source, ReferenceMigrationLedger.doc_id).where(
                        ReferenceMigrationLedger.org_id == org_id,
                        ReferenceMigrationLedger.undone_at.is_(None),
                    )
                )
            ).all()
        for source, doc_id in rows:
            if every or (source, doc_id) in only:
                outcomes.append(await undo_doc(org_id, actor_id, source, doc_id))
    await asyncio.to_thread(_write, out / "undo.json", _outcomes_json(outcomes))
    logger.info("undo: %s", json.dumps(outcome_totals(outcomes), ensure_ascii=False))
    return 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    mode = parser.add_mutually_exclusive_group(required=True)
    mode.add_argument("--dry-run", action="store_true")
    mode.add_argument("--write", action="store_true")
    mode.add_argument("--undo", action="store_true")
    parser.add_argument("--out", type=Path, required=True)
    parser.add_argument("--limit", type=int, default=None, help="--write: at most N bodies")
    parser.add_argument(
        "--only",
        action="append",
        default=[],
        metavar="SOURCE:ID",
        help="--write/--undo: only this body (repeatable)",
    )
    parser.add_argument("--all", action="store_true", help="--undo: every rewritten body")
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    only = _parse_only(args.only)
    if args.write:
        return asyncio.run(write_async(args.out, limit=args.limit, only=only))
    if args.undo:
        if not only and not args.all:
            parser.error("--undo needs --only SOURCE:ID or --all")
        return asyncio.run(undo_async(args.out, only=only, every=args.all))
    return asyncio.run(main_async(args.out))


if __name__ == "__main__":
    sys.exit(main())
