"""Server-side always-on context budget and duplicate-sentence checks (task 7d00549c).

Evaluates submitted schema-4 ``bundle.json`` bytes using the shared stdlib-only
:mod:`agent_harness_adapters.evaluator`. Never parses any private handbook
grammar and never trusts client-supplied size metrics.
"""

from __future__ import annotations

import json
import re
import uuid
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from pydantic import BaseModel
from sqlalchemy.ext.asyncio import AsyncSession

from agent_harness_adapters.evaluator import Bundle, BundleError, Record, Refused, step
from mycelium_core.config import get_settings
from mycelium_core.errors import ForbiddenError, UnprocessableError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.user import User
from mycelium_core.services import audit
from mycelium_core.services import caller as caller_svc

#: Prefix for a synthetic placeholder string supplied to ``bundle.given`` keys.
_GIVEN_PLACEHOLDER: Final[str] = "x"
#: Minimum normalized sentence length / word count to flag as a normative duplicate.
_MIN_SENTENCE_CHARS: Final[int] = 12
_MIN_SENTENCE_WORDS: Final[int] = 3

_MD_UNIT_PREFIX_RE = re.compile(r"^\s*[-*]\s+\*\*[^*]+\*\*\s+(?:`[^`]*`\s+)?")
_MD_BULLET_RE = re.compile(r"^\s*[-*]\s+")
_SENTENCE_SPLIT_RE = re.compile(r"(?<=[.!?])\s+")
_WS_RE = re.compile(r"\s+")
_TRAILING_PUNCT_RE = re.compile(r"[.;:!?]+$")


def normalize_sentence(text: str) -> str:
    """Deterministically normalize a prose sentence for duplicate detection."""
    cleaned = _MD_UNIT_PREFIX_RE.sub("", text.strip())
    cleaned = _MD_BULLET_RE.sub("", cleaned)
    cleaned = cleaned.replace("`", "").replace("**", "").replace("*", "")
    cleaned = _WS_RE.sub(" ", cleaned).strip().lower()
    cleaned = _TRAILING_PUNCT_RE.sub("", cleaned).strip()
    return cleaned


def _prose_blocks(text: str) -> list[str]:
    """Unwrap hard-wrapped prose paragraphs while keeping structural breaks apart."""
    blocks: list[str] = []
    para: list[str] = []
    in_fence = False

    def flush() -> None:
        if para:
            blocks.append(" ".join(para))
            para.clear()

    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("```", "~~~")):
            flush()
            in_fence = not in_fence
            continue
        if in_fence:
            continue
        if not stripped:
            flush()
            continue
        if stripped.startswith("#") or _MD_BULLET_RE.match(stripped):
            flush()
            blocks.append(stripped)
            continue
        para.append(stripped)
    flush()
    return blocks


#: Short generic lead-in labels that carry no normative content on their own.
_NON_NORMATIVE_SENTENCES: Final[frozenset[str]] = frozenset(
    {
        "the binding for the rule",
    }
)


def extract_sentences(text: str) -> list[str]:
    """Extract deduplicated non-trivial normalized sentences from prose text."""
    seen: list[str] = []
    seen_set: set[str] = set()
    for block in _prose_blocks(text):
        for piece in _SENTENCE_SPLIT_RE.split(block):
            norm = normalize_sentence(piece)
            if norm.startswith(("n/a", "not applicable")) or norm in _NON_NORMATIVE_SENTENCES:
                continue
            if (
                len(norm) >= _MIN_SENTENCE_CHARS
                and len(norm.split()) >= _MIN_SENTENCE_WORDS
                and norm not in seen_set
            ):
                seen_set.add(norm)
                seen.append(norm)
    return seen


def _exclusive_pairs(raw_data: Mapping[str, Any]) -> frozenset[frozenset[str]]:
    raw = raw_data.get("mutually_exclusive")
    pairs: set[frozenset[str]] = set()
    if isinstance(raw, list):
        for item in raw:
            if isinstance(item, list) and len(item) == 2:
                a, b = str(item[0]), str(item[1])
                if a and b and a != b:
                    pairs.add(frozenset((a, b)))
    return frozenset(pairs)


