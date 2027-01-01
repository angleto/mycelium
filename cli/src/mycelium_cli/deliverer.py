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

import fnmatch
import functools
import json
import os
import re
import time
from collections.abc import Callable, Mapping, Sequence
from collections.abc import Set as AbstractSet
from typing import Any

from agent_harness_adapters.adapter import DeliveringHost
from agent_harness_adapters.delivery import (
    Event,
    EventKind,
    Limit,
    Output,
    OutputKind,
    Reader,
    ToolKind,
)
from agent_harness_adapters.evaluator import (
    Bundle,
    BundleError,
    Refused,
    Said,
    give_back,
    rebase,
    step,
)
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


@functools.lru_cache(maxsize=512)
def _compile_glob(pattern: str) -> Callable[[str, str], bool]:
    """Compile a path glob into a fast ``(norm_path, basename) -> bool`` matcher."""
    pat = pattern.replace("\\", "/")
    has_prefix = pat.startswith("**/")
    stripped = pat[3:] if has_prefix else pat
    if has_prefix and "/" not in stripped:
        if stripped.startswith("*") and not any(ch in stripped[1:] for ch in "*?[]"):
            suffix = stripped[1:]

            def _match_suffix(_norm: str, base: str) -> bool:
                return base.endswith(suffix)

            return _match_suffix
        if not any(ch in stripped for ch in "*?[]"):
            name = stripped

            def _match_name(_norm: str, base: str) -> bool:
                return base == name

            return _match_name
        rx = re.compile(fnmatch.translate(stripped))

        def _match_base_rx(_norm: str, base: str) -> bool:
            return rx.match(base) is not None

        return _match_base_rx
    if (
        has_prefix
        and stripped.endswith("/*")
        and "/" not in stripped[:-2]
        and not any(ch in stripped[:-2] for ch in "*?[]")
    ):
        seg = stripped[:-2]
        mid = f"/{seg}/"
        head = f"{seg}/"

        def _match_dir(norm: str, _base: str) -> bool:
            return mid in norm or norm.startswith(head)

        return _match_dir
    rx_full = re.compile(fnmatch.translate(pat))
    if has_prefix:
        rx_sub = re.compile(fnmatch.translate(stripped))

        def _match_prefixed(norm: str, _base: str) -> bool:
            return rx_full.match(norm) is not None or rx_sub.match(norm) is not None

        return _match_prefixed

    def _match_full(norm: str, _base: str) -> bool:
        return rx_full.match(norm) is not None

    return _match_full


def _match_glob(path: str, pattern: str) -> bool:
    norm = path.replace("\\", "/")
    base = norm.rsplit("/", 1)[-1]
    return _compile_glob(pattern)(norm, base)


def _match_entries_against_pairs(
    entries: Sequence[tuple[str, tuple[str, ...]]],
    pairs: Sequence[tuple[str, str]],
    *,
    carried: AbstractSet[str],
    add_tags: set[str],
) -> None:
    """Match ``(pattern, tag_tuple)`` entries against ``(norm, basename)`` pairs quickly."""
    if not entries or not pairs:
        return
    # Fast-path O(1) / C-level indexes for pure suffix and exact-basename patterns.
    by_suffix: dict[str, list[str]] = {}
    by_name: dict[str, list[str]] = {}
    general: list[tuple[Callable[[str, str], bool], tuple[str, ...]]] = []
    for pattern, tags in entries:
        pat = pattern.replace("\\", "/")
        has_prefix = pat.startswith("**/")
        stripped = pat[3:] if has_prefix else pat
        if has_prefix and "/" not in stripped:
            if stripped.startswith("*") and not any(ch in stripped[1:] for ch in "*?[]"):
                by_suffix.setdefault(stripped[1:], []).extend(tags)
                continue
            if not any(ch in stripped for ch in "*?[]"):
                by_name.setdefault(stripped, []).extend(tags)
                continue
        general.append((_compile_glob(pattern), tags))

    if by_suffix or by_name:
        suffix_items = tuple(by_suffix.keys())
        suffix_map = {s: tuple(t) for s, t in by_suffix.items()}
        name_map = {n: tuple(t) for n, t in by_name.items()}
        for _norm, base in pairs:
            if name_map:
                hit_name = name_map.get(base)
                if hit_name is not None:
                    add_tags.update(t for t in hit_name if t not in carried)
            if suffix_items and base.endswith(suffix_items):
                for s, tag_tuple in suffix_map.items():
                    if base.endswith(s):
                        add_tags.update(t for t in tag_tuple if t not in carried)

    for matcher, tag_tuple in general:
        if all(t in add_tags or t in carried for t in tag_tuple):
            continue
        if any(matcher(norm, base) for norm, base in pairs):
            add_tags.update(t for t in tag_tuple if t not in carried)


