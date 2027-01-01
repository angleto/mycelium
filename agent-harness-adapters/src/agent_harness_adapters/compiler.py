"""Public stdlib-only schema-4 methods compiler shared by server and CLI.

Compiles a set of explicitly classified source notes (``rules``, ``stack``,
``config``) into a deterministic schema-4 ``bundle.json``, ``routing.json``,
and immutable composed ``source_files`` (each unit carrying its exact
``why`` byte slice into the source file for offline ``mycelium methods why``).

Two strict grammars exist for ``role == "rules"`` with NO silent fallback:
- Plain note (Level-0): no markdown headings (``^#{1,6} ``) outside code
  fences, no structured slots (``**Rule.**``, ``**Binds.**``, ``**When.**``,
  ``**Kit.**``), and at most 4096 UTF-8 bytes -> compiles to 1 always-on unit.
- Structured note: every ``### `` heading outside code fences MUST match
  ``### <ID>: <title>`` and carry exactly one ``**Rule.**`` slot, otherwise
  :class:`CompileError` is raised naming the note title and line number.

Zero private handbook grammar leaks here: optional slots (``Decided by.``,
``Rejected.``, ``Incident.``, ``Limits.``, ``Evidence.``, etc.) are kept as
opaque prose inside the source file slice and never parsed or emitted inside
``bundle.json``.
"""

from __future__ import annotations

import hashlib
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal

from agent_harness_adapters.evaluator import Bundle, BundleError

NoteRole = Literal["rules", "stack", "config"]

MAX_SOURCE_BYTES: Final[int] = 2 * 1024 * 1024
MAX_PLAIN_RULE_BYTES: Final[int] = 4096
MAX_BINDS_CHARS: Final[int] = 200
MAX_BINDS_DEPTH: Final[int] = 8
MAX_BINDS_ALTERNATIVES: Final[int] = 32
SCHEMA_VERSION: Final[int] = 4

_RULE_ID_RE: Final = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_PRIVATE_ID_RE: Final = re.compile(r"^[A-Z]{2,5}-\d{2,}$")
_SLUG_RE: Final = re.compile(r"[^a-z0-9]+")
_NAME_RE: Final = re.compile(r"^[a-z][a-z0-9-]*$")

_FENCE_RE: Final = re.compile(r"^ {0,3}(?P<mark>`{3,}|~{3,})")
_ANY_HEAD_RE: Final = re.compile(r"^#{1,6}\s+")
_H2_RE: Final = re.compile(r"^##\s+(?P<title>.+?)\s*$")
_RULE_HEAD_RE: Final = re.compile(
    r"^###\s+(?P<id>[A-Za-z0-9][A-Za-z0-9._-]{0,63}):\s+(?P<title>.+?)\s*$"
)
_STACK_HEAD_RE: Final = re.compile(
    r"^###\s+(?P<id>[A-Za-z0-9][A-Za-z0-9._-]{0,63})\s+\((?P<stack>[a-z][a-z0-9-]*)\)\s*$"
)
_SLOT_RE: Final = re.compile(r"^\*\*(?P<slot>[A-Za-z][^*]*\.)\*\*\s*(?P<body>.*)$")
_STRUCTURED_SLOT_MARK_RE: Final = re.compile(
    r"^\*\*(?:Rule|Binds|When|Applies|Kit)\.\*\*", re.MULTILINE
)
_APPLIES_ALL_RE: Final = re.compile(r"^\s*`?all`?\s*$")

_REG_AXIS_RE: Final = re.compile(r"^\s*-\s+`(?P<prefix>[A-Z]{2,5})`\s*:")
_FACET_DECL_RE: Final = re.compile(r"^-\s+\*\*(?P<name>[a-z][a-z0-9-]*)\*\*:\s*(?P<means>.*)$")
_SIMPLE_KV_RE: Final = re.compile(r"^(?P<key>[a-z_][a-z0-9_]*)\s*:\s*(?P<val>.*)$")
_TEXT_VAR_RE: Final = re.compile(r"\{([a-z_][a-z0-9_]*)\}")

_CHECKOUT_PATH_PATTERNS: Final[tuple[str, ...]] = (
    "~/.local/share/engineering-handbook",
    "~/data/WORK/",
    "/home/",
)

_DEFAULT_EVENTS: Final[dict[str, list[str]]] = {
    "started": ["start_context"],
    "prompted": ["step_context"],
    "call_asked": ["step_context", "refuse_call"],
    "calls_settled": ["step_context"],
    "asked": ["step_context"],
    "ending": ["refuse_end"],
}
_DEFAULT_RESTARTS: Final[dict[str, str]] = {
    "startup": "anew",
    "clear": "anew",
    "compaction": "anew",
    "fork": "keep",
    "resume": "keep",
}
_DEFAULT_JOINS: Final[dict[str, str]] = {
    "head": "\n\n",
    "groups": "\n\n",
    "messages": "\n\n",
    "end": "\n",
}

_DEFAULT_RULE_EVENTS: Final[list[str]] = ["started", "calls_settled", "asked"]
_DEFAULT_BINDING_EVENTS: Final[list[str]] = ["calls_settled", "asked"]

# Default neutral framing texts for generic users (never mention "engineering handbook").
_DEFAULT_TEXTS: Final[dict[str, str]] = {
    "head.first": "# {register}: {selected} of {total} rules bind this work",
    "head.more": "# {register}: {fresh} more rules bind this work",
    "head.again": "# {register}: {fresh} rules, new or with a new text",
    "head.stack": "# {stack}: how this stack discharges the rules above",
    "start.applies": "Active methods govern this project ({how}).",
    "start.band": "The rules every piece of work here binds follow, and every line is binding.",
    "start.rest": "{vocabulary}",
    "start.facets": "Facets:\n{facet_lines}",
    "start.facet": "- `{facet}` ({register}): {meaning}",
    "start.continued": "(Active methods, part {n} of {total}, continued.)",
    "agent.unselected": (
        "You are a delegated agent, and your caller did not select specific method rules."
    ),
    "agent.report": "Report clearly what you did and what you did not complete.",
    "agent.selected": (
        "Your caller selected the rules this task binds "
        "(registers: {registers}; facets: {facets}; stacks: {stacks}). "
        "Every line below is binding."
    ),
    "agent.continued": "(Selected methods for this agent, part {n} of {total}, continued.)",
    "touch.new": "(Methods: `{files}` brings rules you did not hold yet: {brought}.{continued})",
    "touch.changed": "(Methods updated while this session was open.{sentences}{continued})",
    "touch.replaced": "Replaces previous wording for {units}.",
    "touch.added": "The rules below are new and binding.",
    "touch.gone": "No longer in force for this work: {units}.",
    "touch.parts": "It continues over several parts.",
    "touch.continued": "(Methods for `{files}`, part {n} of {total}, continued.)",
    "brief.refused": (
        "This project uses active methods, and {problem}. Re-issue the call with one line:\n\n"
        "  Handbook: facets=<comma list, or none>; stacks=<comma list, or none>\n\n"
        "Facets ({registers}):\n{vocabulary}"
    ),
    "brief.facet": "{facet}: {meaning}",
    "brief.stacks": "Stacks: {stacks}.",
    "prompt.standing": (
        "This message appears to include a standing instruction. "
        "Decide explicitly whether it belongs in your methods or applies only to this task."
    ),
    "prompt.adversarial": (
        "This message asks for an analysis, decision, or verification. "
        "Test your first answer against concrete evidence before presenting it."
    ),
    "stop.rule-id": (
        "A private rule ID appears in work that has not left this machine yet:\n\n"
        "{listing}\n\n"
        "Replace the ID with plain prose before ending the turn."
    ),
}

