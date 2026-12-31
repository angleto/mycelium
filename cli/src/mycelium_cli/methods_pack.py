"""Public generic schema-4 methods packager (task df180233).

Compiles a directory of plain markdown notes with YAML frontmatter into a
deterministic schema-4 ``bundle.json``, conformance ``cases.jsonl``,
``routing.json``, ``release.json``, and an uploadable ``.tar.gz`` archive
accepted by ``POST /methods/releases`` and evaluated by
:class:`mycelium_cli.deliverer.MethodsDeliverer`.

Zero dependency on any private handbook repository or grammar.
"""

from __future__ import annotations

import hashlib
import io
import json
import os
import re
import tarfile
from collections.abc import Mapping
from pathlib import Path
from typing import Any, Final, NamedTuple

from agent_harness_adapters.delivery import EventKind
from agent_harness_adapters.evaluator import Bundle, BundleError
from mycelium_cli import methods_store

VALID_EVENTS: Final[frozenset[str]] = frozenset(e.value for e in EventKind)
_ID_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._-]{0,63}$")
_COMMIT_RE = re.compile(r"^[0-9a-f]{40}$")
_VERSION_RE = re.compile(r"^[0-9A-Za-z][0-9A-Za-z.+_-]{0,63}$")


class PackError(ValueError):
    """Raised when generic methods notes or pack options are invalid."""


class GenericRule(NamedTuple):
    path: str
    rule_id: str
    name: str
    register: str
    facet: str | None
    stack: str | None
    on: tuple[str, ...]
    globs: tuple[str, ...]
    body: str


class PackResult(NamedTuple):
    bundle: dict[str, Any]
    routing: dict[str, Any]
    cases_jsonl: str
    release: dict[str, Any]
    archive_bytes: bytes
    bundle_sha256: str
    release_sha256: str
    unit_count: int


def _sha256(data: bytes) -> str:
    return hashlib.sha256(data).hexdigest()


def _strip_quotes(raw: str) -> str:
    if len(raw) >= 2 and raw[0] == raw[-1] and raw[0] in ("'", '"'):
        return raw[1:-1]
    return raw


def _parse_scalar_or_inline_list(value: str, path: str, key: str) -> str | list[str]:
    stripped = value.strip()
    if stripped.startswith("["):
        if not stripped.endswith("]"):
            raise PackError(f"{path}: unclosed inline list for field {key!r}")
        inner = stripped[1:-1].strip()
        if not inner:
            return []
        return [_strip_quotes(item.strip()) for item in inner.split(",") if item.strip()]
    return _strip_quotes(stripped)


def _parse_frontmatter(text: str, path: str) -> tuple[dict[str, Any], str]:
    if not text.startswith("---\n"):
        raise PackError(f"{path}: missing YAML frontmatter opening '---'")
    parts = text.split("\n---\n", 1)
    if len(parts) != 2:
        raise PackError(f"{path}: missing YAML frontmatter closing '---'")
    raw_meta, body = parts[0][4:], parts[1].strip()
    meta: dict[str, Any] = {}
    current_list_key: str | None = None
    for line in raw_meta.splitlines():
        stripped = line.strip()
        if not stripped or stripped.startswith("#"):
            continue
        if stripped.startswith("- "):
            if current_list_key is None:
                raise PackError(f"{path}: unexpected list item in frontmatter: {stripped!r}")
            meta[current_list_key].append(_strip_quotes(stripped[2:].strip()))
            continue
        if ":" not in line:
            raise PackError(f"{path}: malformed YAML frontmatter line: {line!r}")
        key, raw_val = line.split(":", 1)
        key = key.strip()
        if not key:
            raise PackError(f"{path}: empty key in frontmatter")
        raw_val = raw_val.strip()
        if not raw_val:
            meta[key] = []
            current_list_key = key
        else:
            meta[key] = _parse_scalar_or_inline_list(raw_val, path, key)
            current_list_key = None
    if not body:
        raise PackError(f"{path}: rule body must not be empty")
    return meta, body


def _require_str(meta: Mapping[str, Any], key: str, path: str) -> str:
    val = meta.get(key)
    if not isinstance(val, str) or not val.strip():
        raise PackError(f"{path}: missing or invalid string field {key!r}")
    return val.strip()