def _eligible_glob_entries(
    raw_map: Any,
    bundle: Bundle,
    present: AbstractSet[str],
) -> list[tuple[str, tuple[str, ...]]]:
    """Keep only glob patterns with at least one unheld, currently eligible tag."""
    if not isinstance(raw_map, Mapping):
        return []
    entries: list[tuple[str, tuple[str, ...]]] = []
    for pattern, tags in raw_map.items():
        if not isinstance(tags, list):
            continue
        wanted: list[str] = []
        for raw_tag in tags:
            if not isinstance(raw_tag, str) or raw_tag in present:
                continue
            tag_meta = bundle.tags.get(raw_tag)
            if tag_meta is None:
                continue
            needs = tag_meta.get("needs_one_of")
            if needs and present.isdisjoint(needs):
                continue
            wanted.append(raw_tag)
        if wanted:
            entries.append((str(pattern), tuple(wanted)))
    return entries


def _read_marker_registers(cwd: str, marker: str, bundle: Bundle) -> list[str]:
    """Read optional ``register: a, b`` lines from a marker file (e.g. ``.seh``)."""
    path = os.path.join(cwd, marker)
    try:
        with open(path, "rb") as fh:
            raw = fh.read(4096)
    except OSError:
        return []
    text = raw.decode("utf-8", errors="ignore")
    out: list[str] = []
    for line in text.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.lower().startswith("register:"):
            _, _, rest = stripped.partition(":")
            for part in rest.split(","):
                name = part.strip()
                if not name:
                    continue
                tid = bundle.tag("register", name)
                if tid is not None and tid not in out:
                    out.append(tid)
    return out


def _match_phrase(prompt_norm: str, words: list[str], pattern: str) -> bool:
    """Linear O(N) word-boundary phrase/prefix matcher (zero regexes).

    Trailing ``*`` matches a word prefix (e.g. ``confront*`` matches ``confronta``).
    Plain words/phrases match exact normalized words in order.
    """
    pat = " ".join(pattern.lower().split())
    if not pat:
        return False
    if pat.endswith("*") and " " not in pat:
        prefix = pat[:-1]
        return bool(prefix) and any(w.startswith(prefix) for w in words)
    pat_words = pat.split()
    if not pat_words:
        return False
    if len(pat_words) == 1:
        return pat_words[0] in words
    return f" {pat} " in f" {prompt_norm} "


def _match_prompt_triggers(said: str, triggers: Any, bundle: Bundle) -> set[str]:
    if not said or not isinstance(triggers, Mapping):
        return set()
    # Normalize punctuation to spaces for clean word-boundary matching.
    chars = [ch.lower() if (ch.isalnum() or ch.isspace() or ch == "'") else " " for ch in said]
    norm = " ".join("".join(chars).split())
    if not norm:
        return set()
    words = norm.split()
    matched: set[str] = set()
    for fact_name, patterns in triggers.items():
        if not isinstance(fact_name, str) or fact_name not in bundle.facts:
            continue
        if not isinstance(patterns, list):
            continue
        for pat in patterns:
            if isinstance(pat, str) and _match_phrase(norm, words, pat):
                matched.add(fact_name)
                break
    return matched


def _delegation_brief(call: Any) -> str | None:
    """Extract normalized delegation brief text from a DELEGATE tool call."""
    if getattr(call, "kind", None) is not ToolKind.DELEGATE:
        return None
    args = getattr(call, "arguments", None)
    if not isinstance(args, Mapping):
        return None
    for key in ("prompt", "Prompt", "brief", "instructions"):
        val = args.get(key)
        if isinstance(val, str) and val.strip():
            return val
    return None


def _check_delegation_brief(brief: str, bundle: Bundle) -> str | None:
    """Return a problem description when the brief lacks a valid selection line."""
    for line in brief.splitlines():
        stripped = line.strip()
        if stripped.lower().startswith("handbook:"):
            _, _, rest = stripped.partition(":")
            parts = [p.strip() for p in rest.split(";") if p.strip()]
            kv: dict[str, str] = {}
            for p in parts:
                if "=" in p:
                    k, _, v = p.partition("=")
                    kv[k.strip().lower()] = v.strip()
            if "facets" not in kv and "stacks" not in kv:
                return "its selection line must include facets=<...> and/or stacks=<...>"
            for kind, raw_list in (
                ("facet", kv.get("facets", "")),
                ("stack", kv.get("stacks", "")),
            ):
                for item in raw_list.split(","):
                    name = item.strip()
                    if not name or name.lower() == "none":
                        continue
                    if bundle.tag(kind, name) is None:
                        return f"its selection line names unknown {kind} {name!r}"
            return None
    return "its brief is missing a `Handbook: facets=<...>; stacks=<...>` selection line"