_ALLOWED_TEXT_IDS: Final[frozenset[str]] = frozenset(_DEFAULT_TEXTS)

_ALLOWED_VARS: Final[dict[str, dict[str, Any]]] = {
    "head.first": {
        "register": [{"own": "name"}],
        "selected": [{"own": "selected"}],
        "total": [{"own": "total"}],
    },
    "head.more": {"register": [{"own": "name"}], "fresh": [{"own": "owed"}]},
    "head.again": {"register": [{"own": "name"}], "fresh": [{"own": "owed"}]},
    "head.stack": {"stack": [{"own": "name"}]},
    "start.applies": {"how": [{"given": "how"}]},
    "start.rest": {
        "register_args": [
            {
                "each": "registers",
                "own": "name",
                "join": " --register ",
                "before": "--register ",
                "after": " ",
            }
        ],
        "vocabulary": [{"text": "start.facets"}],
    },
    "start.facets": {"facet_lines": [{"each": "vocabulary", "text": "start.facet", "join": "\n"}]},
    "start.facet": {
        "facet": [{"own": "name"}],
        "register": [{"own": "register_name"}],
        "meaning": [{"own": "means"}],
    },
    "start.continued": {"n": [{"number": "part"}], "total": [{"number": "parts"}]},
    "agent.selected": {
        "registers": [{"each": "registers", "own": "name", "join": ", "}],
        "register_args": [
            {
                "each": "registers",
                "own": "name",
                "join": " --register ",
                "before": "--register ",
            }
        ],
        "facets": [
            {
                "each": "facets",
                "own": "name",
                "join": ", ",
                "none": "none beyond the unconditional",
            }
        ],
        "stacks": [{"each": "stacks", "own": "name", "join": ", ", "none": "none"}],
    },
    "agent.continued": {"n": [{"number": "part"}], "total": [{"number": "parts"}]},
    "touch.new": {
        "files": [{"given": "files"}],
        "brought": [{"each": "brought", "own": "label", "join": ", "}],
        "continued": [{"text": "touch.parts", "if": [["more"]], "before": " "}],
    },
    "touch.changed": {
        "sentences": [
            {"text": "touch.replaced", "if": [["replaced"]], "before": " "},
            {"text": "touch.added", "if": [["gained"]], "before": " "},
            {"text": "touch.gone", "if": [["gone"]], "before": " "},
        ],
        "continued": [{"text": "touch.parts", "if": [["more"]], "before": " "}],
    },
    "touch.replaced": {"units": [{"each": "replaced", "own": "name", "join": ", "}]},
    "touch.gone": {"units": [{"each": "gone", "own": "name", "join": ", "}]},
    "touch.continued": {
        "files": [{"given": "files"}],
        "n": [{"number": "part"}],
        "total": [{"number": "parts"}],
    },
    "brief.refused": {
        "problem": [{"given": "problem"}],
        "registers": [{"each": "registers", "own": "name", "join": ", "}],
        "vocabulary": [
            {"each": "vocabulary", "text": "brief.facet", "join": "\n  ", "before": "  "},
            {"text": "brief.stacks", "gap": "\n"},
        ],
    },
    "brief.facet": {"facet": [{"own": "name"}], "meaning": [{"own": "means"}]},
    "brief.stacks": {"stacks": [{"each": "all_stacks", "own": "name", "join": ", "}]},
    "stop.rule-id": {"listing": [{"given": "listing"}]},
}

_TEXT_EVENTS: Final[dict[str, list[str]]] = {
    "head.first": ["started", "prompted", "call_asked", "calls_settled", "asked"],
    "head.more": ["started", "prompted", "call_asked", "calls_settled", "asked"],
    "head.again": ["started", "prompted", "call_asked", "calls_settled", "asked"],
    "head.stack": ["started", "prompted", "call_asked", "calls_settled", "asked"],
    "start.applies": ["started"],
    "start.band": ["started"],
    "start.rest": ["started"],
    "start.facets": ["started"],
    "start.facet": ["started"],
    "start.continued": ["started"],
    "agent.unselected": ["started"],
    "agent.report": ["started"],
    "agent.selected": ["started"],
    "agent.continued": ["started"],
    "touch.new": ["calls_settled"],
    "touch.changed": ["prompted", "call_asked", "calls_settled"],
    "touch.replaced": ["prompted", "call_asked", "calls_settled"],
    "touch.added": ["prompted", "call_asked", "calls_settled"],
    "touch.gone": ["prompted", "call_asked", "calls_settled"],
    "touch.parts": ["prompted", "call_asked", "calls_settled"],
    "touch.continued": ["prompted", "call_asked", "calls_settled"],
    "brief.refused": ["call_asked"],
    "brief.facet": ["call_asked"],
    "brief.stacks": ["call_asked"],
    "prompt.standing": ["prompted"],
    "prompt.adversarial": ["prompted"],
    "stop.rule-id": ["ending"],
}


class CompileError(ValueError):
    """Raised when source notes cannot be deterministically compiled."""


@dataclass(frozen=True, slots=True)
class SourcePart:
    id: str
    version: int
    body: str
    sha256: str


@dataclass(frozen=True, slots=True)
class SourceNote:
    note_id: str
    title: str
    role: NoteRole
    parts: tuple[SourcePart, ...]
    path_hint: str | None = None


@dataclass(frozen=True, slots=True)
class CompiledMethods:
    bundle: dict[str, Any]
    routing: dict[str, Any]
    source_files: dict[str, bytes]
    unit_count: int
    rule_ids: tuple[str, ...]
    kit_refs: dict[str, list[str]] = field(default_factory=dict)
    file_by_note_id: dict[str, str] = field(default_factory=dict)


@dataclass(frozen=True, slots=True)
class _ParsedRule:
    rule_id: str
    title: str
    text: str
    mark: str | None
    binds: str | None
    kit_refs: tuple[str, ...]
    source_file: str
    slice_start: int
    slice_end: int
    line: int
    register: str


@dataclass(frozen=True, slots=True)
class _ParsedConfig:
    registers: list[str]
    axes: dict[str, list[str]]  # register -> uppercase prefixes
    stack_bound_registers: set[str]
    facets: dict[str, list[tuple[str, str]]]  # register -> [(name, means)]
    path_globs: dict[str, list[str]]
    edit_globs: dict[str, list[str]]
    text_overrides: dict[str, str]
    project_markers: dict[str, list[str]]
    prompt_triggers: dict[str, list[str]]
    private_ids: bool
    require_delegation_brief: bool
    artifacts_repo: str | None
    refusable_tools: list[str]


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _wording(text: str) -> str:
    return hashlib.sha256(" ".join(text.split()).encode("utf-8")).hexdigest()[:12]


def _slug(value: str) -> str:
    slug = _SLUG_RE.sub("-", value.lower()).strip("-")
    return slug[:60] or "note"