def _is_consistent(tags: frozenset[str], exclusive: frozenset[frozenset[str]]) -> bool:
    for pair in exclusive:
        if pair.issubset(tags):
            return False
    return True


def _needs_satisfied(tag: Mapping[str, Any], tags: frozenset[str]) -> bool:
    needs = tag.get("needs_one_of") or []
    return not needs or not tags.isdisjoint(needs)


def _alternative_satisfiable(
    alt: Sequence[str], bundle: Bundle, exclusive: frozenset[frozenset[str]]
) -> bool:
    tags = frozenset(t for t in alt if t in bundle.tags)
    if not _is_consistent(tags, exclusive):
        return False
    for tid in tags:
        needs = bundle.tags[tid].get("needs_one_of") or []
        if needs and not any(
            _is_consistent(tags | frozenset((req,)), exclusive)
            for req in needs
            if req in bundle.tags
        ):
            return False
    return True


def are_codeliverable(
    unit_a: Mapping[str, Any],
    unit_b: Mapping[str, Any],
    bundle: Bundle,
    exclusive: frozenset[frozenset[str]],
) -> bool:
    """True when there exists a valid tag set selecting both units together."""
    when_a = unit_a.get("when") or []
    when_b = unit_b.get("when") or []
    for alt_a in when_a:
        for alt_b in when_b:
            merged = frozenset(t for t in (*alt_a, *alt_b) if t in bundle.tags)
            if not _is_consistent(merged, exclusive):
                continue
            if not all(
                _needs_satisfied(bundle.tags[t], merged)
                or any(
                    _is_consistent(merged | frozenset((r,)), exclusive)
                    for r in (bundle.tags[t].get("needs_one_of") or [])
                    if r in bundle.tags
                )
                for t in merged
            ):
                continue
            return True
    return False


def _register_bases(
    bundle: Bundle,
    exclusive: frozenset[frozenset[str]],
    *,
    max_combinations: int,
) -> list[frozenset[str]]:
    """Enumerate consistent register subsets up to ``max_combinations``."""
    registers = [tid for tid, t in bundle.tags.items() if t["kind"] == "register"]
    bases: list[frozenset[str]] = [frozenset()]
    for reg in registers:
        added: list[frozenset[str]] = []
        for existing in bases:
            cand = existing | frozenset((reg,))
            if _is_consistent(cand, exclusive):
                added.append(cand)
        bases.extend(added)
        if len(bases) > max_combinations:
            raise UnprocessableError(
                MessageCode.METHODS_COMBINATIONS_UNBOUNDED,
                count=len(bases),
                limit=max_combinations,
            )
    non_empty = [s for s in bases if s]
    return non_empty or [frozenset()]


def reachable_tag_sets(
    bundle: Bundle,
    exclusive: frozenset[frozenset[str]],
    *,
    max_combinations: int,
) -> list[frozenset[str]]:
    """Enumerate realistic reachable tag sets without 2^N blowup on free extras.

    Register subsets and mutually-exclusive extras branch up to
    ``max_combinations``; non-exclusive facets and stacks are evaluated per
    single extra and per consistent ``(stack, facet)`` trigger pair (the most
    a single file touch can activate at once).
    """
    bases = _register_bases(bundle, exclusive, max_combinations=max_combinations)
    exclusive_tags = {tid for pair in exclusive for tid in pair}
    extras = [tid for tid, t in bundle.tags.items() if t["kind"] != "register"]
    excl_extras = [tid for tid in extras if tid in exclusive_tags]
    free_stacks = [
        tid for tid in extras if tid not in exclusive_tags and bundle.tags[tid]["kind"] == "stack"
    ]
    free_facets = [
        tid for tid in extras if tid not in exclusive_tags and bundle.tags[tid]["kind"] != "stack"
    ]

    # Branch only on mutually-exclusive extras (rare, enforces max_combinations).
    current: list[frozenset[str]] = list(bases)
    for tid in excl_extras:
        tag = bundle.tags[tid]
        next_sets: list[frozenset[str]] = []
        for existing in current:
            next_sets.append(existing)
            if _needs_satisfied(tag, existing):
                cand = existing | frozenset((tid,))
                if _is_consistent(cand, exclusive):
                    next_sets.append(cand)
            if len(next_sets) > max_combinations:
                raise UnprocessableError(
                    MessageCode.METHODS_COMBINATIONS_UNBOUNDED,
                    count=len(next_sets),
                    limit=max_combinations,
                )
        current = next_sets

    seen: set[frozenset[str]] = set(current)
    out: list[frozenset[str]] = list(current)

    def _add(cand: frozenset[str]) -> None:
        if cand and cand not in seen and _is_consistent(cand, exclusive):
            seen.add(cand)
            out.append(cand)

    for base in current:
        admitted_stacks = [s for s in free_stacks if _needs_satisfied(bundle.tags[s], base)]
        admitted_facets = [f for f in free_facets if _needs_satisfied(bundle.tags[f], base)]
        for s in admitted_stacks:
            _add(base | frozenset((s,)))
        for f in admitted_facets:
            _add(base | frozenset((f,)))
        for s in admitted_stacks:
            for f in admitted_facets:
                _add(base | frozenset((s, f)))

    non_empty = [s for s in out if s]
    return non_empty or [frozenset()]


