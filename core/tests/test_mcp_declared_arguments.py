"""An argument with a closed set of values declares it, and one check refuses
the rest (task c550cf47).

Thirty arguments of twenty-four tools were published as plain strings and turned
into an enumeration in the tool's body. A value outside the set was answered as
an internal error (``list_tags(kind="x")``: ``'x' is not a valid TagKind``), and
the schema named no value, so the right one was found by trying. Declared in the
signature, the set is in the schema and the argument check refuses the value
before the tool runs, on every surface and with one answer.

Observed failing on 7083185d: all eight.
"""

from __future__ import annotations

import ast
import enum
import importlib
import inspect
import json
import types
import uuid
from collections.abc import Iterator
from dataclasses import dataclass, replace
from typing import Any, get_args

import pytest
from mcp.server.fastmcp.exceptions import ToolError

from mycelium_core.db import admin_session
from mycelium_core.models.annotation import ANNOTATION_DOC_KINDS
from mycelium_core.models.tag import TagKind
from mycelium_core.services import invoice, notes
from mycelium_core.services.auth import signup
from mycelium_mcp import server
from mycelium_mcp.gateway import describe_tools, execute_tool
from mycelium_mcp.server import _PRINCIPAL, AUTH_PARAMS
from mycelium_mcp.server import mcp as registry

_OUTSIDE = "zz-no-such-value"

#: The arguments that were converted in the body, which must stay in the walk:
#: one declared as a string again would leave it and nothing else would notice.
_CONVERTED = {
    "add_dependency": {"type"},
    "count_tasks": {"assignee_kind"},
    "create_budget": {"period_kind"},
    "create_email_account": {"provider"},
    "create_note": {"kind", "index_scope"},
    "create_recurrence": {"freq"},
    "create_tag": {"kind"},
    "create_task": {"necessity", "index_scope"},
    "create_task_note": {"index_scope"},
    "dispatch_tick": {"policy"},
    "executor_create": {"kind"},
    "list_invoices": {"state"},
    "list_tags": {"kind"},
    "list_tasks": {"assignee_kind"},
    "meter_usage": {"basis"},
    "recompute_schedule": {"policy"},
    "set_notification_pref": {"channel"},
    "set_task_schedule": {"schedule_mode", "constraint_kind"},
    "time_report": {"group_by", "agent_mode", "executor_kind"},
    "time_report_by_task": {"agent_mode"},
    "update_budget": {"period_kind"},
    "update_note": {"index_scope"},
    "update_task": {"necessity", "index_scope"},
    "what_can_i_do_now": {"min_necessity"},
}

#: Text compared in the body, or in the service, with the same outcome for the
#: caller: an internal error, a refusal that named no value, or no refusal at
#: all (``list_annotations(kind="x")`` listed nothing, ``search(task_scope="x")``
#: searched the workspace).
_COMPARED = {
    "add_annotation": {"doc_kind"},
    "add_comment_instructions": {"doc_kind"},
    "append_to_note": {"target"},
    "count_annotations": {"doc_kind", "kind"},
    "download_attachment_capability": {"parent_kind"},
    "get_text_block_capability": {"kind"},
    "ingest_sdi_receipt": {"outcome"},
    "list_annotations": {"doc_kind", "kind"},
    "merge_notes": {"strategy"},
    "patch_text_block_capability": {"kind"},
    "propose_suggestion": {"doc_kind"},
    "propose_suggestion_instructions": {"doc_kind"},
    "search": {"task_scope"},
    "set_text_block_capability": {"kind"},
    "upload_attachment_capability": {"parent_kind"},
}


@dataclass(frozen=True)
class _Declared:
    """What a published property says of the text it takes."""

    #: The words of the declaration, each of which a refusal repeats.
    words: tuple[str, ...]
    #: A text it does not take, and whether it is taken inside a list.
    outside: str
    listed: bool = False

    def call(self, key: str) -> dict[str, Any]:
        return {key: [self.outside] if self.listed else self.outside}


def _leaf(schema: dict[str, Any]) -> _Declared | None:
    """The declaration of one type, read from the schema a client is shown and
    not from the check under test. The one place that knows which declarations
    the walks below hold a tool to."""
    listed = schema.get("enum", [schema["const"]] if "const" in schema else [])
    words = tuple(repr(v) for v in listed if isinstance(v, str))
    return _Declared(words, _OUTSIDE) if words else None


