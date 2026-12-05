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

from sqlalchemy import select, text
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.db import get_sessionmaker, tenant_session
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.note import Note, NoteTurn
from mycelium_core.models.note_part import NotePart
from mycelium_core.models.task import Task
from mycelium_core.models.task_checklist_item import TaskChecklistItem
from mycelium_core.models.user import User
from mycelium_core.services import body_references as refs_svc
from mycelium_core.services.note_effective import effective_note_clause
from mycelium_core.services.reference_extract import Reference
from mycelium_core.services.reference_migration import BodyPlan, Edit, Known, Resolved, plan_body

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


def anchor_effect(body: str, edits: list[Edit], ann: Annotation) -> str:
    """What the rewrite does to one annotation's anchor: ``untouched``,
    ``rewritten`` (every edit it overlaps lies inside its quoted stretch, so
    the same edits rewrite the quote), ``cut`` (an edit straddles its edge)
    or ``unlocated`` (the anchor does not find its text today either)."""
    quote = ann.anchor_quote or ann.original_text or ""
    if not quote:
        return "untouched"
    if ann.anchor_domain != "source":
        return "unlocated"
    pfx, sfx = ann.anchor_prefix or "", ann.anchor_suffix or ""
    needle = pfx + quote + sfx
    i = body.find(needle)
    if i < 0 or body.find(needle, i + 1) >= 0:
        i = body.find(quote)
        if i < 0 or body.find(quote, i + 1) >= 0:
            return "unlocated"
        pfx, sfx = "", ""
    lo, hi = i, i + len(pfx) + len(quote) + len(sfx)
    touched = [e for e in edits if e.start < hi and e.end > lo]
    if not touched:
        return "untouched"
    if all(lo <= e.start and e.end <= hi for e in touched):
        return "rewritten"
    return "cut"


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


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=(__doc__ or "").split("\n\n")[0])
    parser.add_argument("--dry-run", action="store_true", required=True)
    parser.add_argument("--out", type=Path, required=True)
    args = parser.parse_args(argv)
    logging.basicConfig(level=logging.INFO, format="%(message)s")
    return asyncio.run(main_async(args.out))


if __name__ == "__main__":
    sys.exit(main())
