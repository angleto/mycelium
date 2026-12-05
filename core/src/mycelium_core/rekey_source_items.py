"""Bind recordings a push connector delivered to the pull connector that now
reads the same source (docs/adr/0097), so switching from a Zapier zap to the
pull sync does not make every recording a second note.

A zap delivered each recording with ``external_ref = "<prefix><create_time>"``
(``plaud:1733390400`` or ``plaud:2026-12-04T09:30:00Z``): the source's own id
was not in the zap's payload, its start time was. This lists the source
through the pull connector, matches each delivered item to the ONE recording
that started within :data:`TOLERANCE` of it, and gives the pull connector an
item for that recording bound to the existing note, with the fingerprints of
what the source has now. The next sync then finds the recording known and
unchanged: it adds the audio and the type tag, and writes no section twice.

One-off and idempotent: a recording the pull connector already has is left
alone, and running it again binds nothing new. A dry run (the default)
writes nothing and reports what it would bind; ``--apply`` binds. An item
whose start time matches no recording, or two, is reported and not bound:
guessing would attach a recording to someone else's note.

    python -m mycelium_core.rekey_source_items --org ORG --user USER \\
        --from-connector PUSH_ID --to-connector PULL_ID [--prefix plaud:] [--apply]

The pull connector writes as ``--user``, who must be its acting person and the
owner of its connection; the push connector must be in the same workspace.
"""

from __future__ import annotations

import argparse
import asyncio
import datetime
import json
import logging
import sys
import uuid
from dataclasses import dataclass, field

from sqlalchemy import select

from mycelium_core.config import get_settings
from mycelium_core.db import tenant_session
from mycelium_core.models.ingest_connector import (
    IngestConnector,
    IngestConnectorMode,
    IngestItem,
    IngestKind,
    IngestOutcome,
)
from mycelium_core.services import source_sync
from mycelium_core.services.source_session import SourceNetwork
from mycelium_core.sources import RecordingRef

_log = logging.getLogger("mycelium.rekey_source_items")

#: How far a delivered start time may be from the source's. The zap passed
#: the source's own timestamp through, so they agree to the second; the
#: tolerance absorbs a rounding to seconds, not a different clock.
TOLERANCE = datetime.timedelta(seconds=2)


@dataclass(frozen=True, slots=True)
class Binding:
    external_ref: str
    source_id: str
    note_id: uuid.UUID


@dataclass
class RekeyReport:
    applied: bool
    bound: list[Binding] = field(default_factory=list)
    already: list[str] = field(default_factory=list)
    unmatched: list[str] = field(default_factory=list)
    ambiguous: list[str] = field(default_factory=list)
    unreadable: list[str] = field(default_factory=list)

    def as_dict(self) -> dict[str, object]:
        return {
            "applied": self.applied,
            "bound": [
                {
                    "external_ref": b.external_ref,
                    "source_id": b.source_id,
                    "note_id": str(b.note_id),
                }
                for b in self.bound
            ],
            "already_bound": self.already,
            "unmatched": self.unmatched,
            "ambiguous": self.ambiguous,
            "unreadable": self.unreadable,
        }


def parse_start(raw: str) -> datetime.datetime | None:
    """A delivered ``create_time``: epoch seconds or milliseconds, or ISO
    8601. None when it is neither."""
    raw = raw.strip()
    try:
        if raw.isdigit():
            n = int(raw)
            return datetime.datetime.fromtimestamp(n / 1000 if n > 10**11 else n, tz=datetime.UTC)
        ts = datetime.datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except (ValueError, OverflowError, OSError):
        return None
    return (ts if ts.tzinfo else ts.replace(tzinfo=datetime.UTC)).astimezone(datetime.UTC)