class EventMeasureOut(BaseModel):
    event: str
    max_chars: int
    tags: list[str]
    unit_ids: list[str]


class DuplicateFindingOut(BaseModel):
    event: str
    source_a: str
    source_b: str
    sentence: str


class BundleMeasurementOut(BaseModel):
    server_startup_chars: int
    startup_methods_chars: int
    startup_total_chars: int
    startup_worst_tags: list[str]
    startup_unit_ids: list[str]
    worst_event: EventMeasureOut
    per_event: list[EventMeasureOut]
    combinations_checked: int
    duplicates: list[DuplicateFindingOut]


class ContextBudgetDiffOut(BaseModel):
    startup_ceiling_chars: int
    event_ceiling_chars: int
    server_startup_chars: int
    baseline: BundleMeasurementOut | None
    candidate: BundleMeasurementOut
    startup_delta_chars: int
    worst_event_delta_chars: int
    exceeds_ceiling: bool


@dataclass(frozen=True, slots=True)
class PersonBudget:
    startup_ceiling_chars: int
    event_ceiling_chars: int
    server_startup_text: str
    user_startup_override: str | None


def find_duplicates(
    bundle: Bundle,
    exclusive: frozenset[frozenset[str]],
    server_startup_text: str,
) -> list[DuplicateFindingOut]:
    """Detect co-deliverable normalized duplicate sentences across units and startup text."""
    findings: list[DuplicateFindingOut] = []
    seen_keys: set[tuple[str, str, str, str]] = set()

    startup_sentences = set(extract_sentences(server_startup_text))
    unit_list = list(bundle.units.values())
    unit_sentences: dict[str, list[str]] = {
        str(u["id"]): extract_sentences(str(u.get("text") or "")) for u in unit_list
    }

    if startup_sentences:
        for unit in unit_list:
            uid = str(unit["id"])
            if "started" not in (unit.get("on") or []):
                continue
            if not any(
                _alternative_satisfiable(alt, bundle, exclusive) for alt in (unit.get("when") or [])
            ):
                continue
            for norm in unit_sentences[uid]:
                if norm in startup_sentences:
                    key = ("started", "server_startup_text", uid, norm)
                    if key not in seen_keys:
                        seen_keys.add(key)
                        findings.append(
                            DuplicateFindingOut(
                                event="started",
                                source_a="server_startup_text",
                                source_b=uid,
                                sentence=norm,
                            )
                        )

    unit_group_kind: dict[str, tuple[str, str]] = {}
    for group in bundle.groups:
        gid = str(group.get("id") or "")
        kind = "stack" if gid.startswith("stack:") else "other"
        for u in group.get("units") or []:
            unit_group_kind[str(u["id"])] = (kind, gid)

    for idx, u_a in enumerate(unit_list):
        id_a = str(u_a["id"])
        on_a = set(u_a.get("on") or [])
        sents_a = set(unit_sentences[id_a])
        if not sents_a:
            continue
        kind_a, gid_a = unit_group_kind.get(id_a, ("other", ""))
        for u_b in unit_list[idx + 1 :]:
            id_b = str(u_b["id"])
            kind_b, gid_b = unit_group_kind.get(id_b, ("other", ""))
            # Distinct language stack notes naturally share framing sentences
            # (e.g. explaining how a rule carries over from a reference tool).
            if kind_a == "stack" and kind_b == "stack" and gid_a != gid_b:
                continue
            shared_events = sorted(on_a & set(u_b.get("on") or []))
            if not shared_events:
                continue
            overlap = [s for s in unit_sentences[id_b] if s in sents_a]
            if not overlap:
                continue
            if not are_codeliverable(u_a, u_b, bundle, exclusive):
                continue
            ev = shared_events[0]
            for norm in overlap:
                key = (ev, id_a, id_b, norm)
                if key not in seen_keys:
                    seen_keys.add(key)
                    findings.append(
                        DuplicateFindingOut(
                            event=ev,
                            source_a=id_a,
                            source_b=id_b,
                            sentence=norm,
                        )
                    )
    return findings


