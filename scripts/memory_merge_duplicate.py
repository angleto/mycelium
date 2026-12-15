"""Fold one memory into another and delete the copy (docs/adr/0123).

The data step of the release that introduced a memory's reach: copies written
before write-time deduplication existed are joined into one memory, with the
survivor's origin, the copy's sources and tags, the reach given here, and a
new text when one is given. ``memory.merge_duplicate`` does the work, in one
transaction; this script only finds the workspace and the acting member.

The ids are arguments, never constants of the repository. Run it in the
backend pod after the migration to 0098, once per pair, and read what it
prints before running the next:

    kubectl -n <namespace> exec -i deploy/<backend> -- \\
      python - --survivor <uuid> --duplicate <uuid> --reach workspace \\
               --text "<the merged text>" --dry-run < scripts/memory_merge_duplicate.py

``--dry-run`` prints both memories and what would change, and writes nothing.
Without it the merge runs and prints the survivor as it is afterwards.
``--text`` replaces the survivor's text (re-embedded); omit it to keep it.
The script itself arrives on stdin, so the text is an argument, not a file.
"""

from __future__ import annotations

import argparse
import asyncio
import sys
import uuid

from sqlalchemy import select

from mycelium_core.db import admin_session, tenant_session
from mycelium_core.models.membership import Membership, Role
from mycelium_core.models.memory_blob import MemoryBlob, Reach
from mycelium_core.services import memory as memory_svc


def _args(argv: list[str]) -> argparse.Namespace:
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--survivor", required=True, type=uuid.UUID)
    p.add_argument("--duplicate", required=True, type=uuid.UUID)
    p.add_argument("--reach", required=True, choices=[r.value for r in Reach])
    p.add_argument("--text", default=None, help="The survivor's new text; omitted: kept.")
    p.add_argument("--dry-run", action="store_true")
    return p.parse_args(argv)


def _show(label: str, b: MemoryBlob) -> None:
    print(f"{label}: {b.id} origin={b.project_id} reach={b.reach} namespace={b.namespace}")
    print(f"  {(b.text or '')[:400]!r}")


async def main(argv: list[str]) -> int:
    a = _args(argv)
    text_body = a.text.strip() if a.text is not None else None
    if text_body == "":
        print("refused: --text is empty", file=sys.stderr)
        return 2
    async with admin_session() as s:
        org_id = (
            await s.execute(select(MemoryBlob.org_id).where(MemoryBlob.id == a.survivor))
        ).scalar_one_or_none()
        if org_id is None:
            print(f"refused: no memory {a.survivor}", file=sys.stderr)
            return 2
        dup_org = (
            await s.execute(select(MemoryBlob.org_id).where(MemoryBlob.id == a.duplicate))
        ).scalar_one_or_none()
        if dup_org != org_id:
            print(f"refused: {a.duplicate} is not a memory of the same workspace", file=sys.stderr)
            return 2
        # The owner acts: the audit row names a person of the workspace.
        actor_id = (
            await s.execute(
                select(Membership.user_id)
                .where(Membership.org_id == org_id, Membership.role == Role.owner)
                .order_by(Membership.user_id)
                .limit(1)
            )
        ).scalar_one()
    async with tenant_session(str(org_id), str(actor_id)) as s:
        rows = {
            b.id: b
            for b in (
                await s.execute(
                    select(MemoryBlob).where(MemoryBlob.id.in_([a.survivor, a.duplicate]))
                )
            )
            .scalars()
            .all()
        }
        _show("survivor ", rows[a.survivor])
        _show("duplicate", rows[a.duplicate])
        if a.dry_run:
            print(
                f"dry run: would set reach {a.reach}, "
                f"{'replace' if text_body else 'keep'} the text, delete {a.duplicate}"
            )
            if text_body:
                print(f"  new text: {text_body[:400]!r}")
            return 0
        merged = await memory_svc.merge_duplicate(
            s,
            org_id=org_id,
            actor_id=actor_id,
            survivor_id=a.survivor,
            duplicate_id=a.duplicate,
            reach=Reach(a.reach),
            text_body=text_body,
            operation_id=f"merge-duplicate:{a.survivor}:{a.duplicate}",
        )
        _show("merged   ", merged)
    return 0


if __name__ == "__main__":
    raise SystemExit(asyncio.run(main(sys.argv[1:])))
