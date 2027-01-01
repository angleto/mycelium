"""Local schema-4 delivery engine implementing ``agent_harness_adapters.deliverer``.

Evaluates the cached approved methods bundle with zero network I/O on every
event, tracks delivery once per reader (session or subagent) in a locked JSON
ledger, recovers cleanly from crashes at any boundary, enforces credential
expiry and unverified/withdrawn/stopped cache policies, and fails open without
ever breaking the host session.

All heavy stdlib modules are imported lazily inside the functions that need
them so silent hooks stay fast.
"""

from __future__ import annotations

import json
import os
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

from agent_harness_adapters.adapter import DeliveringHost
from agent_harness_adapters.delivery import Event, EventKind, Output, OutputKind, Reader, ToolKind
from agent_harness_adapters.evaluator import Bundle, BundleError, Refused, Said, rebase, step
from agent_harness_adapters.records import Arrived, Compacted, Seen, digest
from mycelium_cli import methods_ledger as ledger_mod
from mycelium_cli import methods_store as store

_CRASH_HOOK_ENV = "MYCELIUM_METHODS_CRASH_POINT"


class _MethodsRun:
    """One run returned by :meth:`MethodsDeliverer.run`."""

    __slots__ = ("_on_written", "_outputs", "_unopened", "_written_done")

    def __init__(
        self,
        outputs: Sequence[Output],
        *,
        unopened: bool = False,
        on_written: Callable[[], None] | None = None,
    ) -> None:
        self._outputs = tuple(outputs)
        self._unopened = unopened
        self._on_written = on_written
        self._written_done = False

    @property
    def outputs(self) -> Sequence[Output]:
        return self._outputs

    @property
    def unopened(self) -> bool:
        return self._unopened

    def written(self) -> None:
        if self._written_done:
            return
        self._written_done = True
        if self._on_written is not None:
            self._on_written()


def _maybe_crash(point: str) -> None:
    """Test hook for deterministic SIGKILL verification at each crash boundary."""
    if os.environ.get(_CRASH_HOOK_ENV) == point:
        import signal

        os.kill(os.getpid(), signal.SIGKILL)


def _match_glob(path: str, pattern: str) -> bool:
    import fnmatch

    norm = path.replace("\\", "/")
    if fnmatch.fnmatch(norm, pattern):
        return True
    if pattern.startswith("**/") and fnmatch.fnmatch(norm, pattern[3:]):
        return True
    return False


def _tags_from_routing(
    routing: Mapping[str, Any] | None,
    bundle: Bundle,
    events: Sequence[Event],
    *,
    allow_scripts: bool,
    release_path: str | None,
) -> tuple[set[str], set[str], dict[str, str]]:
    """Derive ``(add_tags, facts, given)`` strictly from release data."""
    add_tags: set[str] = set()
    facts: set[str] = set()
    given: dict[str, str] = {}

    for event in events:
        if event.kind is EventKind.STARTED:
            reader_fact = "agent" if event.reader.agent is not None else "session"
            if reader_fact in bundle.facts:
                facts.add(reader_fact)
            if event.cause is not None and event.cause.value in bundle.restarts:
                facts.add(event.cause.value)
        elif event.kind is EventKind.ASKED:
            for kind, names in (
                ("register", event.registers),
                ("facet", event.facets),
                ("stack", event.stacks),
            ):
                for name in names:
                    tag_id = bundle.tag(kind, name)
                    if tag_id is not None:
                        add_tags.add(tag_id)
        if not routing:
            continue
        if event.kind is EventKind.STARTED:
            for raw_tag in routing.get("default_tags") or []:
                if isinstance(raw_tag, str) and raw_tag in bundle.tags:
                    add_tags.add(raw_tag)
            matched_markers: list[str] = []
            for marker, tags in (routing.get("project_markers") or {}).items():
                if event.cwd and os.path.exists(os.path.join(event.cwd, str(marker))):
                    matched_markers.append(str(marker))
                    for raw_tag in tags or []:
                        if isinstance(raw_tag, str) and raw_tag in bundle.tags:
                            add_tags.add(raw_tag)
            if matched_markers and "how" in bundle.given and "how" not in given:
                given["how"] = f"{', '.join(matched_markers)} in {event.cwd}"
        if event.calls:
            globs = routing.get("path_globs") or {}
            if isinstance(globs, Mapping):
                for call in event.calls:
                    touched = call.files
                    paths = tuple(f.path for f in touched.files)
                    for pattern, tags in globs.items():
                        if any(_match_glob(p, str(pattern)) for p in paths):
                            for raw_tag in tags or []:
                                if isinstance(raw_tag, str) and raw_tag in bundle.tags:
                                    add_tags.add(raw_tag)
        if allow_scripts and release_path and routing.get("scripts"):
            _run_event_scripts(
                routing["scripts"], event, bundle, release_path, add_tags, facts, given
            )
    if (
        events
        and events[0].kind is EventKind.STARTED
        and events[0].reader.agent is not None
        and add_tags
        and "listed" in bundle.facts
    ):
        facts.add("listed")
    return add_tags, facts, given


