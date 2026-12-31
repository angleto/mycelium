"""Per-reader locked JSON ledger and 3-phase crash-recovery protocol.

Stores ONLY fingerprints, lengths, tags, unit ids, and timestamps — never a
copy of any reader transcript text.

3-phase crash boundary protocol (ordering between durable intent and stdout):
    Phase 0 (before ``begin_run``):
        A kill leaves the ledger file completely untouched; the next run sees
        the exact prior state and evaluates the event normally.
    Phase 1 (``begin_run``):
        Under the per-reader flock, writes ``active_run`` (pending outputs with
        digests, unit snapshots, and ``before``/``forgotten`` maps) together
        with the updated evaluator ``Record`` atomically (sibling temp + fsync +
        ``os.replace``) **before** any bytes are written to stdout.
    Phase 2 (``finish_run``, called from ``Run.written()``):
        Under the per-reader flock, promotes ``active_run.pending`` into
        ``sent_log`` with ``delivered_at=None`` (receipts are only stamped when
        ``host.news()`` finds the digest in the reader's transcript), clears
        ``active_run``, and writes atomically.

Recovery on next event:
    If ``active_run`` is still non-None when the next event opens the ledger,
    the previous run was interrupted after Phase 1. Any pending item whose
    digest is NOT among the ``Arrived`` digests reported by ``host.news()`` is
    undone via :func:`agent_harness_adapters.evaluator.give_back` so its units
    return to the front of ``owed``, a single-line ``fault_notice`` is queued,
    a fault is recorded in ``health.json`` for ``mycelium doctor``, and
    ``active_run`` is cleared.
"""

from __future__ import annotations

import fcntl
import json
import os
import time
from collections.abc import Collection, Iterator, Mapping
from contextlib import contextmanager
from typing import Any, Final

from agent_harness_adapters.delivery import Reader
from agent_harness_adapters.evaluator import Held, Record, Said
from mycelium_cli.methods_store import ledgers_dir, record_health_fault

FAULT_LINE: Final[str] = (
    "Previous methods delivery did not complete; pending units will be re-delivered."
)
_MAX_SEEN_CALLS: Final[int] = 512
_MAX_SENT_LOG: Final[int] = 1000


def reader_key(reader: Reader) -> str:
    """Stable filesystem-safe key unique per ``(session, agent)`` pair."""
    import hashlib

    raw = f"{reader.session}\x00{reader.agent or ''}"
    return hashlib.sha256(raw.encode("utf-8", "surrogatepass")).hexdigest()[:32]


def ledger_path(reader: Reader) -> str:
    return os.path.join(ledgers_dir(), f"{reader_key(reader)}.json")


def _lock_path(reader: Reader) -> str:
    return os.path.join(ledgers_dir(), f"{reader_key(reader)}.lock")


@contextmanager
def lock_reader(reader: Reader) -> Iterator[None]:
    """Exclusive per-reader advisory lock (``flock``)."""
    os.makedirs(ledgers_dir(), mode=0o700, exist_ok=True)
    fd = os.open(_lock_path(reader), os.O_CREAT | os.O_RDWR, 0o600)
    try:
        fcntl.flock(fd, fcntl.LOCK_EX)
        yield
    finally:
        try:
            fcntl.flock(fd, fcntl.LOCK_UN)
        finally:
            os.close(fd)


def empty_ledger(reader: Reader) -> dict[str, Any]:
    return {
        "reader": {"session": reader.session, "agent": reader.agent},
        "release_sha256": None,
        "record": Record().as_json(),
        "transcript_cursor": None,
        "seen_calls": [],
        "opening_run": None,
        "active_run": None,
        "queued": {},
        "fault_notice": None,
        "sent_log": [],
    }


def load_ledger(reader: Reader) -> dict[str, Any]:
    path = ledger_path(reader)
    try:
        with open(path, encoding="utf-8") as fh:
            raw = json.load(fh)
    except (OSError, ValueError):
        return empty_ledger(reader)
    if not isinstance(raw, dict):
        return empty_ledger(reader)
    base = empty_ledger(reader)
    base.update(raw)
    return base


def save_ledger(reader: Reader, ledger: Mapping[str, Any]) -> None:
    path = ledger_path(reader)
    os.makedirs(os.path.dirname(path), mode=0o700, exist_ok=True)
    tmp = f"{path}.{os.getpid()}.{time.monotonic_ns()}.tmp"
    payload = (json.dumps(ledger, sort_keys=True) + "\n").encode("utf-8")
    fd = os.open(tmp, os.O_WRONLY | os.O_CREAT | os.O_TRUNC, 0o600)
    try:
        os.write(fd, payload)
        os.fsync(fd)
    except BaseException:
        os.close(fd)
        try:
            os.unlink(tmp)
        except OSError:
            pass
        raise
    os.close(fd)
    os.replace(tmp, path)


