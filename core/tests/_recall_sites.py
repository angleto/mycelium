"""Who recalls from the memory, read from the code (docs/adr/0135).

``retrieve_with_meta`` is the one door of the retrieval pipeline. Every
function that calls it, or calls a function that does, either records what it
gives (``memory_exposures.served``) or hands it to its own callers, and then
the question is theirs. Followed up to the functions nobody calls by name (a
tool, a route, an operation), which must have answered it.
"""

from __future__ import annotations

import ast
import pathlib
from collections.abc import Container, Iterable

ROOT = pathlib.Path(__file__).resolve().parents[2]
PACKAGES = ("core", "mcp", "api", "worker", "cli")
#: Module and function.
Function = tuple[str, str]

PIPELINE: Function = ("mycelium_core.services.memory", "retrieve_with_meta")
RECORDS: Function = ("mycelium_core.services.memory_exposures", "served")


def _modules() -> dict[str, ast.Module]:
    found = {}
    for package in PACKAGES:
        src = ROOT / package / "src"
        for path in src.rglob("*.py"):
            parts = path.relative_to(src).with_suffix("").parts
            name = ".".join(parts[:-1] if parts[-1] == "__init__" else parts)
            found[name] = ast.parse(path.read_text())
    return found


def _imports(nodes: Iterable[ast.AST]) -> dict[str, tuple[str, str | None]]:
    """What each imported name is: a module, or a member of one."""
    names: dict[str, tuple[str, str | None]] = {}
    for node in nodes:
        if isinstance(node, ast.ImportFrom) and node.module and node.level == 0:
            for a in node.names:
                names[a.asname or a.name] = (node.module, a.name)
        elif isinstance(node, ast.Import):
            for a in node.names:
                names[a.asname or a.name] = (a.name, None)
    return names


def _called(
    f: ast.expr, module: str, names: dict[str, tuple[str, str | None]], modules: Container[str]
) -> Function | None:
    if isinstance(f, ast.Name):
        of, member = names.get(f.id, (module, f.id))
        return (of, member) if member else None
    if isinstance(f, ast.Attribute) and isinstance(f.value, ast.Name) and f.value.id in names:
        of, member = names[f.value.id]
        whole = f"{of}.{member}" if member else of
        return (whole, f.attr) if whole in modules else None
    return None


def calls() -> dict[Function, set[Function]]:
    """What every function of the source calls, by module and name."""
    modules = _modules()
    out: dict[Function, set[Function]] = {}
    for module, tree in modules.items():
        of_module = _imports(tree.body)
        for scope in [tree, *(n for n in tree.body if isinstance(n, ast.ClassDef))]:
            for node in scope.body:
                if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                    names = of_module | _imports(ast.walk(node))
                    out.setdefault((module, node.name), set()).update(
                        f
                        for n in ast.walk(node)
                        if isinstance(n, ast.Call)
                        and (f := _called(n.func, module, names, modules)) is not None
                    )
    return out


def recall_sites(stop: set[Function]) -> tuple[set[Function], set[Function], set[Function]]:
    """The functions that record what they recall, those of ``stop`` that
    recall, and the ones that recall and that nothing answers for."""
    graph = calls()
    recording: set[Function] = set()
    stopped: set[Function] = set()
    unanswered: set[Function] = set()
    seen = {PIPELINE}
    todo = [PIPELINE]
    while todo:
        callee = todo.pop()
        callers = {f for f, called in graph.items() if callee in called and f not in seen}
        if not callers and not any(callee in called for called in graph.values()):
            unanswered.add(callee)
        for f in callers:
            seen.add(f)
            if f in stop:
                stopped.add(f)
            elif RECORDS in graph[f]:
                recording.add(f)
            else:
                todo.append(f)
    return recording, stopped, unanswered