def _optional_str(meta: Mapping[str, Any], key: str, path: str) -> str | None:
    val = meta.get(key)
    if val is None:
        return None
    if not isinstance(val, str) or not val.strip():
        raise PackError(f"{path}: invalid string field {key!r}")
    return val.strip()


def _parse_str_list(
    meta: Mapping[str, Any], key: str, path: str, *, required: bool
) -> tuple[str, ...]:
    val = meta.get(key)
    if val is None:
        if required:
            raise PackError(f"{path}: missing required list field {key!r}")
        return ()
    if isinstance(val, str):
        items = [val.strip()] if val.strip() else []
    elif isinstance(val, list) and all(isinstance(x, str) and x.strip() for x in val):
        items = [x.strip() for x in val]
    else:
        raise PackError(f"{path}: field {key!r} must be a string or list of strings")
    if required and not items:
        raise PackError(f"{path}: field {key!r} must not be empty")
    return tuple(dict.fromkeys(items))


def _check_safe_rel(rel: str) -> None:
    if not rel or rel.startswith("/") or "\\" in rel:
        raise PackError(f"invalid relative path: {rel!r}")
    parts = rel.split("/")
    if any(p in ("", ".", "..") for p in parts):
        raise PackError(f"invalid path segment: {rel!r}")
    if methods_store.is_reserved_bootstrap_path(rel):
        raise PackError(f"path targets reserved bootstrap prefix: {rel!r}")


def load_rules(source_dir: Path) -> list[GenericRule]:
    """Read and validate every ``*.md`` generic method note under ``source_dir``."""
    if not source_dir.is_dir():
        raise PackError(f"source directory does not exist: {source_dir}")
    root_real = source_dir.resolve()
    rules: list[GenericRule] = []
    seen_ids: set[str] = set()
    for current, dirs, files in os.walk(source_dir, followlinks=False):
        dirs.sort()
        files.sort()
        for name in dirs:
            dpath = Path(current) / name
            if dpath.is_symlink():
                raise PackError(f"symlinks are refused in methods source: {dpath}")
        for name in files:
            fpath = Path(current) / name
            if fpath.is_symlink():
                raise PackError(f"symlinks are refused in methods source: {fpath}")
            rel = fpath.relative_to(source_dir).as_posix()
            _check_safe_rel(rel)
            if not name.endswith(".md"):
                continue
            if not fpath.resolve().is_relative_to(root_real):
                raise PackError(f"path escapes source directory: {rel!r}")
            meta, body = _parse_frontmatter(fpath.read_text(encoding="utf-8"), rel)
            rule_id = _require_str(meta, "id", rel)
            if not _ID_RE.match(rule_id):
                raise PackError(f"{rel}: invalid rule id {rule_id!r}")
            if rule_id in seen_ids:
                raise PackError(f"{rel}: duplicate rule id {rule_id!r}")
            seen_ids.add(rule_id)
            rule_name = _require_str(meta, "name", rel)
            register = _require_str(meta, "register", rel)
            facet = _optional_str(meta, "facet", rel)
            stack = _optional_str(meta, "stack", rel)
            events = _parse_str_list(meta, "on", rel, required=True)
            unknown_events = sorted(set(events) - VALID_EVENTS)
            if unknown_events:
                raise PackError(
                    f"{rel}: unknown event(s) {unknown_events}; valid: {sorted(VALID_EVENTS)}"
                )
            globs = _parse_str_list(meta, "glob", rel, required=False)
            rules.append(
                GenericRule(
                    path=rel,
                    rule_id=rule_id,
                    name=rule_name,
                    register=register,
                    facet=facet,
                    stack=stack,
                    on=events,
                    globs=globs,
                    body=body,
                )
            )
    if not rules:
        raise PackError(f"no *.md method rules found in {source_dir}")
    rules.sort(key=lambda r: (r.register, r.rule_id))
    return rules