def record_of(ledger: Mapping[str, Any]) -> Record:
    raw = ledger.get("record")
    if isinstance(raw, Mapping):
        try:
            return Record.from_json(raw)
        except (KeyError, TypeError, ValueError):
            pass
    return Record()


def serialize_pending(
    said: Said,
    *,
    digest: str,
    event_kind: str,
    tags: Collection[str],
) -> dict[str, Any]:
    return {
        "digest": digest,
        "output": said.output,
        "text_len": len(said.text),
        "event": event_kind,
        "tags": sorted(tags),
        "units": [[uid, held.name, held.wording] for uid, held in said.units.items()],
        "before": [
            [uid, [prev.name, prev.wording] if prev is not None else None]
            for uid, prev in said.before.items()
        ],
        "forgotten": [[uid, held.name, held.wording] for uid, held in said.forgotten.items()],
    }


def _reconstruct_said(item: Mapping[str, Any]) -> Said:
    units = {str(uid): Held(str(name), str(wording)) for uid, name, wording in item["units"]}
    before: dict[str, Held | None] = {}
    for uid, prev in item["before"]:
        before[str(uid)] = None if prev is None else Held(str(prev[0]), str(prev[1]))
    forgotten = {
        str(uid): Held(str(name), str(wording)) for uid, name, wording in item["forgotten"]
    }
    return Said(str(item["output"]), "", units, before, forgotten)


def begin_run(
    ledger: dict[str, Any],
    *,
    run_id: str,
    event_kind: str,
    record: Record,
    pending: list[dict[str, Any]],
    now_ts: float | None = None,
) -> None:
    """Phase 1: record durable intent and updated record BEFORE stdout emission."""
    ledger["record"] = record.as_json()
    ledger["active_run"] = {
        "run_id": run_id,
        "started_at": time.time() if now_ts is None else now_ts,
        "event_kind": event_kind,
        "pending": pending,
    }


def finish_run(
    ledger: dict[str, Any],
    *,
    run_id: str,
    release_sha256: str | None,
    now_ts: float | None = None,
) -> None:
    """Phase 2: promote pending outputs into ``sent_log`` and clear ``active_run``."""
    active = ledger.get("active_run")
    if not isinstance(active, dict) or active.get("run_id") != run_id:
        return
    ts = time.time() if now_ts is None else now_ts
    sent_log: list[dict[str, Any]] = list(ledger.get("sent_log") or [])
    for item in active.get("pending") or []:
        if not isinstance(item, Mapping):
            continue
        sent_log.append(
            {
                "digest": str(item["digest"]),
                "output": str(item["output"]),
                "event": str(item.get("event") or active.get("event_kind") or ""),
                "tags": list(item.get("tags") or []),
                "units": [str(u[0]) for u in (item.get("units") or [])],
                "length": int(item.get("text_len") or 0),
                "sent_at": ts,
                "delivered_at": None,
                "release_sha256": release_sha256,
            }
        )
    ledger["sent_log"] = sent_log[-_MAX_SENT_LOG:]
    ledger["active_run"] = None


def recover_interrupted(
    ledger: dict[str, Any],
    arrived_digests: Collection[str],
    *,
    now_ts: float | None = None,
) -> bool:
    """Undo unarrived units from an unclosed ``active_run`` and queue fault notice."""
    from agent_harness_adapters.evaluator import give_back

    active = ledger.get("active_run")
    if not isinstance(active, dict):
        return False
    record = record_of(ledger)
    arrived = set(arrived_digests)
    pending = active.get("pending") or []
    undone = 0
    for item in reversed(pending):
        if not isinstance(item, Mapping):
            continue
        digest = str(item.get("digest") or "")
        if digest and digest in arrived:
            continue
        if item.get("units"):
            give_back(record, _reconstruct_said(item))
            undone += 1
    ledger["record"] = record.as_json()
    ledger["active_run"] = None
    ledger["fault_notice"] = FAULT_LINE
    run_id = str(active.get("run_id") or "unknown")
    record_health_fault(
        "interrupted_run",
        f"run {run_id} did not finish; {undone} pending item(s) re-owed",
        now_ts=now_ts,
    )
    return True


