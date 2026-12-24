"""A migration that bounds how long its upgrade waits for a lock bounds its
downgrade too.

Dropping a column takes the ACCESS EXCLUSIVE lock adding it took, and waits
behind the same readers; a downgrade without the bound queues every query
on the table behind it for as long as the longest reader runs. 0060 shipped
with the bound on the upgrade only (found by the verification of task
b871a510). Checked from 0060 on: fifteen earlier migrations have the same
shape, and rewriting a downgrade that has already run is not this test's
business.

A migration that takes a lock writers or readers wait behind bounds it in
both directions, whether or not the other one does. The rule above sees only
the migrations that set a limit, so one that set none passed: the first
version of 0134 did, and with one reader's transaction open its upgrade was
still waiting after 40 s, with every later reader of the leases behind it.
Checked from 0115 on, where nothing is excepted: from 0060 to 0114 six
migrations take such a lock with no limit (0074, 0077, 0092, 0094, 0097 and
0100), all of them released. 0115 was the seventh until task 501502c3. The
locks are read off the statements the file spells out, so one taken by a
function of the package is not seen.
"""

from __future__ import annotations

import ast
import pathlib
import re

VERSIONS = pathlib.Path(__file__).resolve().parents[1] / "migrations" / "versions"
FIRST_CHECKED = 60
FIRST_BOUNDED = 115

# The operations and the statements that lock a table others use: against
# writers at least (an index not built concurrently, a trigger, a foreign key
# of a new table on the one it names), most against readers too. Replacing a
# function or granting a privilege locks no table.
_LOCKING_OPS = re.compile(
    r"\bop\.(add_column|drop_column|alter_column|create_table|drop_table|rename_table"
    r"|create_index|drop_index|create_\w+_constraint|create_foreign_key|create_primary_key"
    r"|drop_constraint|batch_alter_table)\("
)
_LOCKING_SQL = re.compile(
    r"\b(ALTER\s+TABLE|CREATE\s+TABLE|DROP\s+TABLE|TRUNCATE|LOCK\s+TABLE|(CREATE|ALTER|DROP)\s+POLICY"
    r"|CREATE\s+(OR\s+REPLACE\s+)?(CONSTRAINT\s+)?TRIGGER|DROP\s+TRIGGER"
    r"|(CREATE\s+(UNIQUE\s+)?|DROP\s+)INDEX(?!\s+CONCURRENTLY))\b",
    re.IGNORECASE,
)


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


def _what_it_runs(tree: ast.Module, name: str) -> str:
    """The code of ``name`` and of every function and constant of the module
    it reaches, without their docstrings."""
    parts: dict[str, ast.stmt] = {}
    for node in tree.body:
        if isinstance(node, ast.FunctionDef):
            parts[node.name] = node
        elif isinstance(node, ast.Assign | ast.AnnAssign):
            targets = node.targets if isinstance(node, ast.Assign) else [node.target]
            parts.update({t.id: node for t in targets if isinstance(t, ast.Name)})
    reached: set[str] = set()
    todo, code = [name], []
    while todo:
        part = parts.get(todo.pop())
        if part is None or ast.unparse(part) in reached:
            continue
        reached.add(ast.unparse(part))
        if isinstance(part, ast.FunctionDef) and ast.get_docstring(part) is not None:
            part.body = part.body[1:] or [ast.Pass()]
        code.append(ast.unparse(part))
        todo += [n.id for n in ast.walk(part) if isinstance(n, ast.Name)]
    return "\n".join(code)


def _unbounded_locks(versions: pathlib.Path) -> list[tuple[str, str]]:
    found = []
    for path in sorted(versions.glob("[0-9][0-9][0-9][0-9]_*.py")):
        if int(path.name[:4]) < FIRST_BOUNDED:
            continue
        for direction in ("upgrade", "downgrade"):
            code = _what_it_runs(ast.parse(path.read_text()), direction)
            locks = _LOCKING_OPS.search(code) or _LOCKING_SQL.search(code)
            if locks and "lock_timeout" not in code:
                found.append((path.name, direction))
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


def test_a_migration_that_locks_a_table_waits_for_it_on_a_budget() -> None:
    assert _unbounded_locks(VERSIONS) == []


def test_the_check_sees_a_lock_with_no_budget(tmp_path: pathlib.Path) -> None:
    (tmp_path / "0114_before.py").write_text("def upgrade():\n    op.add_column('t', c)\n")
    (tmp_path / "0116_neither.py").write_text(
        "def upgrade():\n    op.add_column('t', c)\n\n"
        "def downgrade():\n    op.drop_column('t', 'c')\n"
    )
    (tmp_path / "0117_through_a_constant_and_a_function.py").write_text(
        "ADD = 'alter  table t ADD COLUMN c int'\n\n"
        "def _add():\n    op.execute(ADD)\n\n"
        "def upgrade():\n    _add()\n\n"
        'def downgrade():\n    """ALTER TABLE is only named here."""\n'
    )
    (tmp_path / "0118_bounded.py").write_text(
        "def _budget():\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n\n"
        "def upgrade():\n    _budget()\n    op.add_column('t', c)\n\n"
        "def downgrade():\n    _budget()\n    op.drop_column('t', 'c')\n"
    )
    (tmp_path / "0119_no_table.py").write_text(
        "def upgrade():\n    op.execute('CREATE OR REPLACE FUNCTION f() RETURNS int')\n"
        "    op.execute('CREATE INDEX CONCURRENTLY i ON t (c)')\n\n"
        "def downgrade():\n    pass\n"
    )
    assert _unbounded_locks(tmp_path) == [
        ("0116_neither.py", "upgrade"),
        ("0116_neither.py", "downgrade"),
        ("0117_through_a_constant_and_a_function.py", "upgrade"),
    ]
