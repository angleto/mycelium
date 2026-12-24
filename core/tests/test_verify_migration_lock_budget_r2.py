"""What the rule on lock waits lets through (second check of task dbd0d3df).

The rule holds for every migration there is: run one by one up and down from
0115 to 0134 with the locks read from ``pg_locks``, 115 strong locks were
taken on tables already there and none with ``lock_timeout`` at 0. These are
migrations it would not see."""

from __future__ import annotations

import pathlib

import pytest
from test_migration_lock_budget import (  # type: ignore[import-not-found]
    VERSIONS,
    _unbounded_locks,
)

#: The rule reads the text of a migration and each of these is a form it does
#: not read. The gate that reads the locks a migration really takes is task
#: 6c9e0a87; strict, so that whoever lands it finds these passing.
_NOT_SEEN_YET = pytest.mark.xfail(
    strict=True, reason="the rule reads the text of a migration, not its locks (task 6c9e0a87)"
)

_DOWN = "\n\ndef downgrade():\n    pass\n"
_ADD = "op.add_column('t', c)"


@_NOT_SEEN_YET
@pytest.mark.parametrize(
    "body",
    [
        # The layout of the statements of 0075, 0110, 0113 and 0122.
        '_SQL = """\nALTER TABLE t ADD COLUMN c int\n"""\n\ndef upgrade():\n    op.execute(_SQL)\n',
        'def upgrade():\n    op.execute("""\nCREATE TRIGGER g BEFORE INSERT ON t\n""")\n',
        'def upgrade():\n    op.execute(f"""\nCREATE INDEX i ON {T} (c)\n""")\n',
        f'def upgrade():\n    op.execute("SET LOCAL lock_timeout = 0")\n    {_ADD}\n',
        f'def upgrade():\n    op.execute("RESET lock_timeout")\n    {_ADD}\n',
        f"def upgrade():\n    {_ADD}\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n",
    ],
    ids=["constant", "statement", "f-string", "limit of 0", "reset", "limit set after"],
)
def test_a_lock_with_no_limit_is_seen(tmp_path: pathlib.Path, body: str) -> None:
    (tmp_path / "0140_planted.py").write_text(body + _DOWN)
    assert _unbounded_locks(tmp_path) == [("0140_planted.py", "upgrade")]


@_NOT_SEEN_YET
def test_0134_without_the_limit_it_was_sent_back_for_is_seen(tmp_path: pathlib.Path) -> None:
    """The line that bounds the wait for the column's lock taken out again:
    the limit of the fill, further on, is all the rule looks for."""
    name = "0134_a_lease_says_whether_a_model_took_it.py"
    source = (VERSIONS / name).read_text()
    bound = "def upgrade() -> None:\n    op.execute(\"SET LOCAL lock_timeout = '10s'\")\n"
    assert source.count(bound) == 1
    (tmp_path / name).write_text(source.replace(bound, "def upgrade() -> None:\n"))
    assert _unbounded_locks(tmp_path) == [(name, "upgrade")]
