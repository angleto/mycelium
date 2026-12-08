"""A migration that bounds how long its upgrade waits for a lock bounds its
downgrade too.

Dropping a column takes the ACCESS EXCLUSIVE lock adding it took, and waits
behind the same readers; a downgrade without the bound queues every query
on the table behind it for as long as the longest reader runs. 0060 shipped
with the bound on the upgrade only (found by the verification of task
b871a510). Checked from 0060 on: fifteen earlier migrations have the same
shape, and rewriting a downgrade that has already run is not this test's
business.
"""

from __future__ import annotations

import ast
import pathlib

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "migrations" / "versions"
FIRST_CHECKED = 60


def _function(tree: ast.Module, source: str, name: str) -> str:
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return ast.get_source_segment(source, node) or ""
    return ""


def _does_nothing(tree: ast.Module, name: str) -> bool:
    """A function whose body is only a docstring and ``pass``: it takes no
    lock, so it has nothing to bound (an irreversible migration's downgrade)."""
    for node in tree.body:
        if isinstance(node, ast.FunctionDef) and node.name == name:
            return all(
                isinstance(stmt, ast.Pass)
                or (isinstance(stmt, ast.Expr) and isinstance(stmt.value, ast.Constant))
                for stmt in node.body
            )
    return False


def _unbounded_downgrades(versions: pathlib.Path) -> list[str]:
    found = []
    for path in sorted(versions.glob("[0-9][0-9][0-9][0-9]_*.py")):
        if int(path.name[:4]) < FIRST_CHECKED:
            continue
        source = path.read_text()
        tree = ast.parse(source)
        upgrade, downgrade = (
            _function(tree, source, "upgrade"),
            _function(tree, source, "downgrade"),
        )
        if (
            "lock_timeout" in upgrade
            and "lock_timeout" not in downgrade
            and not _does_nothing(tree, "downgrade")
        ):
            found.append(path.name)
    return found


def test_a_downgrade_waits_on_the_budget_its_upgrade_waits_on() -> None:
    assert _unbounded_downgrades(VERSIONS) == []


def test_the_check_sees_an_unbounded_downgrade(tmp_path: pathlib.Path) -> None:
    (tmp_path / "0099_example.py").write_text(
        "def upgrade():\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n\n"
        "def downgrade():\n    op.drop_column('t', 'c')\n"
    )
    (tmp_path / "0059_before.py").write_text(
        "def upgrade():\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n\n"
        "def downgrade():\n    pass\n"
    )
    (tmp_path / "0098_irreversible.py").write_text(
        "def upgrade():\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n\n"
        'def downgrade():\n    """Irreversible."""\n    pass\n'
    )
    assert _unbounded_downgrades(tmp_path) == ["0099_example.py"]