def _iter_lines_with_offsets(text: str) -> list[tuple[int, int, int, str]]:
    """Return ``(line_no_1idx, byte_start, byte_end, line_without_nl)``."""
    out: list[tuple[int, int, int, str]] = []
    pos = 0
    for idx, raw in enumerate(re.findall(r"[^\n]*\n|[^\n]+", text), start=1):
        encoded = raw.encode("utf-8")
        out.append((idx, pos, pos + len(encoded), raw.rstrip("\n")))
        pos += len(encoded)
    return out


def _is_relative_kit_path(raw: str) -> bool:
    item = raw.strip()
    if not item or item.startswith("/") or "\\" in item:
        return False
    parts = item.split("/")
    return not any(p in ("", ".", "..") for p in parts)


# --- Safe bounded boolean expression parser for **Binds.** / **When.** -------


class _BindsParser:
    def __init__(self, expr: str, where: str) -> None:
        self.expr = expr.strip()
        self.where = where
        self.tokens = self._tokenize(self.expr)
        self.pos = 0

    def _tokenize(self, expr: str) -> list[str]:
        if len(expr) > MAX_BINDS_CHARS:
            raise CompileError(f"{self.where}: condition exceeds {MAX_BINDS_CHARS} characters")
        tokens: list[str] = []
        i = 0
        n = len(expr)
        while i < n:
            ch = expr[i]
            if ch.isspace():
                i += 1
            elif ch in "&|()":
                tokens.append(ch)
                i += 1
            else:
                j = i
                while j < n and (expr[j].isalnum() or expr[j] in "-_"):
                    j += 1
                if j == i:
                    raise CompileError(f"{self.where}: unexpected character {ch!r} in {expr!r}")
                name = expr[i:j]
                if not _NAME_RE.match(name):
                    raise CompileError(f"{self.where}: invalid facet name {name!r}")
                tokens.append(name)
                i = j
        if not tokens:
            raise CompileError(f"{self.where}: empty condition expression")
        return tokens

    def parse(self) -> list[frozenset[str]]:
        result = self._parse_or(depth=0)
        if self.pos != len(self.tokens):
            raise CompileError(
                f"{self.where}: unexpected token {self.tokens[self.pos]!r} in {self.expr!r}"
            )
        return _minimize_dnf(result)

    def _parse_or(self, depth: int) -> list[frozenset[str]]:
        if depth > MAX_BINDS_DEPTH:
            raise CompileError(f"{self.where}: condition nesting exceeds {MAX_BINDS_DEPTH}")
        alts = self._parse_and(depth)
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "|":
            self.pos += 1
            right = self._parse_and(depth)
            alts = _minimize_dnf(alts + right)
            if len(alts) > MAX_BINDS_ALTERNATIVES:
                raise CompileError(
                    f"{self.where}: condition expands past {MAX_BINDS_ALTERNATIVES} alternatives"
                )
        return alts

    def _parse_and(self, depth: int) -> list[frozenset[str]]:
        if depth > MAX_BINDS_DEPTH:
            raise CompileError(f"{self.where}: condition nesting exceeds {MAX_BINDS_DEPTH}")
        alts = self._parse_atom(depth)
        while self.pos < len(self.tokens) and self.tokens[self.pos] == "&":
            self.pos += 1
            right = self._parse_atom(depth)
            combined: list[frozenset[str]] = []
            for a in alts:
                for b in right:
                    combined.append(a | b)
                    if len(combined) > MAX_BINDS_ALTERNATIVES * 4:
                        raise CompileError(
                            f"{self.where}: condition expansion exceeds "
                            f"{MAX_BINDS_ALTERNATIVES} alternatives"
                        )
            alts = _minimize_dnf(combined)
            if len(alts) > MAX_BINDS_ALTERNATIVES:
                raise CompileError(
                    f"{self.where}: condition expands past {MAX_BINDS_ALTERNATIVES} alternatives"
                )
        return alts

    def _parse_atom(self, depth: int) -> list[frozenset[str]]:
        if self.pos >= len(self.tokens):
            raise CompileError(f"{self.where}: unexpected end of condition {self.expr!r}")
        tok = self.tokens[self.pos]
        if tok == "(":
            self.pos += 1
            inner = self._parse_or(depth + 1)
            if self.pos >= len(self.tokens) or self.tokens[self.pos] != ")":
                raise CompileError(f"{self.where}: unclosed '(' in {self.expr!r}")
            self.pos += 1
            return inner
        if tok in "&|)":
            raise CompileError(f"{self.where}: unexpected operator {tok!r} in {self.expr!r}")
        self.pos += 1
        return [frozenset({tok})]


def _minimize_dnf(sets: Iterable[frozenset[str]]) -> list[frozenset[str]]:
    unique = sorted(set(sets), key=lambda s: (len(s), sorted(s)))
    kept: list[frozenset[str]] = []
    for candidate in unique:
        if any(prev <= candidate for prev in kept):
            continue
        kept.append(candidate)
    return kept


def parse_binds(expr: str, *, where: str = "condition") -> list[frozenset[str]]:
    """Parse ``a & (b | c)`` into minimized DNF sets with bounded expansion."""
    return _BindsParser(expr, where).parse()


# --- Config parsing -----------------------------------------------------------


def _normalize_glob(pattern: str) -> str:
    norm = pattern.strip().replace("\\", "/")
    if not norm:
        return ""
    if "/" not in norm and not norm.startswith("**/"):
        return f"**/{norm}"
    if norm.startswith("*/"):
        return f"**/{norm[2:]}"
    if not norm.startswith("**/") and not norm.startswith("/"):
        return f"**/{norm}"
    return norm


