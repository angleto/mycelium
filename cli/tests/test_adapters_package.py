"""``agent-harness-adapters`` is a package of its own (docs/adr/0134 decision
10): the standard library is all it needs, ``mycelium_cli`` is not something it
reaches for, and what the server and the CLI both say of a host is written in it
once.

A hook imports it on every tool call of every session, so one import added at
the top of a module here is paid in every session on the machine; and one that
is only lazy would fail where the package is installed without it. The first is
seen by running the package with nothing else on the path, the second by reading
every import there is.
"""

from __future__ import annotations

import ast
import json
import subprocess
import sys
import tomllib
from pathlib import Path

import agent_harness_adapters
import mycelium_core.models.agent_session as core_sessions
from agent_harness_adapters import vocabulary
from mycelium_cli.cmds import session as session_cmd

ROOT = Path(__file__).resolve().parents[2]
PACKAGE = Path(agent_harness_adapters.__file__).parent
NAME = PACKAGE.name


def _imported(path: Path) -> set[str]:
    """Every module a file names in an import, wherever the import stands."""
    names: set[str] = set()
    for node in ast.walk(ast.parse(path.read_text(encoding="utf-8"))):
        if isinstance(node, ast.Import):
            names.update(alias.name for alias in node.names)
        elif isinstance(node, ast.ImportFrom):
            assert node.level == 0, f"{path.name} imports relatively: name the module"
            names.add(node.module or "")
    return names


def test_the_package_imports_the_standard_library_and_itself() -> None:
    files = sorted(PACKAGE.rglob("*.py"))
    assert {"vocabulary.py", "claude_code.py", "agy.py"} <= {f.name for f in files}
    foreign = {
        f"{path.relative_to(PACKAGE)}: {name}"
        for path in files
        for name in _imported(path)
        if name.split(".")[0] not in sys.stdlib_module_names | {NAME}
    }
    assert foreign == set()
    project = tomllib.loads((ROOT / "agent-harness-adapters/pyproject.toml").read_text())
    assert project["project"]["dependencies"] == []


def test_the_vocabulary_imports_nothing_else_of_the_package() -> None:
    """The server takes it alone, and takes no adapter with it."""
    assert {n for n in _imported(PACKAGE / "vocabulary.py") if n.startswith(NAME)} == set()


def test_the_adapters_run_where_the_cli_is_not_installed() -> None:
    """No site directory at all, so neither the CLI nor any distribution is
    there to be imported by mistake, and each adapter answers."""
    program = f"""
import json, sys
sys.path.insert(0, {str(PACKAGE.parent)!r})
from {NAME} import discovery
found = discovery.discover_hosts(entry_points_group=None)
print(json.dumps({{
    "errors": [e.error for e in found.errors],
    "hooks": {{h: sorted(a.hooks_config("report")) for h, a in found.adapters.items()}},
    "cli": any(m.split(".")[0] == "mycelium_cli" for m in sys.modules),
}}))
"""
    run = subprocess.run(  # noqa: S603  # this interpreter and our own text, no shell
        [sys.executable, "-I", "-S", "-c", program],
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert run.returncode == 0, run.stderr
    said = json.loads(run.stdout)
    assert said["errors"] == []
    assert set(said["hooks"]) == {h.value for h in vocabulary.HostId}
    assert all(said["hooks"].values())
    assert said["cli"] is False


def test_the_capabilities_are_written_once() -> None:
    """The server and the CLI had a copy each, kept equal by a test."""
    one = vocabulary.HostCapability
    assert vars(core_sessions)["HostCapability"] is one
    assert vars(session_cmd)["HostCapability"] is one
    trees = ("agent-harness-adapters", "core", "api", "mcp", "worker", "sdi-inbound", "cli")
    written = [
        str(path.relative_to(ROOT))
        for tree in trees
        for path in sorted((ROOT / tree / "src").rglob("*.py"))
        if "class HostCapability(" in path.read_text(encoding="utf-8")
    ]
    assert written == ["agent-harness-adapters/src/agent_harness_adapters/vocabulary.py"]