def _scan_private_ids(cwd: str, bundle: Bundle) -> list[str]:
    """Scan added lines in git working tree and unpushed commit messages for rule IDs."""
    import re
    import subprocess

    if not cwd or not os.path.isdir(cwd):
        return []
    rule_ids = [
        str(u["id"])
        for g in bundle.groups
        if g.get("family") == "rules"
        for u in g.get("units") or []
        if isinstance(u.get("id"), str) and re.match(r"^[A-Z]{2,5}-\d{2,}$", str(u["id"]))
    ]
    if not rule_ids:
        return []
    pattern = re.compile(r"\b(" + "|".join(re.escape(rid) for rid in rule_ids) + r")\b")
    hits: list[str] = []

    def _run_git(args: list[str]) -> str:
        import shutil

        git_bin = shutil.which("git")
        if not git_bin:
            return ""
        try:
            proc = subprocess.run(  # noqa: S603
                [git_bin, *args],
                cwd=cwd,
                capture_output=True,
                text=True,
                timeout=3.0,
                check=False,
            )
            return proc.stdout if proc.returncode == 0 else ""
        except (OSError, subprocess.TimeoutExpired):
            return ""

    diff_text = _run_git(["diff", "--unified=0", "HEAD"])
    cur_file = ""
    for line in diff_text.splitlines():
        if line.startswith("+++ b/"):
            cur_file = line[6:]
        elif line.startswith("+") and not line.startswith("+++"):
            found = pattern.findall(line[1:])
            for rid in found:
                entry = f"  {cur_file}: {rid}" if cur_file else f"  diff: {rid}"
                if entry not in hits:
                    hits.append(entry)

    commit_text = _run_git(["log", "--format=%h %s%n%b", "@{u}..HEAD"])
    if commit_text:
        for rid in sorted(set(pattern.findall(commit_text))):
            hits.append(f"  unpushed commit message: {rid}")
    return hits[:20]


def _tags_from_routing(
    routing: Mapping[str, Any] | None,
    bundle: Bundle,
    events: Sequence[Event],
    *,
    cwd_fallback: str = "",
    carried: AbstractSet[str] = frozenset(),
) -> tuple[set[str], set[str], dict[str, str]]:
    """Derive ``(add_tags, facts, given)`` strictly from release data (pure data)."""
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
                    declared_regs = _read_marker_registers(event.cwd, str(marker), bundle)
                    if declared_regs:
                        add_tags.update(declared_regs)
                    else:
                        for raw_tag in tags or []:
                            if isinstance(raw_tag, str) and raw_tag in bundle.tags:
                                add_tags.add(raw_tag)
            if matched_markers and "how" in bundle.given and "how" not in given:
                given["how"] = f"{', '.join(matched_markers)} in {event.cwd}"
        if event.kind is EventKind.PROMPTED and event.said:
            facts.update(_match_prompt_triggers(event.said, routing.get("prompt_triggers"), bundle))
        if event.kind is EventKind.CALL_ASKED and routing.get("require_delegation_brief"):
            if bundle.facets and "brief_refused" in bundle.facts:
                for call in event.calls:
                    brief = _delegation_brief(call)
                    if brief is None:
                        continue
                    problem = _check_delegation_brief(brief, bundle)
                    if problem is not None:
                        facts.add("brief_refused")
                        if "problem" in bundle.given:
                            given["problem"] = problem
                        break
        if event.calls:
            present = carried | add_tags
            path_entries = _eligible_glob_entries(routing.get("path_globs"), bundle, present)
            edit_entries = _eligible_glob_entries(routing.get("edit_globs"), bundle, present)
            if not path_entries and not edit_entries:
                continue
            all_seen: set[str] = set()
            all_pairs: list[tuple[str, str]] = []
            written_seen: set[str] = set()
            written_pairs: list[tuple[str, str]] = []
            for call in event.calls:
                touched = call.files
                for f in touched.files:
                    norm = f.path.replace("\\", "/")
                    if norm not in all_seen:
                        all_seen.add(norm)
                        pair = (norm, norm.rsplit("/", 1)[-1])
                        all_pairs.append(pair)
                        if f.written and norm not in written_seen:
                            written_seen.add(norm)
                            written_pairs.append(pair)
                    elif f.written and norm not in written_seen:
                        written_seen.add(norm)
                        written_pairs.append((norm, norm.rsplit("/", 1)[-1]))
            for entries, pairs in ((path_entries, all_pairs), (edit_entries, written_pairs)):
                _match_entries_against_pairs(entries, pairs, carried=carried, add_tags=add_tags)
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


