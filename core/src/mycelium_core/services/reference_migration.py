"""Rewriting the references written before ADR-0096 into the ``@`` form
(task 17013870).

Bodies written before ADR-0096 carry three older forms of a reference: a
code in backticks (``chip``), a code typed bare in prose (``bare``) and a
mention link (``[label](@note:<uuid>)``). This module decides, for one body,
which of them become ``@<code>`` and what the body is afterwards. It reads
nothing but the body and what the resolver answers, so the same decision is
made by the dry run a person reviews and by the write that follows it.

The rule (design note 140d5339, section 4):

* An occurrence is rewritten when it names exactly one entity, archived and
  binned included. What it names is what the projection recorded for it
  (``known``: the ``body_reference`` row of a note part or a task, which
  keeps the target an occurrence had when it was first projected, or the
  one a person chose for an ambiguous one); a body the projection does not
  cover is resolved now, on the projection's terms
  (:func:`body_references.resolve_reference`). An occurrence that is
  ambiguous and has no recorded target is listed for a person to decide.
  One that names nothing is not a reference and is left as it is: a commit
  hash, a colour, a number.
* What is read as a reference is decided by
  :func:`reference_extract.extract_legacy_references`: the projection's
  reading plus the retired forms, so code blocks, inline code that is not a
  code, link destinations and URLs are never touched.
* The code is kept as it was written when the ``@`` form of it names the
  same entity; otherwise the full id is written, which always does. A mention
  keeps its full id, and a mention of a tag keeps its type, which the ``@``
  form needs to name a tag.

Nothing is assumed about where an ``@`` reads as a reference: after the
rewrite the body is read again, and an occurrence that did not come back as
an ``@`` reference naming the same entity (an ``@`` after a dot or a slash,
inside a link label) is put back as it was and listed with its reason. The
body that comes out therefore names, occurrence by occurrence, what the body
that went in named. :attr:`BodyPlan.lost` is the check of that at the level
of the document: the entities the body named before and does not name after,
which is empty by construction and is asserted by the callers.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Awaitable, Callable, Mapping
from dataclasses import dataclass, field
from typing import Literal

from mycelium_core.services.md_anchor import normalise_line_endings
from mycelium_core.services.reference_extract import Reference, extract_legacy_references

LEGACY = ("chip", "bare", "mention")

# web/src/shared/prefix.ts AT_REF_SOURCE: a code the ``@`` form can carry.
_AT_CODE_RE = re.compile(
    r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}"
    r"|[0-9a-f]{8}(?:-[0-9a-f]{4}){0,3}",
    re.IGNORECASE,
)

Target = tuple[str, uuid.UUID]
"""``(kind, id)`` of an entity a reference names."""


@dataclass(frozen=True, slots=True)
class Resolved:
    """What one occurrence names, as the projection resolves it."""

    status: Literal["resolved", "ambiguous", "dangling"]
    target: Target | None


Resolver = Callable[[Reference], Awaitable[Resolved | None]]
"""Resolves a reference; ``None`` when the occurrence is not a reference."""

SkipReason = Literal["ambiguous", "context", "gone"]


@dataclass(frozen=True, slots=True)
class Edit:
    """One occurrence rewritten. Offsets are in the body as stored."""

    start: int
    end: int
    old: str
    new: str
    syntax: str
    target: Target


@dataclass(frozen=True, slots=True)
class Skip:
    """One occurrence that names something and was left as it was.

    ``ambiguous``: it names more than one entity and nobody chose.
    ``context``: its ``@`` form would not be read as a reference where it
    stands (after a dot or a slash, inside a link label).
    ``gone``: what it named, as the projection recorded it, no longer
    exists, not even archived or in the bin, so its ``@`` form would name
    nothing; as text it says what it always said."""

    start: int
    end: int
    old: str
    syntax: str
    reason: SkipReason


@dataclass(slots=True)
class BodyPlan:
    body: str
    new_body: str
    edits: list[Edit] = field(default_factory=list)
    skips: list[Skip] = field(default_factory=list)
    named_before: set[Target] = field(default_factory=set)
    named_after: set[Target] = field(default_factory=set)

    @property
    def changed(self) -> bool:
        return self.new_body != self.body

    @property
    def lost(self) -> set[Target]:
        return self.named_before - self.named_after


def _source_offsets(body: str) -> list[int]:
    """For each character of the LF-normalised body, its offset in ``body``
    (plus one trailing entry for the end). Line endings are the only
    difference: CRLF and CR become LF."""
    out: list[int] = []
    i = 0
    n = len(body)
    while i < n:
        out.append(i)
        if body[i] == "\r" and i + 1 < n and body[i + 1] == "\n":
            i += 2
        else:
            i += 1
    out.append(n)
    return out


def _at_ref(code: str) -> Reference:
    """An untyped ``@`` reference to ``code``, to ask what it would name."""
    return Reference(
        syntax="at", token=code, ordinal=0, mention_kind=None, start=0, end=0, anchor=None
    )


def _written_code(norm: str, ref: Reference) -> str:
    """The code as the writer typed it, case included."""
    text = norm[ref.start : ref.end]
    if ref.syntax == "chip":
        return text.strip("`").strip()
    if ref.syntax == "mention":
        return ref.token
    return text


async def _new_form(norm: str, ref: Reference, target: Target, resolve: Resolver) -> str:
    kind, ident = target
    if ref.syntax == "mention":
        return f"@tag:{ident}" if kind == "tag" else f"@{ident}"
    code = _written_code(norm, ref)
    if _AT_CODE_RE.fullmatch(code):
        res = await resolve(_at_ref(code.lower()))
        if res is not None and res.status == "resolved" and res.target == target:
            return f"@{code}"
    return f"@{ident}"


Known = Mapping[tuple[str, str, int], Target]
"""The target recorded for an occurrence ``(syntax, token, ordinal)``."""


async def _target(ref: Reference, resolve: Resolver, known: Known) -> tuple[Target | None, bool]:
    """What one occurrence names, and whether it is an ambiguous one nobody
    chose for."""
    pick = known.get((ref.syntax, ref.token, ref.ordinal))
    if pick is not None:
        return pick, False
    res = await resolve(ref)
    if res is None:
        return None, False
    if res.status == "resolved":
        return res.target, False
    return None, res.status == "ambiguous"


async def _named(norm: str, resolve: Resolver, known: Known) -> set[Target]:
    out: set[Target] = set()
    for ref in extract_legacy_references(norm):
        target, _ = await _target(ref, resolve, known)
        if target is not None:
            out.add(target)
    return out


async def plan_body(
    body: str | None,
    resolve: Resolver,
    *,
    known: Known | None = None,
) -> BodyPlan:
    """Decide how ``body`` is rewritten. ``known`` maps an occurrence
    ``(syntax, token, ordinal)`` to the target the projection recorded for
    it, a person's choice included."""
    body = body or ""
    picks = known or {}
    plan = BodyPlan(body=body, new_body=body)
    if not body:
        return plan
    norm = normalise_line_endings(body)
    src = _source_offsets(body)
    refs = extract_legacy_references(norm)
    plan.named_before = await _named(norm, resolve, picks)

    # Candidates: legacy occurrences that name one entity.
    wanted: list[tuple[Reference, Target, str]] = []
    for ref in refs:
        if ref.syntax not in LEGACY:
            continue
        target, ambiguous = await _target(ref, resolve, picks)
        if target is None:
            if ambiguous:
                plan.skips.append(
                    Skip(
                        src[ref.start],
                        src[ref.end],
                        norm[ref.start : ref.end],
                        ref.syntax,
                        "ambiguous",
                    )
                )
            continue
        wanted.append((ref, target, await _new_form(norm, ref, target, resolve)))

    # Rewrite, read back, and put back what did not come back as an ``@``
    # reference to the same entity. Each round drops at least one
    # occurrence or ends, so it terminates.
    while True:
        out: list[str] = []
        placed: list[tuple[int, int]] = []
        cur = 0
        length = 0
        for ref, _t, new in sorted(wanted, key=lambda w: w[0].start):
            out.append(norm[cur : ref.start])
            length += ref.start - cur
            out.append(new)
            placed.append((length, length + len(new)))
            length += len(new)
            cur = ref.end
        out.append(norm[cur:])
        candidate = "".join(out)
        at_spans = {
            (r.start, r.end): r for r in extract_legacy_references(candidate) if r.syntax == "at"
        }
        failed: dict[int, SkipReason] = {}
        ordered = sorted(wanted, key=lambda w: w[0].start)
        for i, ((_ref, target, _new), span) in enumerate(zip(ordered, placed, strict=True)):
            back = at_spans.get(span)
            if back is None:
                failed[i] = "context"
                continue
            res = await resolve(back)
            if res is not None and res.status == "resolved" and res.target == target:
                continue
            # Read as an ``@`` reference, and naming nothing: the target
            # recorded for the occurrence is not there any more.
            failed[i] = "gone" if res is None or res.status == "dangling" else "context"
        if not failed:
            break
        for i, reason in failed.items():
            ref = ordered[i][0]
            plan.skips.append(
                Skip(src[ref.start], src[ref.end], norm[ref.start : ref.end], ref.syntax, reason)
            )
        drop = {id(ordered[i][0]) for i in failed}
        wanted = [w for w in ordered if id(w[0]) not in drop]

    if not wanted:
        plan.named_after = plan.named_before
        return plan

    # Apply to the body as stored, so its line endings are kept.
    pieces: list[str] = []
    cur = 0
    for ref, target, new in sorted(wanted, key=lambda w: w[0].start):
        s, e = src[ref.start], src[ref.end]
        pieces.append(body[cur:s])
        pieces.append(new)
        plan.edits.append(Edit(s, e, body[s:e], new, ref.syntax, target))
        cur = e
    pieces.append(body[cur:])
    plan.new_body = "".join(pieces)
    plan.skips.sort(key=lambda k: k.start)
    plan.named_after = await _named(normalise_line_endings(plan.new_body), resolve, picks)
    return plan