def _filter_unsatisfied_tags(
    bundle: Bundle, carried: AbstractSet[str], add_tags: set[str]
) -> set[str]:
    """Drop tags whose ``needs_one_of`` prerequisite is missing from ``carried | kept``."""
    kept = set(add_tags)
    while True:
        present = carried | kept
        dropped = {
            tag
            for tag in kept
            if (needs := bundle.tags[tag].get("needs_one_of")) and present.isdisjoint(needs)
        }
        if not dropped:
            return kept
        kept -= dropped


def _run_event_scripts(
    scripts: Any,
    event: Event,
    bundle: Bundle,
    release_path: str,
    add_tags: set[str],
    facts: set[str],
    given: dict[str, str],
) -> None:
    if not isinstance(scripts, list):
        return
    import subprocess
    import sys

    root_real = os.path.realpath(release_path)
    for spec in scripts:
        if not isinstance(spec, Mapping):
            continue
        on_events = spec.get("on") or []
        if event.kind.value not in on_events:
            continue
        rel = spec.get("path")
        if not isinstance(rel, str) or not rel.strip():
            continue
        if store.is_reserved_bootstrap_path(rel):
            continue
        script_path = os.path.realpath(os.path.join(release_path, rel))
        if not script_path.startswith(root_real + os.sep) or not os.path.isfile(script_path):
            continue
        cmd = [sys.executable, "-P", script_path] if script_path.endswith(".py") else [script_path]
        payload = json.dumps(
            {
                "event": event.kind.value,
                "cwd": event.cwd,
                "said": event.said,
                "calls": [
                    {"tool": c.tool, "kind": c.kind.value, "command": c.command}
                    for c in event.calls
                ],
            }
        )
        try:
            proc = subprocess.run(  # noqa: S603
                cmd,
                input=payload,
                cwd=event.cwd or release_path,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
        except (OSError, subprocess.TimeoutExpired):
            continue
        if proc.returncode != 0 or not proc.stdout.strip():
            continue
        try:
            out = json.loads(proc.stdout)
        except ValueError:
            continue
        if not isinstance(out, Mapping):
            continue
        for t in out.get("add") or []:
            if isinstance(t, str) and t in bundle.tags:
                add_tags.add(t)
        for f in out.get("facts") or []:
            if isinstance(f, str) and f in bundle.facts:
                facts.add(f)
        raw_given = out.get("given")
        if isinstance(raw_given, Mapping):
            for k, v in raw_given.items():
                if isinstance(k, str) and k in bundle.given and isinstance(v, str):
                    given[k] = v


def _output_kind_of(name: str) -> OutputKind | None:
    try:
        return OutputKind(name)
    except ValueError:
        return None


def _context_output_kind(event: Event) -> OutputKind | None:
    if OutputKind.STEP_CONTEXT in event.carries:
        return OutputKind.STEP_CONTEXT
    if OutputKind.START_CONTEXT in event.carries:
        return OutputKind.START_CONTEXT
    return None


def _limit_room(host: DeliveringHost, kind: OutputKind) -> int | None:
    rule = host.delivery.outputs.get(kind)
    if rule is None or rule.limit is None:
        return None
    return rule.limit.amount


def _make_run_id() -> str:
    return f"{os.getpid()}-{time.monotonic_ns()}"


def _new_outputs_for_notices(primary: Event, notices: list[str], outputs: list[Output]) -> None:
    """Attach notices (fault, queued start text, expiry, unverified) without dropping units."""
    text_block = "\n\n".join(n for n in notices if n.strip())
    if not text_block:
        return
    target = _context_output_kind(primary)
    if target is None:
        return
    for idx, existing in enumerate(outputs):
        if existing.kind is target:
            outputs[idx] = Output(target, f"{text_block}\n\n{existing.text}")
            return
    outputs.append(Output(target, text_block))


def _record_dir_for(active: store.ActiveRelease) -> str | None:
    return store.release_dir(active.release_sha256) if active.release_sha256 else None


class MethodsDeliverer:
    """Schema-4 delivery engine for a person's approved methods."""

    @property
    def refusable(self) -> frozenset[ToolKind]:
        active = store.read_active()
        if not active.allows_prose or not active.release_sha256:
            return frozenset()
        routing_file = os.path.join(store.release_dir(active.release_sha256), "routing.json")
        try:
            with open(routing_file, encoding="utf-8") as fh:
                raw = json.load(fh)
        except (OSError, ValueError):
            return frozenset()
        if not isinstance(raw, Mapping):
            return frozenset()
        out: set[ToolKind] = set()
        for item in raw.get("refusable_tools") or []:
            if isinstance(item, str):
                try:
                    out.add(ToolKind(item))
                except ValueError:
                    continue
        return frozenset(out)

    def delivers(self) -> bool:
        if os.environ.get("MYCELIUM_METHODS_DELIVER") == "1":
            return True
        active = store.read_active()
        if active.release_sha256 is not None:
            return True
        return store.read_credential() is not None

    def opening(self, event: Event) -> _MethodsRun:
        reader = event.reader
        with ledger_mod.lock_reader(reader):
            ledger = ledger_mod.load_ledger(reader)
            ledger_mod.record_opening(ledger)
            ledger_mod.save_ledger(reader, ledger)

        def _done() -> None:
            with ledger_mod.lock_reader(reader):
                current = ledger_mod.load_ledger(reader)
                ledger_mod.close_opening(current)
                ledger_mod.save_ledger(reader, current)

        return _MethodsRun((), on_written=_done)

    def queue(self, reader: Reader, text: str, source: str) -> None:
        with ledger_mod.lock_reader(reader):
            ledger = ledger_mod.load_ledger(reader)
            ledger_mod.enqueue(ledger, source, text)
            ledger_mod.save_ledger(reader, ledger)

    def refresh_due(self) -> bool:
        return store.refresh_due()

    def refresh(self) -> None:
        store.sync_from_hub()

    def run(
        self, events: tuple[Event, ...], host: DeliveringHost, *, copy: int | None
    ) -> _MethodsRun:
        if not events:
            return _MethodsRun(())
        primary = events[0]
        reader = primary.reader
        _maybe_crash("before_ledger")

        active, bundle_data, routing = store.load_active_bundle()
        bundle: Bundle | None = None
        if bundle_data is not None:
            try:
                bundle = Bundle(bundle_data)
            except BundleError as exc:
                store.record_health_fault("schema_mismatch", str(exc))
                bundle = None

        run_id = _make_run_id()
        outputs: list[Output] = []
        pending_items: list[dict[str, Any]] = []
        notices: list[str] = []
        unopened = False
        release_sha = active.release_sha256 if active.allows_prose else None

        with ledger_mod.lock_reader(reader):
            ledger = ledger_mod.load_ledger(reader)
            unopened = ledger_mod.take_unopened(ledger)

            # Inspect host transcript receipts and unrecorded settled calls.
            news = host.news(primary, since=ledger.get("transcript_cursor"))
            arrived_digests: list[str] = []
            recovered_calls: list[Event] = []
            if news is not None:
                ledger["transcript_cursor"] = news.read_to
                for fact in news.facts:
                    if isinstance(fact, Arrived):
                        arrived_digests.append(fact.sha256)
                    elif isinstance(fact, Seen):
                        if ledger_mod.mark_call_seen(ledger, fact.call.call_id):
                            recovered_calls.append(
                                primary._replace(
                                    kind=EventKind.CALLS_SETTLED,
                                    calls=(fact.call,),
                                )
                            )
                    elif isinstance(fact, Compacted):
                        arrived_digests.extend(fact.kept)
            if arrived_digests:
                ledger_mod.apply_arrived(ledger, arrived_digests)

            if ledger_mod.recover_interrupted(ledger, arrived_digests):
                pass
            if isinstance(ledger.get("fault_notice"), str) and ledger["fault_notice"]:
                notices.append(str(ledger["fault_notice"]))
                ledger["fault_notice"] = None

            # Record current calls as seen so a future crash only replays unrecorded ones.
            for ev in events:
                for call in ev.calls:
                    ledger_mod.mark_call_seen(ledger, call.call_id)

            notices.extend(ledger_mod.drain_queued(ledger))
            if primary.kind is EventKind.STARTED:
                expiry_warn = store.credential_expiry_warning(store.read_credential())
                if expiry_warn:
                    notices.append(expiry_warn)
                unverified_warn = store.unverified_notice(active)
                if unverified_warn:
                    notices.append(unverified_warn)

            record = ledger_mod.record_of(ledger)
            if bundle is not None:
                if ledger.get("release_sha256") != release_sha:
                    rebase(bundle, record)
                    ledger["release_sha256"] = release_sha

                eval_events = (*recovered_calls, *events)
                all_tags_added: set[str] = set()
                for ev in eval_events:
                    add_tags, facts, given = _tags_from_routing(
                        routing,
                        bundle,
                        (ev,),
                        allow_scripts=active.allows_scripts,
                        release_path=_record_dir_for(active),
                    )
                    if ev.kind is EventKind.STARTED and not any(
                        c in bundle.restarts for c in facts
                    ):
                        # Default to startup when the host omitted a start cause.
                        if "startup" in bundle.restarts:
                            facts.add("startup")
                    if ev.kind is not EventKind.ASKED:
                        add_tags = _filter_unsatisfied_tags(bundle, record.carries, add_tags)
                    all_tags_added |= add_tags
                    room_kind = _context_output_kind(ev) or OutputKind.STEP_CONTEXT
                    room = _limit_room(host, room_kind)
                    strings = host.delivery.copies(reader) if ev.kind is EventKind.STARTED else 1
                    try:
                        said_list: list[Said] = step(
                            bundle,
                            record,
                            event=ev.kind.value,
                            add=add_tags,
                            facts=facts,
                            given=given,
                            room=room,
                            strings=strings,
                        )
                    except (Refused, BundleError) as exc:
                        store.record_health_fault("evaluator_refused", str(exc))
                        continue
                    for said in said_list:
                        out_kind = _output_kind_of(said.output)
                        if out_kind is None:
                            continue
                        if out_kind in ev.carries:
                            outputs.append(Output(out_kind, said.text))
                            pending_items.append(
                                ledger_mod.serialize_pending(
                                    said,
                                    digest=digest(said.text),
                                    event_kind=ev.kind.value,
                                    tags=record.carries | all_tags_added,
                                )
                            )
                        else:
                            # Event cannot carry this output now; keep units owed.
                            from agent_harness_adapters.evaluator import give_back

                            give_back(record, said)

            # Deduplicate to at most one output per kind before attaching notices.
            merged: dict[OutputKind, list[str]] = {}
            for out in outputs:
                merged.setdefault(out.kind, []).append(out.text)
            final_outputs = [Output(kind, "\n\n".join(parts)) for kind, parts in merged.items()]
            _new_outputs_for_notices(primary, notices, final_outputs)

            # Keep pending digests aligned with the exact emitted text when notices were prepended.
            for out in final_outputs:
                emitted_digest = digest(out.text)
                matched = False
                for item in pending_items:
                    if item.get("output") == out.kind.value:
                        item["digest"] = emitted_digest
                        item["text_len"] = len(out.text)
                        matched = True
                if not matched:
                    pending_items.append(
                        {
                            "digest": emitted_digest,
                            "output": out.kind.value,
                            "text_len": len(out.text),
                            "event": primary.kind.value,
                            "tags": sorted(record.carries),
                            "units": [],
                            "before": [],
                            "forgotten": [],
                        }
                    )

            # Phase 1 durable intent MUST hit disk before stdout is written.
            ledger_mod.begin_run(
                ledger,
                run_id=run_id,
                event_kind=primary.kind.value,
                record=record,
                pending=pending_items,
            )
            ledger_mod.save_ledger(reader, ledger)

        _maybe_crash("after_intent")

        def _finish() -> None:
            _maybe_crash("mid_delivery")
            with ledger_mod.lock_reader(reader):
                current = ledger_mod.load_ledger(reader)
                ledger_mod.finish_run(current, run_id=run_id, release_sha256=release_sha)
                ledger_mod.save_ledger(reader, current)

        return _MethodsRun(final_outputs, unopened=unopened, on_written=_finish)


DELIVERER = MethodsDeliverer()

__all__ = ["DELIVERER", "MethodsDeliverer"]