def _parse_config_notes(notes: Sequence[SourceNote]) -> _ParsedConfig:
    registers: list[str] = []
    axes: dict[str, list[str]] = {}
    stack_bound_registers: set[str] = set()
    facets: dict[str, list[tuple[str, str]]] = {}
    path_globs: dict[str, list[str]] = {}
    edit_globs: dict[str, list[str]] = {}
    text_overrides: dict[str, str] = {}
    project_markers: dict[str, list[str]] = {}
    prompt_triggers: dict[str, list[str]] = {}
    private_ids = False
    require_delegation_brief = False
    artifacts_repo: str | None = None
    refusable_tools: list[str] = []

    for note in notes:
        raw = "".join(p.body for p in note.parts)
        lines = raw.splitlines()
        hint = (note.path_hint or "").lower()
        title_low = note.title.lower()

        is_paths = "paths.txt" in hint or "percorsi" in title_low or _looks_like_paths(lines)
        is_texts = "texts.md" in hint or "testi fissi" in title_low or _looks_like_texts(lines)
        is_facets = "facets.md" in hint or "facet" in title_low or _looks_like_facets(lines)
        is_registers = (
            "registers.md" in hint
            or "registr" in title_low
            or any(_REG_AXIS_RE.match(ln) for ln in lines)
        )

        if is_paths:
            _parse_paths_block(lines, path_globs, edit_globs)
        elif is_texts:
            _parse_texts_block(lines, note.title, text_overrides)
        elif is_facets:
            _parse_facets_block(lines, facets, registers)
        elif is_registers:
            _parse_registers_block(lines, registers, axes, stack_bound_registers)
        else:
            # Generic key/value config note.
            for ln in lines:
                stripped = ln.strip()
                if not stripped or stripped.startswith("#"):
                    continue
                m = _SIMPLE_KV_RE.match(stripped)
                if not m:
                    continue
                key, val = m.group("key"), m.group("val").strip()
                if key == "private_ids":
                    private_ids = val.lower() in ("true", "1", "yes")
                elif key == "require_delegation_brief":
                    require_delegation_brief = val.lower() in ("true", "1", "yes")
                elif key == "artifacts_repo":
                    artifacts_repo = val or None
                elif key == "register":
                    for item in val.split(","):
                        reg = item.strip()
                        if reg and reg not in registers:
                            registers.append(reg)
                elif key == "stack_registers":
                    for item in val.split(","):
                        reg = item.strip()
                        if reg:
                            stack_bound_registers.add(reg)
                elif key == "marker":
                    parts = val.split()
                    if len(parts) >= 2:
                        project_markers.setdefault(parts[0], []).extend(parts[1:])
                elif key == "trigger":
                    parts = val.split(None, 1)
                    if len(parts) == 2:
                        phrases = [x.strip() for x in parts[1].split(",") if x.strip()]
                        prompt_triggers.setdefault(parts[0], []).extend(phrases)
                elif key == "refusable_tool" and val:
                    if val not in refusable_tools:
                        refusable_tools.append(val)
        # Also allow trailing option lines in any config note (`private_ids: true`, etc.).
        if is_paths or is_texts or is_facets or is_registers:
            fence = ""
            for ln in lines:
                fm = _FENCE_RE.match(ln)
                if fm:
                    if not fence:
                        fence = fm.group("mark")
                    elif fm.group("mark").startswith(fence) and not ln[fm.end() :].strip():
                        fence = ""
                    continue
                if fence:
                    continue
                m = _SIMPLE_KV_RE.match(ln.strip())
                if not m:
                    continue
                key, val = m.group("key"), m.group("val").strip()
                if key == "private_ids":
                    private_ids = val.lower() in ("true", "1", "yes")
                elif key == "require_delegation_brief":
                    require_delegation_brief = val.lower() in ("true", "1", "yes")
                elif key == "artifacts_repo":
                    artifacts_repo = val or None
                elif key == "marker":
                    parts = val.split()
                    if len(parts) >= 2:
                        project_markers.setdefault(parts[0], []).extend(parts[1:])
                elif key == "trigger":
                    parts = val.split(None, 1)
                    if len(parts) == 2:
                        phrases = [x.strip() for x in parts[1].split(",") if x.strip()]
                        prompt_triggers.setdefault(parts[0], []).extend(phrases)

    if not stack_bound_registers and registers:
        # Match handbook default when software exists, else allow the first register.
        if "software" in registers:
            stack_bound_registers.add("software")
        else:
            stack_bound_registers.add(registers[0])

    return _ParsedConfig(
        registers=registers,
        axes=axes,
        stack_bound_registers=stack_bound_registers,
        facets=facets,
        path_globs=path_globs,
        edit_globs=edit_globs,
        text_overrides=text_overrides,
        project_markers=project_markers,
        prompt_triggers=prompt_triggers,
        private_ids=private_ids,
        require_delegation_brief=require_delegation_brief,
        artifacts_repo=artifacts_repo,
        refusable_tools=refusable_tools,
    )


def _looks_like_paths(lines: Sequence[str]) -> bool:
    hits = 0
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        toks = s.split()
        if len(toks) in (2, 3) and (toks[1].startswith("stack:") or toks[1].startswith("facet:")):
            hits += 1
    return hits >= 2


def _looks_like_texts(lines: Sequence[str]) -> bool:
    return any(
        ln.strip().startswith("## head.") or ln.strip().startswith("## start.") for ln in lines
    )


def _looks_like_facets(lines: Sequence[str]) -> bool:
    return any(_FACET_DECL_RE.match(ln) for ln in lines)


def _parse_paths_block(
    lines: Sequence[str],
    path_globs: dict[str, list[str]],
    edit_globs: dict[str, list[str]],
) -> None:
    for ln in lines:
        s = ln.strip()
        if not s or s.startswith("#"):
            continue
        toks = s.split()
        if len(toks) not in (2, 3):
            continue
        raw_glob, tag_id = toks[0], toks[1]
        if not (tag_id.startswith("stack:") or tag_id.startswith("facet:")):
            continue
        is_edit = len(toks) == 3 and toks[2] == "edit"
        if len(toks) == 3 and not is_edit:
            raise CompileError(f"invalid paths entry modifier {toks[2]!r} on line {s!r}")
        pat = _normalize_glob(raw_glob)
        target = edit_globs if is_edit else path_globs
        bucket = target.setdefault(pat, [])
        if tag_id not in bucket:
            bucket.append(tag_id)


def _parse_texts_block(lines: Sequence[str], note_title: str, overrides: dict[str, str]) -> None:
    current: str | None = None
    in_text = False
    buf: list[str] = []
    for idx, ln in enumerate(lines, start=1):
        if in_text:
            if ln.strip() == "```":
                if current is not None:
                    text = "\n".join(buf)
                    if not text or text != text.strip():
                        raise CompileError(
                            f"{note_title}:{idx}: text block {current!r} is empty "
                            "or has edge whitespace"
                        )
                    overrides[current] = text
                in_text = False
                buf = []
            else:
                buf.append(ln)
            continue
        hm = _H2_RE.match(ln)
        if hm:
            current = hm.group("title").strip()
            continue
        if ln.strip() == "```text" and current is not None:
            in_text = True
            buf = []
    if in_text:
        raise CompileError(f"{note_title}: unclosed text fence for {current!r}")


def _parse_facets_block(
    lines: Sequence[str],
    facets: dict[str, list[tuple[str, str]]],
    registers: list[str],
) -> None:
    current_reg: str | None = None
    open_item = False
    for ln in lines:
        hm = _H2_RE.match(ln)
        if hm:
            name = hm.group("title").strip()
            if _NAME_RE.match(name):
                current_reg = name
                facets.setdefault(name, [])
                if name not in registers:
                    registers.append(name)
            else:
                current_reg = None
            open_item = False
            continue
        dm = _FACET_DECL_RE.match(ln)
        if dm and current_reg is not None:
            facets[current_reg].append((dm.group("name"), dm.group("means").strip()))
            open_item = True
            continue
        if open_item and current_reg is not None and ln.startswith("  ") and ln.strip():
            prev_name, prev_means = facets[current_reg][-1]
            extra = ln.strip()
            facets[current_reg][-1] = (prev_name, f"{prev_means} {extra}".strip())
        else:
            open_item = False


def _parse_registers_block(
    lines: Sequence[str],
    registers: list[str],
    axes: dict[str, list[str]],
    stack_bound_registers: set[str],
) -> None:
    current_reg: str | None = None
    for ln in lines:
        hm = _H2_RE.match(ln)
        if hm:
            name = hm.group("title").strip()
            if _NAME_RE.match(name):
                current_reg = name
                if name not in registers:
                    registers.append(name)
                axes.setdefault(name, [])
            else:
                current_reg = None
            continue
        if current_reg is None:
            continue
        am = _REG_AXIS_RE.match(ln)
        if am:
            prefix = am.group("prefix")
            if prefix not in axes[current_reg]:
                axes[current_reg].append(prefix)
        elif ln.strip().lower().startswith("- **stacks:**"):
            stack_bound_registers.add(current_reg)


