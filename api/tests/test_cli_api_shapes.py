"""The CLI reads the API in the shapes it was written for (offline).

``GET /notes`` became a page (``{"items": [...], "next_cursor": ...}``) while
the CLI still indexed it as an array, and ``mycelium note list`` crashed on
production (2026-12-05). Nothing joined the two: the CLI's tests stub the
server, and the API's tests do not know what the CLI reads.

This test reads, from the CLI's source, every path it GETs, and from the API's
own OpenAPI document (``app.openapi()``, no database) the shape each answers
in. A path read through ``list_rows``, ``resolve_id`` or a completion must be
an array or a page. Every other path is pinned below: a change of its shape
fails here, in the change that made it, and the fix is to update the CLI with
the table.
"""

from __future__ import annotations

import pathlib
import re
from typing import Any

from mycelium_api.main import app

CLI_SRC = pathlib.Path(__file__).resolve().parents[2] / "cli" / "src" / "mycelium_cli"

#: The shape of the 200 answer of every path the CLI GETs directly.
PINNED: dict[str, str] = {
    "/agent/self": "object",
    "/annotations": "array",
    "/auth/me": "object",
    "/billing/model-configuration": "object",
    "/buildinfo": "object",
    "/clients": "array",
    "/dependencies": "array",
    "/dependencies/ended": "page",
    "/graph": "object",
    "/invoices": "array",
    "/memory/recall": "array",
    "/mfa/status": "object",
    "/notifications": "array",
    "/projects": "array",
    "/readyz": "object",
    "/schedule": "array",
    "/sessions": "object",
    "/sessions/start-context": "object",
    "/tags": "array",
    "/tasks": "array",
    "/tasks/checks": "array",
    "/tasks/contract": "object",
    "/tasks/contract-history": "object",
    "/tasks/decisions": "object",
    "/tasks/escalations": "object",
    "/tasks/escape-rates": "array",
    "/tasks/handoff": "object",
    "/tasks/leases": "array",
    "/tasks/waiting-for-person": "object",
    "/tasks/workers": "array",
    "/time/entries": "array",
    "/time/report": "array",
    "/time/running": "array",
    "/today": "object",
    "/workflows": "array",
    "/workspaces": "array",
}

_GET = re.compile(r'(?:c\.get\(\s*|read_object\(\s*c,\s*)"(/[^"{]*)"')
_AS_LIST = re.compile(
    r'(?:list_rows\(\s*c,\s*"(/[^"{]*)"|endpoint="(/[^"{]*)"|_complete\("(/[^"{]*)")'
)


def _cli_paths() -> tuple[set[str], set[str]]:
    direct: set[str] = set()
    as_list: set[str] = set()
    for f in CLI_SRC.rglob("*.py"):
        src = f.read_text(encoding="utf-8")
        direct.update(_GET.findall(src))
        for groups in _AS_LIST.findall(src):
            as_list.update(g for g in groups if g)
    return direct, as_list


def _shape(doc: dict[str, Any], path: str) -> str:
    op = doc["paths"][path]["get"]
    schema = op["responses"]["200"]["content"]["application/json"]["schema"]
    while "$ref" in schema:
        schema = doc["components"]["schemas"][schema["$ref"].rsplit("/", 1)[1]]
    if schema.get("type") == "array":
        return "array"
    props = schema.get("properties") or {}
    if props.get("items", {}).get("type") == "array" and "next_cursor" in props:
        return "page"
    return "object"


def test_every_path_the_cli_reads_as_a_list_is_an_array_or_a_page() -> None:
    doc = app.openapi()
    _direct, as_list = _cli_paths()
    assert as_list, "the CLI reads no list: the patterns above no longer match its source"
    wrong = {p: _shape(doc, p) for p in as_list if _shape(doc, p) not in ("array", "page")}
    assert not wrong, f"read as a list by the CLI, answered as an object: {wrong}"


def test_every_path_the_cli_gets_directly_keeps_its_shape() -> None:
    doc = app.openapi()
    direct, _as_list = _cli_paths()
    seen = {p: _shape(doc, p) for p in sorted(direct)}
    assert seen == PINNED, (
        "a path the CLI GETs changed shape, or the CLI reads a new one: update the CLI "
        f"where it reads it, then this table. Now: {seen}"
    )