def _event_facts(bundle: Bundle, event_name: str) -> tuple[str, ...]:
    if event_name == "started":
        wanted = ("session", "startup")
        return tuple(f for f in wanted if f in bundle.facts or f in bundle.restarts)
    return ()


def _default_given(bundle: Bundle) -> dict[str, str]:
    return {name: _GIVEN_PLACEHOLDER for name in bundle.given}


def _started_bases(
    bundle: Bundle,
    exclusive: frozenset[frozenset[str]],
    *,
    max_combinations: int,
) -> list[frozenset[str]]:
    """Consistent register-only subsets for measuring session startup."""
    return _register_bases(bundle, exclusive, max_combinations=max_combinations)


def _eval_event(
    bundle: Bundle,
    event_name: str,
    bases: Sequence[frozenset[str]],
    tag_sets: Sequence[frozenset[str]],
    given: Mapping[str, str],
) -> EventMeasureOut:
    best_chars = -1
    best_tags: list[str] = []
    best_units: list[str] = []
    facts = _event_facts(bundle, event_name)
    if event_name == "started":
        for tag_set in bases:
            try:
                said = step(
                    bundle,
                    Record(),
                    event=event_name,
                    add=tag_set,
                    facts=facts,
                    given=given,
                    room=None,
                    strings=1,
                )
            except Refused:
                continue
            chars = sum(len(s.text) for s in said)
            units = sorted({uid for s in said for uid in s.units})
            if chars > best_chars:
                best_chars = chars
                best_tags = sorted(tag_set)
                best_units = units
    else:
        has_started = "started" in bundle.events
        started_facts = _event_facts(bundle, "started") if has_started else ()
        # `calls_settled` and `asked` are mid-session delta events following a
        # session start; measuring them from an empty Record would double-count
        # the startup band on top of the selected delta.
        if not (has_started and event_name in ("calls_settled", "asked")):
            for tag_set in tag_sets:
                # Measure directly from fresh Record (e.g. `asked` or events without prior start).
                try:
                    said = step(
                        bundle,
                        Record(),
                        event=event_name,
                        add=tag_set,
                        facts=facts,
                        given=given,
                        room=None,
                        strings=1,
                    )
                except Refused:
                    said = []
                chars = sum(len(s.text) for s in said)
                units = sorted({uid for s in said for uid in s.units})
                if chars > best_chars:
                    best_chars = chars
                    best_tags = sorted(tag_set)
                    best_units = units

        if has_started:
            for base in bases:
                for tag_set in tag_sets:
                    if not base.issubset(tag_set):
                        continue
                    extra = tag_set - base
                    if not extra or any(bundle.tags[t]["kind"] == "register" for t in extra):
                        continue
                    rec = Record()
                    try:
                        step(
                            bundle,
                            rec,
                            event="started",
                            add=base,
                            facts=started_facts,
                            given=given,
                            room=None,
                            strings=1,
                        )
                        said = step(
                            bundle,
                            rec,
                            event=event_name,
                            add=extra,
                            facts=facts,
                            given=given,
                            room=None,
                            strings=1,
                        )
                    except Refused:
                        continue
                    chars = sum(len(s.text) for s in said)
                    units = sorted({uid for s in said for uid in s.units})
                    if chars > best_chars:
                        best_chars = chars
                        best_tags = sorted(tag_set)
                        best_units = units
    return EventMeasureOut(
        event=event_name,
        max_chars=max(0, best_chars),
        tags=best_tags,
        unit_ids=best_units,
    )


