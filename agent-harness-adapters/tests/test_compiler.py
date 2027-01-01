"""Tests for the shared public schema-4 methods compiler."""

from __future__ import annotations

import json
import tarfile
from pathlib import Path

import pytest

from agent_harness_adapters.compiler import (
    MAX_PLAIN_RULE_BYTES,
    CompileError,
    SourceNote,
    SourcePart,
    compile_source,
    parse_binds,
)
from agent_harness_adapters.evaluator import Bundle, Record, step


def _note(
    note_id: str,
    title: str,
    role: str,
    body: str,
    *,
    path_hint: str | None = None,
) -> SourceNote:
    import hashlib

    sha = hashlib.sha256(body.encode("utf-8")).hexdigest()
    return SourceNote(
        note_id=note_id,
        title=title,
        role=role,  # type: ignore[arg-type]
        parts=(SourcePart(id=f"{note_id}-p1", version=1, body=body, sha256=sha),),
        path_hint=path_hint,
    )


def test_marco_plain_note_compiles_to_one_always_on_unit() -> None:
    note = _note(
        "11111111-1111-4111-8111-111111111111",
        "Keep diffs small",
        "rules",
        "Always keep pull requests focused on one logical change with tests.",
    )
    compiled = compile_source([note])
    assert compiled.unit_count == 1
    assert compiled.routing["default_tags"] == ["register:default"]
    assert compiled.routing["require_delegation_brief"] is False
    # Default neutral texts never mention "engineering handbook".
    for tx in compiled.bundle["texts"]:
        assert "engineering handbook" not in tx["text"].lower()
    # Evaluator delivers the rule on startup cleanly.
    bundle = Bundle(compiled.bundle)
    said = step(
        bundle, Record(), event="started", add=["register:default"], facts=["session", "startup"]
    )
    assert said
    assert "Keep diffs small" in said[0].text or "pull requests" in said[0].text
    # Offline rationale slice digest matches source file bytes.
    unit = compiled.bundle["groups"][0]["units"][0]
    why = unit["why"]
    raw = compiled.source_files[why["file"]][why["start"] : why["end"]]
    import hashlib

    assert hashlib.sha256(raw).hexdigest() == why["sha256"]


def test_plain_note_over_4kb_or_with_h2_only_is_refused() -> None:
    big = _note(
        "22222222-2222-4222-8222-222222222222",
        "Big note",
        "rules",
        "x" * (MAX_PLAIN_RULE_BYTES + 1),
    )
    with pytest.raises(CompileError, match="4096"):
        compile_source([big])

    open_q = _note(
        "33333333-3333-4333-8333-333333333333",
        "Questioni aperte",
        "rules",
        "## First question\n\nSome prose.\n\n## Second question\n\nMore prose.\n",
    )
    with pytest.raises(CompileError, match="Questioni aperte"):
        compile_source([open_q])

    conventions = _note(
        "44444444-4444-4444-8444-444444444444",
        "Convenzioni",
        "rules",
        "### <ID>: Template\n\n**Rule.** Example.\n",
    )
    with pytest.raises(CompileError, match="Convenzioni"):
        compile_source([conventions])


def test_structured_rules_when_alias_and_stack_binding() -> None:
    cfg = _note(
        "cfg-1",
        "Facets",
        "config",
        "## software\n\n- **surface**: caller-facing\n- **persistence**: stored state\n",
        path_hint="facets.md",
    )
    rules = _note(
        "r-1",
        "Security",
        "rules",
        (
            "### validate-inputs: Validate inputs\n\n"
            "**Rule.** MUST validate all caller inputs.\n"
            "**Applies.** all\n"
            "**When.** surface | persistence\n"
            "**Kit.** baseline/validate.py\n\n"
            "**Decided by.** Opaque rationale prose.\n"
        ),
        path_hint="why/30-security.md",
    )
    stack = _note(
        "s-1",
        "Python",
        "stack",
        "### validate-inputs (python)\n\nUse pydantic strict models.\n",
        path_hint="stacks/python.md",
    )
    compiled = compile_source([cfg, rules, stack])
    assert compiled.unit_count == 2
    assert compiled.kit_refs == {"validate-inputs": ["baseline/validate.py"]}
    rule_unit = next(
        u for g in compiled.bundle["groups"] for u in g["units"] if u["id"] == "validate-inputs"
    )
    assert "`all`" in rule_unit["text"]
    assert "Opaque rationale" not in rule_unit["text"]
    assert rule_unit["when"] == [
        ["facet:persistence", "register:software"],
        ["facet:surface", "register:software"],
    ]
    bind_unit = next(
        u
        for g in compiled.bundle["groups"]
        for u in g["units"]
        if u["id"] == "python/validate-inputs"
    )
    assert bind_unit["when"] == [
        ["facet:persistence", "register:software", "stack:python"],
        ["facet:surface", "register:software", "stack:python"],
    ]