def _found(schema: dict[str, Any], root: dict[str, Any]) -> _Declared | None:
    if "$ref" in schema:
        return _found(root["$defs"][schema["$ref"].rsplit("/", 1)[-1]], root)
    for union in ("anyOf", "oneOf", "allOf"):
        for branch in schema.get(union, ()):
            if (found := _found(branch, root)) is not None:
                return found
    if schema.get("type") == "array" and "items" in schema:
        inside = _found(schema["items"], root)
        return replace(inside, listed=True) if inside is not None else None
    return _leaf(schema)


def _declared(schema: dict[str, Any]) -> dict[str, _Declared]:
    """The arguments of a published schema the walks below hold a tool to."""
    return {
        key: found
        for key, prop in schema.get("properties", {}).items()
        if key not in AUTH_PARAMS and (found := _found(prop, schema)) is not None
    }


def _refusal(exc: ToolError) -> dict[str, Any]:
    return dict(json.loads(str(exc))["error"])


async def test_a_value_outside_a_closed_set_is_an_argument_error_that_names_the_set() -> None:
    """Every argument with a closed set, of every tool, on both surfaces. No
    principal is bound: a call the check let through would fail for that."""
    walked = {t.name: _declared(t.parameters) for t in registry._tool_manager.list_tools()}
    for expected in (_CONVERTED, _COMPARED):
        for tool, keys in expected.items():
            assert keys <= set(walked[tool]), (tool, keys - set(walked[tool]))
    assert sum(map(len, _CONVERTED.values())) == 30 and len(_CONVERTED) == 24

    for tool, arguments in walked.items():
        for key, declared in arguments.items():
            call = declared.call(key)
            inner = await execute_tool(name=tool, arguments=call)
            with pytest.raises(ToolError) as caught:
                await registry.call_tool(tool, call)
            for err in (inner["error"], _refusal(caught.value)):
                assert err["code"] == "invalid_arguments", (tool, key, err)
                expected = err["wrong_values"][key]["expected"]
                assert all(w in expected and w in err["detail"] for w in declared.words), err


async def test_the_described_schema_lists_the_values_of_each_closed_set() -> None:
    """As ``describe_tools`` answers it, pruned, which is what an agent reads."""
    expected = {t: _CONVERTED.get(t, set()) | _COMPARED.get(t, set()) for t in _CONVERTED}
    expected |= {t: keys for t, keys in _COMPARED.items() if t not in expected}
    described = {d["name"]: d["inputSchema"] for d in await describe_tools(sorted(expected))}
    for tool, keys in expected.items():
        published = _declared(registry._tool_manager.get_tool(tool).parameters)  # type: ignore[union-attr]
        shown = _declared(described[tool])
        for key in keys:
            assert shown[key] == published[key], (tool, key)
    # A key that may be null still admits it once the union is folded.
    kind = described["list_annotations"]["properties"]["kind"]
    assert kind["type"] == ["string", "null"] and kind["enum"] == ["comment", "suggestion", None]


# --- an argument converted in the body does not come back --------------------


def _resolve(node: ast.expr, names: dict[str, Any]) -> Any:
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.Attribute):
        return getattr(_resolve(node.value, names), node.attr, None)
    return None


def _imported(fn: ast.AST) -> Iterator[tuple[str, Any]]:
    """What a function imports in its own body."""
    for node in ast.walk(fn):
        if isinstance(node, ast.ImportFrom) and node.module:
            module = importlib.import_module(node.module)
            for alias in node.names:
                yield alias.asname or alias.name, getattr(module, alias.name, None)