def measure_bundle(
    bundle_bytes: bytes,
    *,
    server_startup_text: str = "",
    max_combinations: int | None = None,
) -> BundleMeasurementOut:
    """Measure startup context, worst-case per-event trigger size, and duplicates."""
    limit = (
        get_settings().methods_max_selector_combinations
        if max_combinations is None
        else max_combinations
    )
    try:
        raw_data = json.loads(bundle_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID,
            path="bundle.json",
            field="json",
            reason=str(exc),
        ) from exc
    if not isinstance(raw_data, Mapping):
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID,
            path="bundle.json",
            field="root",
            reason="expected a JSON object",
        )
    try:
        bundle = Bundle(raw_data)
    except BundleError as exc:
        raise UnprocessableError(
            MessageCode.METHODS_FILE_INVALID,
            path="bundle.json",
            field="schema",
            reason=str(exc),
        ) from exc

    exclusive = _exclusive_pairs(raw_data)
    bases = _started_bases(bundle, exclusive, max_combinations=limit)
    tag_sets = reachable_tag_sets(bundle, exclusive, max_combinations=limit)
    given = _default_given(bundle)

    per_event: list[EventMeasureOut] = []
    startup_measure = EventMeasureOut(event="started", max_chars=0, tags=[], unit_ids=[])
    for event_name in sorted(bundle.events):
        measure = _eval_event(bundle, event_name, bases, tag_sets, given)
        per_event.append(measure)
        if event_name == "started":
            startup_measure = measure

    worst_event = max(
        per_event,
        key=lambda m: (m.max_chars, m.event),
        default=EventMeasureOut(event="started", max_chars=0, tags=[], unit_ids=[]),
    )
    server_chars = len(server_startup_text)
    duplicates = find_duplicates(bundle, exclusive, server_startup_text)
    return BundleMeasurementOut(
        server_startup_chars=server_chars,
        startup_methods_chars=startup_measure.max_chars,
        startup_total_chars=server_chars + startup_measure.max_chars,
        startup_worst_tags=startup_measure.tags,
        startup_unit_ids=startup_measure.unit_ids,
        worst_event=worst_event,
        per_event=per_event,
        combinations_checked=len(tag_sets),
        duplicates=duplicates,
    )


def validate_bundle_budget(
    bundle_bytes: bytes,
    *,
    server_startup_text: str,
    startup_ceiling_chars: int,
    event_ceiling_chars: int,
    max_combinations: int | None = None,
) -> BundleMeasurementOut:
    """Measure and refuse any duplicate sentence or ceiling violation."""
    measured = measure_bundle(
        bundle_bytes,
        server_startup_text=server_startup_text,
        max_combinations=max_combinations,
    )
    if measured.duplicates:
        dup = measured.duplicates[0]
        raise UnprocessableError(
            MessageCode.METHODS_DUPLICATE_SENTENCE,
            event=dup.event,
            source_a=dup.source_a,
            source_b=dup.source_b,
            sentence=dup.sentence,
        )
    if measured.startup_total_chars > startup_ceiling_chars:
        trigger = ", ".join(measured.startup_worst_tags) or "none"
        raise UnprocessableError(
            MessageCode.METHODS_CONTEXT_CEILING_EXCEEDED,
            scope="startup",
            total_chars=measured.startup_total_chars,
            ceiling_chars=startup_ceiling_chars,
            trigger=trigger,
        )
    for ev in measured.per_event:
        if ev.max_chars > event_ceiling_chars:
            trigger = ", ".join(ev.tags) or "none"
            raise UnprocessableError(
                MessageCode.METHODS_CONTEXT_CEILING_EXCEEDED,
                scope=ev.event,
                total_chars=ev.max_chars,
                ceiling_chars=event_ceiling_chars,
                trigger=trigger,
            )
    return measured