def apply_arrived(
    ledger: dict[str, Any], arrived_digests: Collection[str], *, now_ts: float | None = None
) -> int:
    """Mark ``sent_log`` rows as delivered ONLY when their digest arrived in receipts."""
    if not arrived_digests:
        return 0
    arrived = set(arrived_digests)
    ts = time.time() if now_ts is None else now_ts
    promoted = 0
    for entry in ledger.get("sent_log") or []:
        if (
            isinstance(entry, dict)
            and entry.get("delivered_at") is None
            and entry.get("digest") in arrived
        ):
            entry["delivered_at"] = ts
            promoted += 1
    return promoted


def mark_call_seen(ledger: dict[str, Any], call_id: str | None) -> bool:
    """Return True if ``call_id`` was newly recorded; False if already seen."""
    if not call_id:
        return True
    seen: list[str] = list(ledger.get("seen_calls") or [])
    if call_id in seen:
        return False
    seen.append(call_id)
    ledger["seen_calls"] = seen[-_MAX_SEEN_CALLS:]
    return True


def enqueue(ledger: dict[str, Any], source: str, text: str) -> None:
    queued = dict(ledger.get("queued") or {})
    queued[source] = text
    ledger["queued"] = queued


def drain_queued(ledger: dict[str, Any]) -> list[str]:
    queued = ledger.get("queued") or {}
    if not isinstance(queued, Mapping) or not queued:
        return []
    texts = [str(v) for v in queued.values() if str(v).strip()]
    ledger["queued"] = {}
    return texts


def record_opening(ledger: dict[str, Any], *, now_ts: float | None = None) -> None:
    ledger["opening_run"] = {
        "started_at": time.time() if now_ts is None else now_ts,
        "closed": False,
    }


def close_opening(ledger: dict[str, Any]) -> None:
    opening = ledger.get("opening_run")
    if isinstance(opening, dict):
        opening["closed"] = True
        ledger["opening_run"] = opening


def take_unopened(ledger: dict[str, Any]) -> bool:
    opening = ledger.get("opening_run")
    if isinstance(opening, dict) and not opening.get("closed"):
        opening["closed"] = True
        ledger["opening_run"] = opening
        return True
    return False


def _summarize_release(entries: list[dict[str, Any]]) -> dict[str, Any]:
    sent = len(entries)
    delivered = sum(1 for e in entries if e.get("delivered_at") is not None)
    units: set[str] = set()
    by_event: dict[str, int] = {}
    for entry in entries:
        for uid in entry.get("units") or []:
            units.add(str(uid))
        event = str(entry.get("event") or "unknown")
        by_event[event] = by_event.get(event, 0) + 1
    return {
        "sent_count": sent,
        "delivered_count": delivered,
        "unconfirmed_count": sent - delivered,
        "unique_units": len(units),
        "by_event": dict(sorted(by_event.items())),
    }


def compare_releases(sha_a: str, sha_b: str, *, root: str | None = None) -> dict[str, Any]:
    """Compare two releases across all ledger records on disk."""
    directory = root or ledgers_dir()
    rows_a: list[dict[str, Any]] = []
    rows_b: list[dict[str, Any]] = []
    if os.path.isdir(directory):
        for name in sorted(os.listdir(directory)):
            if not name.endswith(".json"):
                continue
            path = os.path.join(directory, name)
            try:
                with open(path, encoding="utf-8") as fh:
                    ledger = json.load(fh)
            except (OSError, ValueError):
                continue
            if not isinstance(ledger, dict):
                continue
            for entry in ledger.get("sent_log") or []:
                if not isinstance(entry, dict):
                    continue
                sha = entry.get("release_sha256")
                if sha == sha_a:
                    rows_a.append(entry)
                elif sha == sha_b:
                    rows_b.append(entry)
    return {
        "release_a": {"sha256": sha_a, **_summarize_release(rows_a)},
        "release_b": {"sha256": sha_b, **_summarize_release(rows_b)},
    }


__all__ = [
    "FAULT_LINE",
    "apply_arrived",
    "begin_run",
    "close_opening",
    "compare_releases",
    "drain_queued",
    "empty_ledger",
    "enqueue",
    "finish_run",
    "ledger_path",
    "load_ledger",
    "lock_reader",
    "mark_call_seen",
    "reader_key",
    "record_of",
    "record_opening",
    "recover_interrupted",
    "save_ledger",
    "serialize_pending",
    "take_unopened",
]