async def rekey(
    *,
    org_id: uuid.UUID,
    user_id: uuid.UUID,
    push_connector_id: uuid.UUID,
    pull_connector_id: uuid.UUID,
    prefix: str = "plaud:",
    apply: bool = False,
    network: SourceNetwork | None = None,
) -> RekeyReport:
    report = RekeyReport(applied=apply)
    async with tenant_session(str(org_id), str(user_id)) as s:
        pull = await s.get(IngestConnector, pull_connector_id)
        push = await s.get(IngestConnector, push_connector_id)
        if pull is None or pull.mode != IngestConnectorMode.pull.value:
            raise SystemExit("--to-connector is not a pull connector of this workspace")
        if pull.acting_user_id != user_id:
            raise SystemExit("--user is not the pull connector's acting person")
        if push is None or push.mode != IngestConnectorMode.push.value:
            raise SystemExit("--from-connector is not a push connector of this workspace")
        delivered: list[tuple[str, uuid.UUID]] = [
            (i.external_ref, i.note_id)
            for i in (
                await s.execute(
                    select(IngestItem)
                    .where(
                        IngestItem.connector_id == push_connector_id,
                        IngestItem.external_ref.startswith(prefix),
                        IngestItem.note_id.is_not(None),
                    )
                    .order_by(IngestItem.external_ref)
                )
            ).scalars()
            if i.note_id is not None
        ]
        known = set(
            (
                await s.execute(
                    select(IngestItem.external_ref).where(
                        IngestItem.connector_id == pull_connector_id
                    )
                )
            ).scalars()
        )
        bound_notes = set(
            (
                await s.execute(
                    select(IngestItem.note_id).where(
                        IngestItem.connector_id == pull_connector_id,
                        IngestItem.note_id.is_not(None),
                    )
                )
            ).scalars()
        )

    claim = source_sync.Claim(
        connector_id=pull_connector_id,
        org_id=org_id,
        acting_user_id=user_id,
        started_at=datetime.datetime.now(datetime.UTC),
    )
    async with source_sync.open_source(claim, network=network) as src:
        refs = await src.adapter.list_since(src.tools, None)
        for external_ref, note_id in delivered:
            if note_id in bound_notes:
                report.already.append(external_ref)
                continue
            start = parse_start(external_ref[len(prefix) :])
            hits: list[RecordingRef] = (
                [r for r in refs if abs(r.started_at - start) <= TOLERANCE] if start else []
            )
            if not hits:
                report.unmatched.append(external_ref)
                continue
            if len(hits) > 1:
                report.ambiguous.append(external_ref)
                continue
            ref = hits[0]
            if ref.source_id in known:
                report.already.append(external_ref)
                continue
            binding = Binding(external_ref, ref.source_id, note_id)
            if not apply:
                report.bound.append(binding)
                continue
            try:
                recording = await src.adapter.fetch(src.tools, ref.source_id)
            except Exception as exc:
                _log.warning("could not read %s: %s", ref.source_id, exc)
                report.unreadable.append(external_ref)
                continue
            async with tenant_session(str(org_id), str(user_id)) as s:
                fps = await source_sync.fingerprints(
                    s, adapter=src.adapter, recording=recording, user_id=user_id
                )
                missing = sorted(source_sync.still_missing(recording, {}))
                s.add(
                    IngestItem(
                        org_id=org_id,
                        connector_id=pull_connector_id,
                        external_ref=ref.source_id,
                        kind=IngestKind.note.value,
                        note_id=note_id,
                        payload_sha256=b"",
                        last_outcome=IngestOutcome.unchanged.value,
                        response_snapshot={"rekeyed_from": external_ref},
                        # No part is the sync's: the delivered note is one
                        # body. A section the source changes later is added
                        # as a part, never written over the delivered text.
                        pull_state={"parts": {}, "fps": fps, "missing": missing},
                        # The audio the zap never carried arrives on the
                        # next sync, as for any recording missing a section.
                        recheck_until=datetime.datetime.now(datetime.UTC)
                        + datetime.timedelta(days=get_settings().source_sync_recheck_days),
                    )
                )
                await s.flush()
            known.add(ref.source_id)
            bound_notes.add(note_id)
            report.bound.append(binding)
    return report


def main(argv: list[str] | None = None) -> None:
    logging.basicConfig(level=logging.INFO)
    p = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    p.add_argument("--org", type=uuid.UUID, required=True)
    p.add_argument("--user", type=uuid.UUID, required=True)
    p.add_argument("--from-connector", type=uuid.UUID, required=True)
    p.add_argument("--to-connector", type=uuid.UUID, required=True)
    p.add_argument("--prefix", default="plaud:")
    p.add_argument("--apply", action="store_true", help="bind; without it, only report")
    args = p.parse_args(argv)
    report = asyncio.run(
        rekey(
            org_id=args.org,
            user_id=args.user,
            push_connector_id=args.from_connector,
            pull_connector_id=args.to_connector,
            prefix=args.prefix,
            apply=args.apply,
        )
    )
    sys.stdout.write(json.dumps(report.as_dict(), indent=2) + "\n")


if __name__ == "__main__":
    main()
