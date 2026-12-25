"""Count, and when told to delete, the search text of tasks that are gone.

Until task 6d20f922 the purge of a project or of a client deleted its tasks
and left their index blobs: the title and the description of each stayed in
``memory_blobs``, and a search returned them as loose text. The purge erases
them now; this is for the ones already stored, which nothing else reaches:
the pointer that tied a blob to its task went with the task.

What it takes
-------------
A blob the task index wrote (namespace ``task``, no author and no model on
it, which every memory a caller writes carries at least one of), that no
index pointer names, and whose sources are all gone. A source is there while
its row is: a task in the bin exists, so its blob is never touched. A blob
with no source left is taken too, since that is what an erasure under another
project's perimeter left behind.

What it only counts
-------------------
The memories written by a person or an agent that cite nothing but tasks that
are gone. The timer that empties the bin leaves them on purpose
(docs/adr/0041, ``entity_revisions.hard_delete_soft_deleted``), and nothing
tells them from those a purge left.

RUNNING IT. Nothing beyond the pod's own environment is needed:

  kubectl -n mycelium-production exec deploy/mycelium-backend -- \\
      python -m mycelium_core.sweep_orphan_blobs [--delete]

Without ``--delete`` it counts and writes nothing. It may be run again: what
is gone is not counted twice. It walks the workspaces one by one in a
``tenant_session``, as ``rekey_attachments`` does and for the same reason:
outside one, row-level security shows it nothing.
"""

from __future__ import annotations

import argparse
import asyncio
import uuid
from collections.abc import Sequence
from dataclasses import dataclass

from sqlalchemy import ColumnElement, String, and_, cast, delete, func, or_, select

from mycelium_core.db import tenant_session
from mycelium_core.migrate_attachments import _all_org_ids, _owner_of
from mycelium_core.models.annotation import Annotation
from mycelium_core.models.memory_blob import BlobSource, MemoryBlob
from mycelium_core.models.task import Task
from mycelium_core.services import comment_search
from mycelium_core.services.memory import is_free_memory


@dataclass
class Counts:
    # Index blobs of tasks that are gone: deleted, or to delete.
    orphans: int = 0
    # Memories that cite only tasks that are gone, always left.
    memories_left: int = 0


def _has_a_source_that_exists() -> ColumnElement[bool]:
    """Compared as text: ``source_id`` is one, and casting it would fail on a
    memory's hand-written source. A kind this does not know counts as there."""
    task_there = select(Task.id).where(cast(Task.id, String) == BlobSource.source_id).exists()
    comment_there = (
        select(Annotation.id).where(cast(Annotation.id, String) == BlobSource.source_id).exists()
    )
    return (
        select(BlobSource.blob_id)
        .where(
            BlobSource.blob_id == MemoryBlob.id,
            or_(
                and_(BlobSource.source_kind == "task", task_there),
                and_(BlobSource.source_kind == comment_search.SOURCE_KIND, comment_there),
                BlobSource.source_kind.not_in(("task", comment_search.SOURCE_KIND)),
            ),
        )
        .exists()
    )


def _written_by_the_task_index() -> ColumnElement[bool]:
    return and_(
        MemoryBlob.namespace == "task",
        MemoryBlob.created_by.is_(None),
        MemoryBlob.origin_model_id.is_(None),
    )


async def sweep_workspace(org_id: uuid.UUID, owner: uuid.UUID, *, delete_them: bool) -> Counts:
    orphan = and_(
        MemoryBlob.org_id == org_id,
        _written_by_the_task_index(),
        is_free_memory(),
        ~_has_a_source_that_exists(),
    )
    cites_a_task = (
        select(BlobSource.blob_id)
        .where(BlobSource.blob_id == MemoryBlob.id, BlobSource.source_kind == "task")
        .exists()
    )
    memory = and_(
        MemoryBlob.org_id == org_id,
        ~_written_by_the_task_index(),
        is_free_memory(),
        cites_a_task,
        ~_has_a_source_that_exists(),
    )
    async with tenant_session(str(org_id), str(owner), actor_kind="system") as s:
        left = (
            await s.execute(select(func.count()).select_from(MemoryBlob).where(memory))
        ).scalar_one()
        ids = list((await s.execute(select(MemoryBlob.id).where(orphan))).scalars())
        if delete_them and ids:
            # By the condition and not by the ids read above: what it deletes
            # is what is an orphan when it is deleted.
            gone = await s.execute(delete(MemoryBlob).where(orphan).returning(MemoryBlob.id))
            ids = list(gone.scalars())
    return Counts(orphans=len(ids), memories_left=int(left))


async def sweep(*, delete_them: bool, org_ids: Sequence[uuid.UUID] | None = None) -> Counts:
    total = Counts()
    for org_id in org_ids if org_ids is not None else await _all_org_ids():
        owner = await _owner_of(org_id)
        if owner is None:
            print(f"workspace {org_id}: no owner to act as, skipped")
            continue
        found = await sweep_workspace(org_id, owner, delete_them=delete_them)
        if found.orphans or found.memories_left:
            print(
                f"workspace {org_id}: {'deleted' if delete_them else 'to delete'}"
                f" {found.orphans}, memories left {found.memories_left}"
            )
        total.orphans += found.orphans
        total.memories_left += found.memories_left
    return total


async def main() -> None:
    ap = argparse.ArgumentParser(description=(__doc__ or "").splitlines()[0])
    ap.add_argument(
        "--delete",
        action="store_true",
        help="Delete them. Without it, only count: nothing is written.",
    )
    ap.add_argument(
        "--org",
        action="append",
        default=None,
        metavar="UUID",
        help="Limit the sweep to this workspace; repeatable. Default: every workspace.",
    )
    args = ap.parse_args()
    org_ids = [uuid.UUID(o) for o in args.org] if args.org else None
    total = await sweep(delete_them=args.delete, org_ids=org_ids)
    verb = "deleted" if args.delete else "to_delete"
    print(f"\nDone. {verb}={total.orphans} memories_left={total.memories_left}")


if __name__ == "__main__":
    asyncio.run(main())