# --- Rule & stack note parsing ------------------------------------------------


def _source_file_name(note: SourceNote) -> str:
    if note.path_hint and _is_relative_kit_path(note.path_hint):
        return note.path_hint
    return f"{note.role}/{_slug(note.title)}-{note.note_id[:8]}.md"


def _parse_rules_note(
    note: SourceNote,
    source_file: str,
    cfg: _ParsedConfig,
) -> list[_ParsedRule]:
    text = "".join(p.body for p in note.parts)
    if not text.strip():
        raise CompileError(f"{note.title}: rule note is empty")
    lines = _iter_lines_with_offsets(text)

    fence = ""
    has_heading = False
    has_slot = False
    h3_positions: list[tuple[int, int, str]] = []  # (idx_in_lines, line_no, raw_line)

    for idx, (_byte_pos, _end, line_no, line) in enumerate(
        (i, s, ln, txt) for i, (ln, s, _e, txt) in enumerate(lines)
    ):
        fm = _FENCE_RE.match(line)
        if fm:
            if not fence:
                fence = fm.group("mark")
            elif fm.group("mark").startswith(fence) and not line[fm.end() :].strip():
                fence = ""
            continue
        if fence:
            continue
        if _ANY_HEAD_RE.match(line):
            has_heading = True
        if line.startswith("### "):
            h3_positions.append((idx, line_no, line))
        if _STRUCTURED_SLOT_MARK_RE.match(line):
            has_slot = True

    if fence:
        raise CompileError(f"{note.title}: unclosed code fence")

    # Plain note (Level-0): strict check — no headings, no structured slots, <= 4096 bytes.
    raw_bytes = text.encode("utf-8")
    if not has_heading and not has_slot:
        if len(raw_bytes) > MAX_PLAIN_RULE_BYTES:
            raise CompileError(
                f"{note.title}: plain rule note exceeds {MAX_PLAIN_RULE_BYTES} bytes "
                f"({len(raw_bytes)} bytes); split it into structured `### ID: Title` rules"
            )
        reg = cfg.registers[0] if cfg.registers else "default"
        rid = _slug(note.title) if _RULE_ID_RE.match(_slug(note.title)) else note.note_id[:8]
        return [
            _ParsedRule(
                rule_id=rid,
                title=note.title,
                text=text.strip(),
                mark=None,
                binds=None,
                kit_refs=(),
                source_file=source_file,
                slice_start=0,
                slice_end=len(raw_bytes),
                line=1,
                register=reg,
            )
        ]

    # Structured note: every ### outside a fence MUST be `### ID: Title` with exactly 1 **Rule.**.
    if not h3_positions:
        raise CompileError(
            f"{note.title}: note has markdown headings or slots but no `### ID: Title` rules; "
            "plain notes must have no headings and be <= 4096 bytes"
        )

    parsed: list[_ParsedRule] = []
    for pos_idx, (line_idx, line_no, heading_line) in enumerate(h3_positions):
        hm = _RULE_HEAD_RE.match(heading_line)
        if not hm:
            raise CompileError(
                f"{note.title}:{line_no}: heading {heading_line!r} does not match "
                "`### <ID>: <title>`"
            )
        rule_id = hm.group("id")
        rule_title = hm.group("title").strip()

        end_idx = len(lines)
        if pos_idx + 1 < len(h3_positions):
            end_idx = h3_positions[pos_idx + 1][0]
        else:
            # Stop at a subsequent `## ` heading outside a fence.
            sec_fence = ""
            for j in range(line_idx + 1, len(lines)):
                cand = lines[j][3]
                fm = _FENCE_RE.match(cand)
                if fm:
                    if not sec_fence:
                        sec_fence = fm.group("mark")
                    elif fm.group("mark").startswith(sec_fence) and not cand[fm.end() :].strip():
                        sec_fence = ""
                    continue
                if not sec_fence and cand.startswith("## "):
                    end_idx = j
                    break

        section_lines = lines[line_idx:end_idx]
        slice_start = section_lines[0][1]
        slice_end = section_lines[-1][2]

        # Collect slots inside this rule section.
        slots: list[tuple[str, str, int]] = []
        cur_slot: str | None = None
        cur_buf: list[str] = []
        cur_line = line_no
        sec_fence = ""
        for ln_no, _s, _e, txt in section_lines[1:]:
            fm = _FENCE_RE.match(txt)
            if fm:
                if not sec_fence:
                    sec_fence = fm.group("mark")
                elif fm.group("mark").startswith(sec_fence) and not txt[fm.end() :].strip():
                    sec_fence = ""
                if cur_slot is not None:
                    cur_buf.append(txt)
                continue
            if sec_fence:
                if cur_slot is not None:
                    cur_buf.append(txt)
                continue
            sm = _SLOT_RE.match(txt)
            if sm:
                if cur_slot is not None:
                    slots.append((cur_slot, " ".join(cur_buf).strip(), cur_line))
                cur_slot = sm.group("slot")
                cur_buf = [sm.group("body").strip()]
                cur_line = ln_no
            elif txt.strip() == "---":
                if cur_slot is not None:
                    slots.append((cur_slot, " ".join(cur_buf).strip(), cur_line))
                    cur_slot = None
                    cur_buf = []
            elif cur_slot is not None:
                if txt.strip():
                    cur_buf.append(txt.strip())
                else:
                    # Blank line terminates single-paragraph header slots cleanly.
                    slots.append((cur_slot, " ".join(cur_buf).strip(), cur_line))
                    cur_slot = None
                    cur_buf = []
        if cur_slot is not None:
            slots.append((cur_slot, " ".join(cur_buf).strip(), cur_line))

        rule_slots = [s for s in slots if s[0] == "Rule."]
        if len(rule_slots) != 1 or not rule_slots[0][1]:
            raise CompileError(
                f"{note.title}:{line_no}: {rule_id} must contain exactly one "
                "non-empty `**Rule.**` slot"
            )
        rule_text = rule_slots[0][1]

        mark: str | None = None
        for s_name, s_body, _s_line in slots:
            if s_name == "Applies." and _APPLIES_ALL_RE.match(s_body):
                mark = "all"

        binds_slots = [s for s in slots if s[0] in ("Binds.", "When.")]
        if len(binds_slots) > 1:
            raise CompileError(
                f"{note.title}:{line_no}: {rule_id} declares more than one "
                "`**Binds.**`/`**When.**` slot"
            )
        binds_expr = binds_slots[0][1] if binds_slots else None

        kit_refs: list[str] = []
        for s_name, s_body, s_line in slots:
            if s_name == "Kit.":
                for raw_ref in s_body.split(","):
                    ref = raw_ref.strip()
                    if not ref:
                        continue
                    if not _is_relative_kit_path(ref):
                        raise CompileError(
                            f"{note.title}:{s_line}: {rule_id} has invalid kit path {ref!r}"
                        )
                    kit_refs.append(ref)

        register = _register_for_rule(rule_id, cfg)
        parsed.append(
            _ParsedRule(
                rule_id=rule_id,
                title=rule_title,
                text=rule_text,
                mark=mark,
                binds=binds_expr,
                kit_refs=tuple(kit_refs),
                source_file=source_file,
                slice_start=slice_start,
                slice_end=slice_end,
                line=line_no,
                register=register,
            )
        )
    return parsed