# ----------------------------------------------------------- anchors

AnchorEffect = Literal["untouched", "rewritten", "cut", "unlocated"]

ANCHOR_FIELDS = ("anchor_quote", "anchor_prefix", "anchor_suffix", "original_text")


@dataclass(frozen=True, slots=True)
class AnchorMove:
    """What the rewrite of a body does to one annotation's anchor.

    ``rewritten``: the edits it overlaps each lie inside one of its parts
    (prefix, quote, suffix), and ``fields`` are its anchor fields with the
    same edits applied, so it finds the rewritten text as it found the old.
    ``cut``: an edit straddles the edge of a part; no rewrite of the anchor
    says what the person quoted, and the body is left for a person.
    ``untouched``: no edit overlaps it. ``unlocated``: it does not find its
    text today either, and the rewrite changes nothing about that."""

    effect: AnchorEffect
    fields: dict[str, str | None] = field(default_factory=dict)


def move_anchor(body: str, edits: list[Edit], anchor: Mapping[str, str | None]) -> AnchorMove:
    """Apply ``edits`` (offsets in ``body``) to one source-domain anchor.

    The anchor is found as the annotation finds it: prefix, quote and
    suffix together when they occur once, else the quote alone when it
    occurs once. ``anchor`` holds :data:`ANCHOR_FIELDS`; a suggestion's
    ``original_text`` is its quote and moves with it."""
    quote = anchor.get("anchor_quote") or anchor.get("original_text") or ""
    if not quote:
        return AnchorMove("untouched")
    pfx, sfx = anchor.get("anchor_prefix") or "", anchor.get("anchor_suffix") or ""
    needle = pfx + quote + sfx
    i = body.find(needle)
    if i < 0 or body.find(needle, i + 1) >= 0:
        i = body.find(quote)
        if i < 0 or body.find(quote, i + 1) >= 0:
            return AnchorMove("unlocated")
        pfx, sfx = "", ""
    q0 = i + len(pfx)
    q1 = q0 + len(quote)
    parts = {"prefix": (i, q0), "quote": (q0, q1), "suffix": (q1, q1 + len(sfx))}
    lo, hi = i, q1 + len(sfx)
    touched = [e for e in edits if e.start < hi and e.end > lo]
    if not touched:
        return AnchorMove("untouched")
    moved: dict[str, str] = {}
    for name, (a, b) in parts.items():
        text = body[a:b]
        inside = [e for e in touched if e.start < b and e.end > a]
        if any(e.start < a or e.end > b for e in inside):
            return AnchorMove("cut")
        for e in sorted(inside, key=lambda e: e.start, reverse=True):
            text = text[: e.start - a] + e.new + text[e.end - a :]
        moved[name] = text
    out: dict[str, str | None] = {}
    if moved["quote"] != quote:
        if anchor.get("anchor_quote"):
            out["anchor_quote"] = moved["quote"]
        if anchor.get("original_text"):
            out["original_text"] = moved["quote"]
    if pfx and moved["prefix"] != pfx:
        out["anchor_prefix"] = moved["prefix"]
    if sfx and moved["suffix"] != sfx:
        out["anchor_suffix"] = moved["suffix"]
    return AnchorMove("rewritten", out)
