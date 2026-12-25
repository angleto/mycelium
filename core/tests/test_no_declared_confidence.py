"""No text asks a model how sure it is (task e482a26c).

A level a model declares about its own answer reads as a measurement and is not
one until it is calibrated against real outcomes, so nothing asks for it: what
is asked for is the evidence. A confidence the code computes is another matter
and stays: the garden's classifier derives one from the structure of the graph,
and an adjudication from why its debate stopped.

Both tests were seen finding the defect on 983e654b: the write hint of
``whoami`` (``confidence: <high|medium|low, and why>``), the extraction prompt
of the knowledge graph (``"confidence": 0.0`` in the shape it asks for), the
line that read it back, and the field ``kg_neighbors`` answered it in.
"""

from __future__ import annotations

import ast
import json
import re
from pathlib import Path

from mycelium_core.services import kg
from mycelium_mcp.gateway import describe_tools, gateway
from mycelium_mcp.server import mcp as registry

ROOT = Path(__file__).resolve().parents[2]
_ASKS = re.compile(r"confidence|certainty|how (?:sure|certain)", re.IGNORECASE)

#: String literals that carry the word for a value the code computes.
_COMPUTED = {
    "core/src/mycelium_core/services/adjudication.py": {"confidence"},
}


def _literals(source: str) -> list[str]:
    """Every string literal of a module that is not a docstring: a prompt, a
    hint, a message, a key of an answer."""
    tree = ast.parse(source)
    docstrings = {
        id(node.body[0].value)
        for node in ast.walk(tree)
        if isinstance(node, ast.Module | ast.ClassDef | ast.FunctionDef | ast.AsyncFunctionDef)
        and node.body
        and isinstance(node.body[0], ast.Expr)
    }
    return [
        node.value
        for node in ast.walk(tree)
        if isinstance(node, ast.Constant)
        and isinstance(node.value, str)
        and id(node) not in docstrings
    ]


def test_no_prompt_hint_or_answer_carries_a_declared_confidence() -> None:
    assert [t for t in _literals('x = "confidence: <high>"') if _ASKS.search(t)]
    found: dict[str, set[str]] = {}
    read = 0
    for package in ("agent-harness-adapters", "core", "api", "mcp", "worker", "cli"):
        for module in (ROOT / package / "src").rglob("*.py"):
            read += 1
            hits = {t for t in _literals(module.read_text()) if _ASKS.search(t)}
            if hits:
                found[module.relative_to(ROOT).as_posix()] = hits
    assert read > 300
    assert found == _COMPUTED


async def test_no_tool_asks_for_a_confidence() -> None:
    """The texts a client is served: instructions, descriptions, schemas. The
    word stays where the garden says what it computed (``garden_classify``) and
    why it does not show it (``list_link_proposals``), never in an argument."""
    names = [t.name for t in registry._tool_manager.list_tools()]
    tools = await describe_tools([*names, "execute_tool"])
    assert len(tools) > 300
    texts = {
        "server instructions": (gateway.instructions or "") + (registry.instructions or ""),
        "extraction prompt": kg._EXTRACT_SYSTEM,
        **{t["name"]: t["description"] for t in tools},
    }
    assert {name for name, text in texts.items() if _ASKS.search(text)} == {
        "garden_classify",
        "list_link_proposals",
    }
    assert not [t["name"] for t in tools if _ASKS.search(json.dumps(t.get("inputSchema", {})))]