def _register_for_rule(rule_id: str, cfg: _ParsedConfig) -> str:
    prefix = rule_id.split("-", 1)[0]
    for reg, prefixes in cfg.axes.items():
        if prefix in prefixes:
            return reg
    if cfg.registers:
        return cfg.registers[0]
    return "default"


def _parse_stack_note(
    note: SourceNote,
    source_file: str,
) -> tuple[str, list[tuple[str, str, int, int, int]]]:
    """Return ``(stack_name, [(rule_id, body, slice_start, slice_end, line_no), ...])``."""
    text = "".join(p.body for p in note.parts)
    lines = _iter_lines_with_offsets(text)
    entries: list[tuple[str, str, int, int, int]] = []
    stack_name: str | None = None
    if note.path_hint and note.path_hint.endswith(".md"):
        stem = note.path_hint.rsplit("/", 1)[-1][:-3]
        if _NAME_RE.match(stem):
            stack_name = stem

    h3s: list[tuple[int, int, str]] = []
    fence = ""
    for idx, (ln_no, _s, _e, txt) in enumerate(lines):
        fm = _FENCE_RE.match(txt)
        if fm:
            if not fence:
                fence = fm.group("mark")
            elif fm.group("mark").startswith(fence) and not txt[fm.end() :].strip():
                fence = ""
            continue
        if fence:
            continue
        if txt.startswith("### "):
            h3s.append((idx, ln_no, txt))

    for pos_idx, (line_idx, line_no, heading_line) in enumerate(h3s):
        hm = _STACK_HEAD_RE.match(heading_line)
        if not hm:
            raise CompileError(
                f"{note.title}:{line_no}: stack heading {heading_line!r} does not match "
                "`### <ID> (<stack>)`"
            )
        rid = hm.group("id")
        st = hm.group("stack")
        if stack_name is None:
            stack_name = st
        elif stack_name != st:
            raise CompileError(
                f"{note.title}:{line_no}: binding for {rid} names stack {st!r}, "
                f"expected {stack_name!r}"
            )
        end_idx = h3s[pos_idx + 1][0] if pos_idx + 1 < len(h3s) else len(lines)
        # Trim trailing `## ` or `---` separator lines.
        body_lines: list[str] = []
        end_line_idx = line_idx
        for j in range(line_idx + 1, end_idx):
            cand = lines[j][3]
            if cand.startswith("## ") or cand.strip() == "---":
                break
            body_lines.append(cand)
            end_line_idx = j
        body = "\n".join(body_lines).strip()
        if not body:
            continue
        entries.append((rid, body, lines[line_idx][1], lines[end_line_idx][2], line_no))

    if stack_name is None:
        raise CompileError(f"{note.title}: stack note declares no `### <ID> (<stack>)` headings")
    return stack_name, entries


# --- Bundle message wiring ----------------------------------------------------


def _check_no_checkout_path(text: str, where: str) -> None:
    for pat in _CHECKOUT_PATH_PATTERNS:
        if pat in text:
            raise CompileError(
                f"{where}: delivered text references local checkout path {pat!r}; "
                "use `mycelium methods why <ID>` or `mycelium methods rules` instead"
            )