def compile_rules(rules: list[GenericRule]) -> tuple[dict[str, Any], dict[str, Any], str]:
    """Compile validated rules into schema-4 ``(bundle, routing, cases_jsonl)``."""
    registers = sorted({r.register for r in rules})
    facets_by_reg: dict[str, set[str]] = {}
    stacks_by_reg: dict[str, set[str]] = {}
    path_globs: dict[str, list[str]] = {}

    for rule in rules:
        if rule.facet:
            facets_by_reg.setdefault(rule.facet, set()).add(rule.register)
            for g in rule.globs:
                tid = f"facet:{rule.facet}"
                bucket = path_globs.setdefault(g, [])
                if tid not in bucket:
                    bucket.append(tid)
        if rule.stack:
            stacks_by_reg.setdefault(rule.stack, set()).add(rule.register)
            for g in rule.globs:
                tid = f"stack:{rule.stack}"
                bucket = path_globs.setdefault(g, [])
                if tid not in bucket:
                    bucket.append(tid)

    tags: list[dict[str, Any]] = [
        {
            "id": f"register:{reg}",
            "kind": "register",
            "name": reg,
            "label": reg.replace("_", " ").title(),
            "needs_one_of": [],
        }
        for reg in registers
    ]
    for facet in sorted(facets_by_reg):
        tags.append(
            {
                "id": f"facet:{facet}",
                "kind": "facet",
                "name": facet,
                "label": facet.replace("_", " ").title(),
                "needs_one_of": [f"register:{r}" for r in sorted(facets_by_reg[facet])],
            }
        )
    for stack in sorted(stacks_by_reg):
        tags.append(
            {
                "id": f"stack:{stack}",
                "kind": "stack",
                "name": stack,
                "label": stack.replace("_", " ").title(),
                "needs_one_of": [f"register:{r}" for r in sorted(stacks_by_reg[stack])],
            }
        )

    facet_entries = [
        {
            "tag": f"facet:{facet}",
            "register": f"register:{reg}",
            "name": facet,
            "register_name": reg,
            "means": f"Applies when working on {facet} files in {reg}.",
        }
        for facet in sorted(facets_by_reg)
        for reg in sorted(facets_by_reg[facet])
    ]

    groups: list[dict[str, Any]] = []
    for reg in registers:
        units: list[dict[str, Any]] = []
        for r in rules:
            if r.register != reg:
                continue
            cond = [f"register:{r.register}"]
            if r.facet:
                cond.append(f"facet:{r.facet}")
            if r.stack:
                cond.append(f"stack:{r.stack}")
            rendered = f"- **{r.rule_id}** ({r.name}) {r.body}"
            units.append(
                {
                    "id": r.rule_id,
                    "name": r.name,
                    "text": rendered,
                    "wording": _sha256(rendered.encode("utf-8")),
                    "when": [sorted(cond)],
                    "on": list(r.on),
                }
            )
        groups.append(
            {
                "id": f"register:{reg}",
                "name": reg,
                "family": reg,
                "heads": {"first": "h_first", "more": "h_more", "again": "h_again"},
                "separator": "\n",
                "units": units,
            }
        )

    bundle: dict[str, Any] = {
        "schema": 4,
        "events": {
            "started": ["start_context"],
            "prompted": ["step_context"],
            "call_asked": ["step_context", "refuse_call"],
            "calls_settled": ["step_context"],
            "asked": ["step_context"],
            "ending": ["refuse_end"],
        },
        "restarts": {
            "startup": "anew",
            "clear": "anew",
            "compaction": "anew",
            "fork": "keep",
            "resume": "keep",
        },
        "facts": {
            "event": ["session", "agent", "startup", "resume", "clear", "compaction", "fork"],
            "given": {},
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
        },
        "given": {},
        "tags": tags,
        "facets": facet_entries,
        "groups": groups,
        "texts": [
            {
                "id": "h_first",
                "on": ["started", "calls_settled"],
                "text": "Methods ({name}):",
                "variables": {"name": [{"own": "name"}]},
            },
            {
                "id": "h_more",
                "on": ["calls_settled"],
                "text": "Additional ({name}):",
                "variables": {"name": [{"own": "name"}]},
            },
            {
                "id": "h_again",
                "on": ["calls_settled"],
                "text": "Updated ({name}):",
                "variables": {"name": [{"own": "name"}]},
            },
        ],
        "messages": [
            {
                "id": "start_msg",
                "on": ["started"],
                "output": "start_context",
                "alone": False,
                "if": [["session", "startup"], ["session", "clear"], ["session", "compaction"]],
                "say": [{"units": True}],
                "next": [],
            },
            {
                "id": "work_msg",
                "on": ["calls_settled"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [{"units": True}],
                "next": [],
            },
            {
                "id": "owed_msg",
                "on": ["prompted", "call_asked", "asked"],
                "output": "step_context",
                "alone": False,
                "if": [["units"]],
                "say": [{"units": True}],
                "next": [],
            },
        ],
        "joins": {"head": "\n", "groups": "\n\n", "messages": "\n\n", "end": "\n"},
    }
    try:
        validated = Bundle(bundle)
    except BundleError as exc:
        raise PackError(f"compiled bundle failed schema-4 validation: {exc}") from exc

    routing: dict[str, Any] = {
        "default_tags": [f"register:{reg}" for reg in registers],
        "path_globs": {k: sorted(v) for k, v in sorted(path_globs.items())},
    }

    from agent_harness_adapters.evaluator import Record, step

    case_lines: list[str] = []
    for r in rules:
        add_tags = [f"register:{r.register}"]
        if r.facet:
            add_tags.append(f"facet:{r.facet}")
        if r.stack:
            add_tags.append(f"stack:{r.stack}")
        event = r.on[0]
        facts = ["session", "startup"] if event == "started" else []
        said = step(validated, Record(), event=event, add=add_tags, facts=facts)
        case_lines.append(
            json.dumps(
                {
                    "kind": "delivery",
                    "about": f"{r.rule_id} delivered on {event}",
                    "steps": [
                        {
                            "event": event,
                            "add": sorted(add_tags),
                            "facts": facts,
                            "said": [
                                {
                                    "output": s.output,
                                    "chars": len(s.text),
                                    "sha256": _sha256(s.text.encode("utf-8")),
                                    "text": s.text,
                                }
                                for s in said
                            ],
                        }
                    ],
                },
                sort_keys=True,
            )
        )
    cases_jsonl = "\n".join(case_lines) + "\n"
    return bundle, routing, cases_jsonl


def pack_directory(
    source_dir: Path,
    *,
    lock_bytes: bytes,
    version: str,
    commit: str,
    lock_name: str = "lock.json",
) -> PackResult:
    """Pack generic notes + lock into a schema-4 release archive ready for upload."""
    if not _VERSION_RE.match(version):
        raise PackError(f"invalid version string: {version!r}")
    if not _COMMIT_RE.match(commit):
        raise PackError(f"commit must be a 40-char lowercase hex SHA, got {commit!r}")
    _check_safe_rel(lock_name)
    try:
        json.loads(lock_bytes.decode("utf-8"))
    except (UnicodeDecodeError, ValueError) as exc:
        raise PackError(f"invalid lock JSON: {exc}") from exc

    rules = load_rules(source_dir)
    bundle, routing, cases_jsonl = compile_rules(rules)
    bundle_bytes = (json.dumps(bundle, indent=2, sort_keys=True) + "\n").encode("utf-8")
    routing_bytes = (json.dumps(routing, indent=2, sort_keys=True) + "\n").encode("utf-8")
    cases_bytes = cases_jsonl.encode("utf-8")

    bundle_sha = _sha256(bundle_bytes)
    cases_sha = _sha256(cases_bytes)
    lock_sha = _sha256(lock_bytes)

    release: dict[str, Any] = {
        "format": 1,
        "version": version,
        "commit": commit,
        "bundle": {"path": "bundle.json", "schema": 4, "sha256": bundle_sha},
        "cases": {"path": "cases.jsonl", "schema": 4, "sha256": cases_sha},
        "lock": {"path": lock_name, "schema": 2, "sha256": lock_sha},
        "secret_examples": [],
    }
    release_bytes = (json.dumps(release, indent=2, sort_keys=True) + "\n").encode("utf-8")
    release_sha = _sha256(release_bytes)

    payloads = {
        "bundle.json": bundle_bytes,
        "cases.jsonl": cases_bytes,
        "routing.json": routing_bytes,
        lock_name: lock_bytes,
        "release.json": release_bytes,
    }
    buf = io.BytesIO()
    with tarfile.open(fileobj=buf, mode="w:gz") as tar:
        for path in sorted(payloads):
            data = payloads[path]
            info = tarfile.TarInfo(path)
            info.size = len(data)
            info.mode = 0o644
            tar.addfile(info, io.BytesIO(data))
    return PackResult(
        bundle=bundle,
        routing=routing,
        cases_jsonl=cases_jsonl,
        release=release,
        archive_bytes=buf.getvalue(),
        bundle_sha256=bundle_sha,
        release_sha256=release_sha,
        unit_count=len(rules),
    )


__all__ = [
    "VALID_EVENTS",
    "GenericRule",
    "PackError",
    "PackResult",
    "compile_rules",
    "load_rules",
    "pack_directory",
]