def _converted_in_body(source: str, names: dict[str, Any]) -> list[tuple[str, str]]:
    """``(function, parameter)`` for each parameter not declared with the
    enumeration its own function turns it into, by calling or indexing it."""
    found = []
    for fn in ast.walk(ast.parse(source)):
        if not isinstance(fn, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        scope = names | dict(_imported(fn))
        declared = {a.arg: a.annotation for a in (*fn.args.args, *fn.args.kwonlyargs)}
        for node in ast.walk(fn):
            if isinstance(node, ast.Call) and len(node.args) == 1:
                target, value = node.func, node.args[0]
            elif isinstance(node, ast.Subscript):
                target, value = node.value, node.slice
            else:
                continue
            kind = _resolve(target, scope)
            if not (isinstance(kind, type) and issubclass(kind, enum.Enum)):
                continue
            for part in ast.walk(value):
                if isinstance(part, ast.Name) and part.id in declared:
                    annotation = declared[part.id]
                    wrote = ast.unparse(annotation) if annotation is not None else ""
                    if kind.__name__ not in wrote:
                        found.append((fn.name, part.id))
    return found


_PLANTED = """
@mcp.tool()
async def planted(token: str, org_id: str, kind: str | None = None) -> dict:
    return await listed(kind=TagKind(kind) if kind else None)

@mcp.tool()
async def planted_local(token: str, org_id: str, assignee: str) -> dict:
    from mycelium_core.models.identity import IdentityKind
    return await listed(kind=IdentityKind(assignee.strip()))

def _helper(word: str) -> object:
    return models.TagKind[word]

@mcp.tool()
async def declared(token: str, org_id: str, kind: TagKind) -> dict:
    return await listed(kind=TagKind(kind))
"""


def test_no_tool_turns_a_plain_string_into_a_closed_set() -> None:
    """The scan is first seen finding a tool planted with the defect, in the
    three ways it can be written, and passing the one that declares its set."""
    names = {"TagKind": TagKind, "models": types.SimpleNamespace(TagKind=TagKind)}
    assert _converted_in_body(_PLANTED, names) == [
        ("planted", "kind"),
        ("planted_local", "assignee"),
        ("_helper", "word"),
    ]
    modules = {inspect.getmodule(inspect.unwrap(t.fn)) for t in registry._tool_manager.list_tools()}
    assert server in modules
    found = {
        m.__name__: hits
        for m in modules
        if m is not None and (hits := _converted_in_body(inspect.getsource(m), vars(m)))
    }
    assert found == {}


def test_no_tool_refuses_with_a_bare_error() -> None:
    """A ``ValueError`` raised in a tool's body is answered as an internal
    error: a refusal is a domain error, with its code. Ten were there."""
    tree = ast.parse(inspect.getsource(server))
    raised = [n.exc for n in ast.walk(tree) if isinstance(n, ast.Raise) and n.exc is not None]
    named = {ast.unparse(e.func if isinstance(e, ast.Call) else e): e.lineno for e in raised}
    assert "NotFoundError" in named and "invalid" in named
    assert {k: v for k, v in named.items() if k in ("ValueError", "TypeError", "KeyError")} == {}


def test_the_sets_written_in_the_signatures_are_the_ones_the_services_take() -> None:
    assert set(get_args(server.AnnotatedDoc)) == ANNOTATION_DOC_KINDS
    assert set(get_args(server.TextBlock)) == set(server._TEXT_BLOCK_ROUTES)
    assert set(get_args(server.AppendTarget)) == notes._APPEND_TARGETS_NOTE
    receipt = registry._tool_manager.get_tool("ingest_sdi_receipt")
    assert receipt is not None
    outcomes = _declared(receipt.parameters)["outcome"].words
    assert set(outcomes) == {repr(o) for o in invoice._RECEIPT_MAP}


# --- the refusals beside it, which no signature can say ----------------------


@pytest.mark.parametrize("tool", ["upload_attachment_instructions", "upload_attachment"])
async def test_an_attachment_names_one_parent(tool: str) -> None:
    async with admin_session() as s:
        r = await signup(
            s,
            email=f"{uuid.uuid4().hex[:10]}@example.test",
            password="pw-strong-123",
            org_name="ClosedSets",
        )
    given: dict[str, Any] = {"filename": "scan.bin"}
    if tool == "upload_attachment":
        given["data_b64"] = "eA=="
    both = {"note_id": str(uuid.uuid4()), "task_id": str(uuid.uuid4())}
    bound = _PRINCIPAL.set((r.user_id, r.org_id, None))
    try:
        for parents in ({}, both):
            answer = await execute_tool(tool, given | parents)
            assert answer["error"]["code"] == "attachment.one_parent", (parents, answer)
        if tool == "upload_attachment":
            answer = await execute_tool(
                tool, given | {"data_b64": "%%", "note_id": both["note_id"]}
            )
            assert answer["error"]["code"] == "operation.invalid_argument", answer
            assert "data_b64" in answer["error"]["detail"]
    finally:
        _PRINCIPAL.reset(bound)