def _build_messages_and_texts(
    cfg: _ParsedConfig,
) -> tuple[dict[str, Any], list[dict[str, Any]], list[dict[str, Any]]]:
    has_facets = any(cfg.facets.get(r) for r in cfg.registers)
    has_standing = bool(cfg.prompt_triggers.get("standing"))
    has_adversarial = bool(cfg.prompt_triggers.get("adversarial"))
    use_brief = cfg.require_delegation_brief and has_facets
    use_private_ids = cfg.private_ids

    texts_map: dict[str, str] = dict(_DEFAULT_TEXTS)
    for tid, body in cfg.text_overrides.items():
        if tid not in _ALLOWED_TEXT_IDS:
            continue
        # Validate variables used in the override.
        allowed = set(_ALLOWED_VARS.get(tid, ()))
        used = set(_TEXT_VAR_RE.findall(body))
        unknown = sorted(used - allowed)
        if unknown:
            raise CompileError(f"text {tid!r} uses unknown variable(s): {', '.join(unknown)}")
        _check_no_checkout_path(body, f"text {tid!r}")
        texts_map[tid] = body

    fact_names: list[str] = ["listed"]
    if has_standing:
        fact_names.append("standing")
    if has_adversarial:
        fact_names.append("adversarial")
    if use_brief:
        fact_names.append("brief_refused")
    if use_private_ids:
        fact_names.append("rule_id_found")

    given: dict[str, str] = {
        "how": "why these methods govern this project",
        "files": "short display list of touched files",
    }
    if use_brief:
        given["problem"] = "what is missing or invalid in the delegation brief"
    if use_private_ids:
        given["listing"] = "indented list of files or messages where a private rule ID was found"

    messages: list[dict[str, Any]] = [
        {
            "id": "session.start",
            "on": ["started"],
            "output": "start_context",
            "alone": False,
            "if": [["session", "startup"], ["session", "clear"], ["session", "compaction"]],
            "say": [
                {"text": "start.applies"},
                {"text": "start.band", "gap": " "},
                {"text": "start.rest", "gap": " "},
                {"units": True, "gap": "\n\n"},
            ],
            "next": [{"text": "start.continued"}, {"units": True, "gap": "\n\n"}],
        },
        {
            "id": "agent.selected",
            "on": ["started"],
            "output": "start_context",
            "alone": False,
            "if": [["agent", "listed"]],
            "say": [{"text": "agent.selected"}, {"units": True, "gap": "\n\n"}],
            "next": [{"text": "agent.continued"}, {"units": True, "gap": "\n\n"}],
        },
        {
            "id": "agent.unselected",
            "on": ["started"],
            "output": "start_context",
            "alone": False,
            "if": [["agent", "startup"]],
            "say": [
                {"text": "agent.unselected"},
                {"text": "start.applies", "gap": " "},
                {"text": "start.band", "gap": " "},
                {"text": "start.rest", "gap": " "},
                {"text": "agent.report", "gap": " "},
                {"units": True, "gap": "\n\n"},
            ],
            "next": [{"text": "start.continued"}, {"units": True, "gap": "\n\n"}],
        },
    ]
    if has_standing or has_adversarial:
        if_clauses: list[list[str]] = []
        say_clauses: list[dict[str, Any]] = []
        if has_standing:
            if_clauses.append(["standing"])
            say_clauses.append({"text": "prompt.standing", "if": [["standing"]]})
        if has_adversarial:
            if_clauses.append(["adversarial"])
            entry: dict[str, Any] = {"text": "prompt.adversarial", "if": [["adversarial"]]}
            if has_standing:
                entry["gap"] = "\n\n"
            say_clauses.append(entry)
        messages.append(
            {
                "id": "prompt.reminders",
                "on": ["prompted"],
                "output": "step_context",
                "alone": False,
                "if": if_clauses,
                "say": say_clauses,
                "next": [],
            }
        )
    if use_brief:
        messages.append(
            {
                "id": "brief.refused",
                "on": ["call_asked"],
                "output": "refuse_call",
                "alone": False,
                "if": [["brief_refused"]],
                "say": [{"text": "brief.refused"}],
                "next": [],
            }
        )
    messages.extend(
        [
            {
                "id": "work.settled",
                "on": ["calls_settled"],
                "output": "step_context",
                "alone": False,
                "if": [["units"], ["gone"]],
                "say": [
                    {"text": "touch.new", "if": [["brought", "units"]]},
                    {
                        "text": "touch.changed",
                        "if": [["replaced"], ["gained"], ["gone"]],
                        "gap": "\n\n",
                    },
                    {"units": True, "gap": "\n\n"},
                ],
                "next": [{"text": "touch.continued"}, {"units": True, "gap": "\n\n"}],
            },
            {
                "id": "work.owed",
                "on": ["prompted", "call_asked"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [
                    {"text": "touch.changed", "if": [["replaced"], ["gone"]]},
                    {"units": True, "gap": "\n\n"},
                ],
                "next": [{"text": "touch.continued"}, {"units": True, "gap": "\n\n"}],
            },
            {
                "id": "answer",
                "on": ["asked"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [{"units": True}],
                "next": [],
            },
        ]
    )
    if use_private_ids:
        messages.append(
            {
                "id": "stop.rule-id",
                "on": ["ending"],
                "output": "refuse_end",
                "alone": False,
                "if": [["rule_id_found"]],
                "say": [{"text": "stop.rule-id"}],
                "next": [],
            }
        )

    active_text_ids: set[str] = {
        "head.first",
        "head.more",
        "head.again",
        "head.stack",
        "start.applies",
        "start.band",
        "start.rest",
        "start.facets",
        "start.facet",
        "start.continued",
        "agent.unselected",
        "agent.report",
        "agent.selected",
        "agent.continued",
        "touch.new",
        "touch.changed",
        "touch.replaced",
        "touch.added",
        "touch.gone",
        "touch.parts",
        "touch.continued",
    }
    if has_standing:
        active_text_ids.add("prompt.standing")
    if has_adversarial:
        active_text_ids.add("prompt.adversarial")
    if use_brief:
        active_text_ids.update(("brief.refused", "brief.facet", "brief.stacks"))
    if use_private_ids:
        active_text_ids.add("stop.rule-id")

    texts_out: list[dict[str, Any]] = []
    for tid in sorted(active_text_ids):
        vars_spec = _ALLOWED_VARS.get(tid, {})
        texts_out.append(
            {
                "id": tid,
                "on": _TEXT_EVENTS[tid],
                "text": texts_map[tid],
                "variables": vars_spec,
            }
        )

    facts_block: dict[str, Any] = {
        "event": ["session", "agent", "startup", "resume", "clear", "compaction", "fork"],
        "given": {name: name for name in sorted(fact_names)},
        "worked_out": [
            "units",
            "brought",
            "gone",
            "more",
            "replaced",
            "gained",
            "steady",
            "waited",
        ],
    }
    return {"facts": facts_block, "given": given}, texts_out, messages


# --- Public entry point -------------------------------------------------------


def compile_source(notes: Sequence[SourceNote]) -> CompiledMethods:
    """Compile explicitly classified source notes into a deterministic schema-4 release."""
    if not notes:
        raise CompileError("no notes are marked for delivery in this source project")

    source_files: dict[str, bytes] = {}
    file_by_note_id: dict[str, str] = {}
    total_bytes = 0
    for note in sorted(notes, key=lambda n: (_source_file_name(n), n.note_id)):
        fname = _source_file_name(note)
        data = "".join(p.body for p in note.parts).encode("utf-8")
        total_bytes += len(data)
        if total_bytes > MAX_SOURCE_BYTES:
            raise CompileError(
                f"total source size exceeds {MAX_SOURCE_BYTES} bytes ({total_bytes} bytes)"
            )
        if fname in source_files:
            raise CompileError(f"duplicate source path {fname!r}")
        source_files[fname] = data
        file_by_note_id[note.note_id] = fname

    config_notes = [n for n in notes if n.role == "config"]
    rule_notes = sorted(
        (n for n in notes if n.role == "rules"),
        key=lambda n: (_source_file_name(n), n.note_id),
    )
    stack_notes = sorted(
        (n for n in notes if n.role == "stack"),
        key=lambda n: (_source_file_name(n), n.note_id),
    )
    if not rule_notes:
        raise CompileError("at least one note with role 'rules' is required")

    cfg = _parse_config_notes(config_notes)
    if not cfg.registers:
        cfg = _ParsedConfig(
            registers=["default"],
            axes={},
            stack_bound_registers={"default"},
            facets=cfg.facets,
            path_globs=cfg.path_globs,
            edit_globs=cfg.edit_globs,
            text_overrides=cfg.text_overrides,
            project_markers=cfg.project_markers,
            prompt_triggers=cfg.prompt_triggers,
            private_ids=cfg.private_ids,
            require_delegation_brief=cfg.require_delegation_brief,
            artifacts_repo=cfg.artifacts_repo,
            refusable_tools=cfg.refusable_tools,
        )

    all_rules: list[_ParsedRule] = []
    seen_ids: dict[str, str] = {}
    kit_refs: dict[str, list[str]] = {}
    for rn in rule_notes:
        fname = _source_file_name(rn)
        for rule in _parse_rules_note(rn, fname, cfg):
            if rule.rule_id in seen_ids:
                raise CompileError(
                    f"{rn.title}:{rule.line}: duplicate rule ID {rule.rule_id!r} "
                    f"(already declared in {seen_ids[rule.rule_id]})"
                )
            _check_no_checkout_path(rule.text, f"{rn.title}:{rule.line} ({rule.rule_id})")
            seen_ids[rule.rule_id] = rn.title
            if rule.kit_refs:
                kit_refs[rule.rule_id] = list(rule.kit_refs)
            all_rules.append(rule)

    if cfg.private_ids:
        bad = sorted(r.rule_id for r in all_rules if not _PRIVATE_ID_RE.match(r.rule_id))
        if bad:
            raise CompileError(
                "private_ids requires every rule ID to match ^[A-Z]{2,5}-\\d{2,}$; "
                f"invalid IDs: {', '.join(bad[:10])}"
            )

    # Order rules within each register deterministically by (source_file, slice_start)
    # matching handbook register axis order, then rule_id.
    rules_by_reg: dict[str, list[_ParsedRule]] = {reg: [] for reg in cfg.registers}
    for r in all_rules:
        rules_by_reg.setdefault(r.register, []).append(r)

    declared_facets: dict[str, set[str]] = {
        reg: {name for name, _ in cfg.facets.get(reg, ())} for reg in cfg.registers
    }

    when_by_rule: dict[str, list[list[str]]] = {}
    groups: list[dict[str, Any]] = []
    for reg in cfg.registers:
        reg_rules = rules_by_reg.get(reg, [])
        if not reg_rules:
            continue
        # Preserve axis declaration order from config if available.
        axis_order = {p: i for i, p in enumerate(cfg.axes.get(reg, ()))}

        def _sort_key(r: _ParsedRule, _order: dict[str, int] = axis_order) -> tuple[int, str, int]:
            prefix = r.rule_id.split("-", 1)[0]
            return (_order.get(prefix, 999), r.source_file, r.slice_start)

        reg_rules.sort(key=_sort_key)
        units: list[dict[str, Any]] = []
        for r in reg_rules:
            own = f"register:{reg}"
            if r.binds:
                alts = parse_binds(r.binds, where=f"{r.source_file}:{r.line} ({r.rule_id})")
                used = {name for s in alts for name in s}
                unknown = sorted(used - declared_facets.get(reg, set()))
                if unknown:
                    raise CompileError(
                        f"{r.source_file}:{r.line}: {r.rule_id} references undeclared facet(s) "
                        f"{', '.join(unknown)} for register {reg!r}"
                    )
                when = sorted(sorted([own, *(f"facet:{f}" for f in alt)]) for alt in alts)
            else:
                when = [[own]]
            when_by_rule[r.rule_id] = when
            mark_str = f" `{r.mark}`" if r.mark else ""
            rendered = f"- **{r.rule_id}**{mark_str} {r.text}"
            slice_bytes = source_files[r.source_file][r.slice_start : r.slice_end]
            units.append(
                {
                    "id": r.rule_id,
                    "name": r.rule_id,
                    "on": list(_DEFAULT_RULE_EVENTS),
                    "text": rendered,
                    "when": when,
                    "wording": _wording(rendered),
                    "why": {
                        "file": r.source_file,
                        "start": r.slice_start,
                        "end": r.slice_end,
                        "sha256": _sha256(slice_bytes),
                    },
                }
            )
        groups.append(
            {
                "id": f"register:{reg}",
                "name": reg,
                "family": "rules",
                "heads": {"first": "head.first", "more": "head.more", "again": "head.again"},
                "separator": "\n",
                "units": units,
            }
        )

    # Parse and attach stack notes.
    parsed_stacks: dict[str, tuple[str, list[tuple[str, str, int, int, int]]]] = {}
    for sn in stack_notes:
        fname = _source_file_name(sn)
        st_name, entries = _parse_stack_note(sn, fname)
        if st_name in parsed_stacks:
            raise CompileError(f"duplicate stack note for {st_name!r}")
        parsed_stacks[st_name] = (fname, entries)

    bound_regs = [f"register:{r}" for r in cfg.registers if r in cfg.stack_bound_registers]
    if parsed_stacks and not bound_regs:
        raise CompileError("stack notes require at least one register that admits stacks")

    for st_name in sorted(parsed_stacks):
        fname, entries = parsed_stacks[st_name]
        own = f"stack:{st_name}"
        units = []
        seen_in_stack: set[str] = set()
        for rid, body, s_start, s_end, line_no in entries:
            if rid in seen_in_stack:
                raise CompileError(f"{fname}:{line_no}: stack {st_name!r} binds {rid} twice")
            seen_in_stack.add(rid)
            if rid not in when_by_rule:
                raise CompileError(
                    f"{fname}:{line_no}: stack {st_name!r} binds unknown rule {rid!r}"
                )
            _check_no_checkout_path(body, f"{fname}:{line_no} ({st_name}/{rid})")
            rendered = f"## {rid} ({st_name})\n\n{body}"
            slice_bytes = source_files[fname][s_start:s_end]
            units.append(
                {
                    "id": f"{st_name}/{rid}",
                    "name": f"{rid} ({st_name})",
                    "on": list(_DEFAULT_BINDING_EVENTS),
                    "text": rendered,
                    "when": sorted(sorted([own, *alt]) for alt in when_by_rule[rid]),
                    "wording": _wording(rendered),
                    "why": {
                        "file": fname,
                        "start": s_start,
                        "end": s_end,
                        "sha256": _sha256(slice_bytes),
                    },
                }
            )
        if units:
            groups.append(
                {
                    "id": own,
                    "name": st_name,
                    "family": "bindings",
                    "heads": {"first": "head.stack", "more": "head.stack", "again": "head.stack"},
                    "separator": "\n\n",
                    "units": units,
                }
            )

    # Tags in canonical order: registers, stacks, facets.
    facet_needs: dict[str, list[str]] = {}
    for reg in cfg.registers:
        for fname, _ in cfg.facets.get(reg, ()):
            facet_needs.setdefault(fname, []).append(f"register:{reg}")

    tags: list[dict[str, Any]] = [
        {
            "id": f"register:{reg}",
            "kind": "register",
            "name": reg,
            "label": f"register {reg}",
            "needs_one_of": [],
        }
        for reg in cfg.registers
    ]
    for st_name in sorted(parsed_stacks):
        tags.append(
            {
                "id": f"stack:{st_name}",
                "kind": "stack",
                "name": st_name,
                "label": f"stack {st_name}",
                "needs_one_of": list(bound_regs),
            }
        )
    for fname in sorted(facet_needs):
        tags.append(
            {
                "id": f"facet:{fname}",
                "kind": "facet",
                "name": fname,
                "label": f"facet {fname}",
                "needs_one_of": facet_needs[fname],
            }
        )

    facets_out: list[dict[str, str]] = [
        {
            "tag": f"facet:{fname}",
            "name": fname,
            "register": f"register:{reg}",
            "register_name": reg,
            "means": means,
        }
        for reg in cfg.registers
        for fname, means in cfg.facets.get(reg, ())
    ]

    meta_block, texts_out, messages = _build_messages_and_texts(cfg)
    bundle: dict[str, Any] = {
        "schema": SCHEMA_VERSION,
        "events": _DEFAULT_EVENTS,
        "restarts": _DEFAULT_RESTARTS,
        "facts": meta_block["facts"],
        "given": meta_block["given"],
        "tags": tags,
        "facets": facets_out,
        "groups": groups,
        "texts": texts_out,
        "messages": messages,
        "joins": _DEFAULT_JOINS,
    }
    try:
        Bundle(bundle)
    except BundleError as exc:
        raise CompileError(f"compiled bundle failed schema-4 validation: {exc}") from exc

    # Default tags: for a single register with no project markers, deliver it automatically.
    default_tags: list[str] = []
    if not cfg.project_markers and len(cfg.registers) == 1:
        default_tags = [f"register:{cfg.registers[0]}"]

    routing: dict[str, Any] = {
        "default_tags": default_tags,
        "project_markers": {
            k: list(dict.fromkeys(v)) for k, v in sorted(cfg.project_markers.items())
        },
        "path_globs": {k: list(dict.fromkeys(v)) for k, v in sorted(cfg.path_globs.items())},
        "edit_globs": {k: list(dict.fromkeys(v)) for k, v in sorted(cfg.edit_globs.items())},
        "prompt_triggers": {
            k: list(dict.fromkeys(v)) for k, v in sorted(cfg.prompt_triggers.items())
        },
        "private_ids": cfg.private_ids,
        "require_delegation_brief": bool(cfg.require_delegation_brief and facets_out),
        "refusable_tools": list(cfg.refusable_tools),
    }
    if cfg.artifacts_repo:
        routing["artifacts_repo"] = cfg.artifacts_repo

    unit_count = sum(len(g["units"]) for g in groups)
    return CompiledMethods(
        bundle=bundle,
        routing=routing,
        source_files=source_files,
        unit_count=unit_count,
        rule_ids=tuple(sorted(seen_ids)),
        kit_refs=kit_refs,
        file_by_note_id=file_by_note_id,
    )