def test_private_ids_guard_and_checkout_path_refusal() -> None:
    cfg = _note("cfg-1", "Opts", "config", "private_ids: true\n")
    bad_rule = _note("r-1", "Short", "rules", "### sql: Index keys\n\n**Rule.** Add indexes.\n")
    with pytest.raises(CompileError, match="private_ids"):
        compile_source([cfg, bad_rule])

    rid_ok = "ZX" + "-01"
    rid_leak = "ZX" + "-02"
    good_rule = _note(
        "r-2", "Good", "rules", f"### {rid_ok}: Index keys\n\n**Rule.** Add indexes.\n"
    )
    compiled = compile_source([cfg, good_rule])
    assert compiled.routing["private_ids"] is True

    path_leak = _note(
        "r-3",
        "Leak",
        "rules",
        f"### {rid_leak}: Bad path\n\n"
        "**Rule.** Read ~/.local/share/engineering-handbook/RULES.md.\n",
    )
    with pytest.raises(CompileError, match="local checkout path"):
        compile_source([path_leak])


def test_binds_parser_handles_dnf_and_caps_dos_expansion() -> None:
    alts = parse_binds("surface & (pii | authz)")
    assert alts == [frozenset({"authz", "surface"}), frozenset({"pii", "surface"})]
    # Redundant branch eliminated by DNF minimization.
    assert parse_binds("surface | (surface & pii)") == [frozenset({"surface"})]
    # Exponential blow-up refused.
    huge = " & ".join(f"(a{i} | b{i})" for i in range(6))
    with pytest.raises(CompileError, match="alternatives"):
        parse_binds(huge)


def test_determinism_and_optional_parity() -> None:
    import os

    lock_env = os.environ.get("MYCELIUM_PARITY_LOCK")
    tar_env = os.environ.get("MYCELIUM_PARITY_TAR")
    tree_env = os.environ.get("MYCELIUM_PARITY_TREE")
    if not (lock_env and tar_env and tree_env):
        pytest.skip("set MYCELIUM_PARITY_{LOCK,TAR,TREE} to run reference parity check")

    lock_path = Path(lock_env)
    tar_path = Path(tar_env)
    hb_root = Path(tree_env)
    lock = json.loads(lock_path.read_text(encoding="utf-8"))
    config_paths = {"why/registers.md", "facets.md", "install/paths.txt", "install/texts.md"}
    excluded = {
        "GLOSSARY.md",
        "MAINTENANCE.md",
        "OPEN-QUESTIONS.md",
        "why/00-conventions.md",
        "why/bands.md",
        "why/coverage.md",
        "install/reference/instruments.md",
        "install/reference/new-rule.md",
        "install/reference/tool-gaps.md",
    }
    notes = []
    for rel, entry in sorted(lock["files"].items()):
        if rel in excluded:
            continue
        if rel in config_paths:
            role = "config"
        elif rel.startswith("stacks/"):
            role = "stack"
        else:
            role = "rules"
        body = (hb_root / rel).read_text(encoding="utf-8")
        if rel == "install/texts.md":
            prefix = "~/.local/share/engineering-handbook"
            body = (
                body.replace(f"{prefix}/tools/rules.py", "mycelium methods rules")
                .replace(f"{prefix}/why/", "mycelium methods why <ID>")
                .replace(f"{prefix}/RULES.md", "mycelium methods rules")
                .replace(f"{prefix}/tools/seh.py register", "mycelium methods init")
                .replace(f"{prefix}/checks/check_handbook.py --check", "mycelium methods status")
                .replace(f"{prefix}/stacks/", "your stack notes")
                .replace(f"{prefix}/", "your methods notes")
            )
        notes.append(_note(entry["note"], rel, role, body, path_hint=rel))

    c1 = compile_source(notes)
    c2 = compile_source(list(reversed(notes)))
    assert c1.bundle == c2.bundle
    assert c1.routing == c2.routing

    with tarfile.open(tar_path) as t:
        member = t.extractfile("bundle.json")
        assert member is not None
        ref = json.loads(member.read())

    ref_units = {u["id"]: u for g in ref["groups"] for u in g["units"]}
    new_units = {u["id"]: u for g in c1.bundle["groups"] for u in g["units"]}
    assert ref_units.keys() == new_units.keys()
    for uid, ru in ref_units.items():
        assert new_units[uid]["when"] == ru["when"], uid
        assert new_units[uid]["text"] == ru["text"], uid
    assert sorted(x["id"] for x in ref["tags"]) == sorted(x["id"] for x in c1.bundle["tags"])