_TRUNCATE_SUFFIX = "\n\n[truncated to host limit; run `mycelium methods rules`]"


def _limit_for(host: DeliveringHost, kind: OutputKind) -> Limit | None:
    rule = host.delivery.outputs.get(kind)
    if rule is None:
        return None
    return rule.limit


def _clamp_to_limit(text: str, limit: Limit, suffix: str = _TRUNCATE_SUFFIX) -> str:
    """Return ``text`` clamped so ``limit.holds(result)`` is guaranteed."""
    if limit.holds(text):
        return text
    if not limit.holds(suffix):
        lo, hi = 0, len(text)
        while lo < hi:
            mid = (lo + hi + 1) // 2
            if limit.holds(text[:mid]):
                lo = mid
            else:
                hi = mid - 1
        return text[:lo]
    lo, hi = 0, len(text)
    while lo < hi:
        mid = (lo + hi + 1) // 2
        if limit.holds(text[:mid].rstrip() + suffix):
            lo = mid
        else:
            hi = mid - 1
    return text[:lo].rstrip() + suffix


def _make_run_id() -> str:
    return f"{os.getpid()}-{time.monotonic_ns()}"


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
        merged: dict[OutputKind, list[str]] = {}
        has_bundle_content: set[OutputKind] = set()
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

            # Seed notices BEFORE calling step() so room accounts for them.
            notice_block = "\n\n".join(n for n in notices if n.strip())
            notice_target = _context_output_kind(primary)
            if notice_block and notice_target is not None:
                notice_limit = _limit_for(host, notice_target)
                if notice_limit is not None:
                    cap = (
                        min(notice_limit.amount, max(200, notice_limit.amount // 4))
                        if bundle is not None
                        else notice_limit.amount
                    )
                    if notice_limit.size(notice_block) > cap:
                        cap_limit = Limit(
                            cap,
                            notice_limit.unit,
                            notice_limit.counted_on,
                            notice_limit.over,
                        )
                        notice_block = _clamp_to_limit(notice_block, cap_limit)
                    if not notice_limit.holds(notice_block):
                        notice_block = _clamp_to_limit(notice_block, notice_limit)
                merged[notice_target] = [notice_block]

            # Track multi-copy SessionStart / SubagentStart batches so sibling
            # processes (--deliver 2..N) emit remaining parts instead of
            # restarting `anew` and duplicating part 1.
            skip_bundle_eval = False
            is_multicopy_start = (
                primary.kind is EventKind.STARTED and copy is not None and copy >= 1
            )
            start_batch_remaining: list[dict[str, Any]] = []
            if primary.kind is not EventKind.STARTED:
                ledger["start_batch"] = None
            elif is_multicopy_start and bundle is not None:
                batch = ledger.get("start_batch")
                served = batch.get("served_copies") if isinstance(batch, dict) else None
                if (
                    isinstance(batch, dict)
                    and isinstance(served, list)
                    and copy not in served
                    and batch.get("release_sha256") == release_sha
                ):
                    served.append(copy)
                    remaining = batch.get("remaining")
                    if isinstance(remaining, list) and remaining:
                        item = remaining.pop(0)
                        if isinstance(item, dict):
                            item_kind = _output_kind_of(str(item.get("output") or ""))
                            item_text = str(item.get("text") or "")
                            item_pending = item.get("pending")
                            if item_kind is not None and item_kind in primary.carries and item_text:
                                item_limit = _limit_for(host, item_kind)
                                if item_limit is not None:
                                    cand = "\n\n".join([*merged.get(item_kind, []), item_text])
                                    if not item_limit.holds(cand):
                                        if not merged.get(item_kind):
                                            item_text = _clamp_to_limit(item_text, item_limit)
                                        else:
                                            item_text = ""
                                if item_text:
                                    merged.setdefault(item_kind, []).append(item_text)
                                    has_bundle_content.add(item_kind)
                                    if isinstance(item_pending, dict):
                                        pending_items.append(item_pending)
                    skip_bundle_eval = True

            record = ledger_mod.record_of(ledger)
            if bundle is not None and not skip_bundle_eval:
                if ledger.get("release_sha256") != release_sha:
                    rebase(bundle, record)
                    ledger["release_sha256"] = release_sha

                eval_events = (*recovered_calls, *events)
                all_tags_added: set[str] = set()
                for ev in eval_events:
                    add_tags, facts, given = _tags_from_routing(
                        routing, bundle, (ev,), carried=record.carries
                    )
                    # Deduplicate prompt reminders per prompt hash (prevents AGY re-fire dupes).
                    if ev.kind is EventKind.PROMPTED and ev.said and facts:
                        ph = digest(ev.said)
                        if ledger.get("last_prompt_digest") == ph:
                            facts -= set((routing or {}).get("prompt_triggers", {}).keys())
                        else:
                            ledger["last_prompt_digest"] = ph
                    # Optional private_ids pre-stop guard: fires AT MOST ONCE per ending.
                    if (
                        ev.kind is EventKind.ENDING
                        and routing
                        and routing.get("private_ids")
                        and "rule_id_found" in bundle.facts
                    ):
                        if not ledger.get("ending_id_warned"):
                            hits = _scan_private_ids(ev.cwd, bundle)
                            if hits:
                                facts.add("rule_id_found")
                                if "listing" in bundle.given:
                                    given["listing"] = "\n".join(hits)
                                ledger["ending_id_warned"] = True
                        else:
                            ledger["ending_id_warned"] = False
                    elif ev.kind is EventKind.PROMPTED:
                        ledger["ending_id_warned"] = False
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
                    room_limit = _limit_for(host, room_kind)
                    size_fn: Callable[[str], int] = (
                        room_limit.size if room_limit is not None else len
                    )
                    existing_parts = merged.get(room_kind) or []
                    used_size = (
                        size_fn("\n\n".join(existing_parts) + "\n\n") if existing_parts else 0
                    )
                    effective_room = (
                        max(1, room_limit.amount - used_size) if room_limit is not None else None
                    )
                    strings = (
                        max(1, host.delivery.copies(reader))
                        if ev.kind is EventKind.STARTED and is_multicopy_start
                        else 1
                    )
                    try:
                        said_list: list[Said] = step(
                            bundle,
                            record,
                            event=ev.kind.value,
                            add=add_tags,
                            facts=facts,
                            given=given,
                            size=size_fn,
                            room=effective_room,
                            strings=strings,
                        )
                    except (Refused, BundleError) as exc:
                        store.record_health_fault("evaluator_refused", str(exc))
                        continue
                    for said in said_list:
                        out_kind = _output_kind_of(said.output)
                        if out_kind is None:
                            continue
                        if out_kind not in ev.carries:
                            # Event cannot carry this output now; keep units owed.
                            give_back(record, said)
                            continue
                        serialized = ledger_mod.serialize_pending(
                            said,
                            digest=digest(said.text),
                            event_kind=ev.kind.value,
                            tags=record.carries | all_tags_added,
                        )
                        if is_multicopy_start and out_kind in has_bundle_content:
                            start_batch_remaining.append(
                                {
                                    "output": out_kind.value,
                                    "text": said.text,
                                    "pending": serialized,
                                }
                            )
                            continue
                        out_limit = _limit_for(host, out_kind)
                        out_text = said.text
                        if out_limit is not None:
                            cand_parts = [*merged.get(out_kind, []), out_text]
                            if not out_limit.holds("\n\n".join(cand_parts)):
                                if (out_kind in has_bundle_content or used_size > 0) and said.units:
                                    give_back(record, said)
                                    continue
                                if out_kind in has_bundle_content or used_size > 0:
                                    continue
                                out_text = _clamp_to_limit(out_text, out_limit)
                        merged.setdefault(out_kind, []).append(out_text)
                        has_bundle_content.add(out_kind)
                        pending_items.append(serialized)
                if is_multicopy_start:
                    ledger["start_batch"] = {
                        "release_sha256": release_sha,
                        "served_copies": [copy],
                        "remaining": start_batch_remaining,
                    }

            # Final hard guarantee: every emitted output satisfies the host limit.
            final_outputs: list[Output] = []
            for kind, parts in merged.items():
                joined = "\n\n".join(parts)
                limit = _limit_for(host, kind)
                if limit is not None and not limit.holds(joined):
                    joined = _clamp_to_limit(joined, limit)
                if joined.strip():
                    final_outputs.append(Output(kind, joined))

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