def combined_server_startup_text(user_override: str | None) -> str:
    base = get_settings().methods_server_startup_text.strip()
    extra = (user_override or "").strip()
    return "\n\n".join(part for part in (base, extra) if part)


async def effective_budget(session: AsyncSession, person_id: uuid.UUID) -> PersonBudget:
    settings = get_settings()
    user = await session.get(User, person_id)
    startup_ceil = (
        user.methods_startup_ceiling_chars
        if user is not None and user.methods_startup_ceiling_chars is not None
        else settings.methods_startup_ceiling_chars
    )
    event_ceil = (
        user.methods_event_ceiling_chars
        if user is not None and user.methods_event_ceiling_chars is not None
        else settings.methods_event_ceiling_chars
    )
    override = user.methods_startup_text_override if user is not None else None
    return PersonBudget(
        startup_ceiling_chars=startup_ceil,
        event_ceiling_chars=event_ceil,
        server_startup_text=combined_server_startup_text(override),
        user_startup_override=override,
    )


async def validate_release_bytes(
    session: AsyncSession,
    *,
    person_id: uuid.UUID,
    bundle_bytes: bytes,
) -> BundleMeasurementOut:
    budget = await effective_budget(session, person_id)
    return validate_bundle_budget(
        bundle_bytes,
        server_startup_text=budget.server_startup_text,
        startup_ceiling_chars=budget.startup_ceiling_chars,
        event_ceiling_chars=budget.event_ceiling_chars,
    )


async def update_budget(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    startup_ceiling_chars: int,
    event_ceiling_chars: int,
) -> User:
    """Update the person's context ceilings (human-only; never callable by agents)."""
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    user = await session.get(User, actor_id)
    if user is None:
        raise UnprocessableError(MessageCode.METHODS_NO_PERSON)
    user.methods_startup_ceiling_chars = startup_ceiling_chars
    user.methods_event_ceiling_chars = event_ceiling_chars
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="methods_budget",
        entity_id=actor_id,
        action="updated",
        diff={
            "startup_ceiling_chars": startup_ceiling_chars,
            "event_ceiling_chars": event_ceiling_chars,
        },
    )
    return user


async def update_startup_text(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    startup_text: str | None,
    active_bundle_bytes: bytes | None,
) -> User:
    """Update the person's ADR-0127 server startup text override (human-only).

    When an active schema-4 methods release exists, validates it against the
    proposed startup text BEFORE saving to prevent silent post-activation drift.
    """
    if not (await caller_svc.current(session)).is_person:
        raise ForbiddenError(MessageCode.AGENT_PERSON_ONLY)
    budget = await effective_budget(session, actor_id)
    proposed = combined_server_startup_text(startup_text)
    if active_bundle_bytes is not None:
        validate_bundle_budget(
            active_bundle_bytes,
            server_startup_text=proposed,
            startup_ceiling_chars=budget.startup_ceiling_chars,
            event_ceiling_chars=budget.event_ceiling_chars,
        )
    user = await session.get(User, actor_id)
    if user is None:
        raise UnprocessableError(MessageCode.METHODS_NO_PERSON)
    user.methods_startup_text_override = startup_text
    await session.flush()
    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="methods_startup_text",
        entity_id=actor_id,
        action="updated",
        diff={"chars": len(startup_text or "")},
    )
    return user


__all__ = [
    "BundleMeasurementOut",
    "ContextBudgetDiffOut",
    "DuplicateFindingOut",
    "EventMeasureOut",
    "PersonBudget",
    "are_codeliverable",
    "combined_server_startup_text",
    "effective_budget",
    "extract_sentences",
    "find_duplicates",
    "measure_bundle",
    "normalize_sentence",
    "reachable_tag_sets",
    "update_budget",
    "update_startup_text",
    "validate_bundle_budget",
    "validate_release_bytes",
]
