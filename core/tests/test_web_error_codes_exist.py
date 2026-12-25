"""Every error code the web branches on is a code the server sends.

The web compares the ``code`` of a refusal with a literal, and a literal the
server has no such code for is a branch that never runs, with nothing said.
Seen on 983e654b: ``lib/taskMoves.ts`` asked for ``conflict.stale_version``,
which no release has sent (it is ``concurrency.stale_version``), so a move
refused because the task had changed was shown as the server's own text, and
its tests passed because their stubs answered the same invented code.
"""

from __future__ import annotations

import pathlib
import re

from mycelium_core.i18n import MessageCode

_WEB = pathlib.Path(__file__).resolve().parents[2] / "web" / "src"
#: ``errCode(error) === 'x.y'`` and ``code === 'x.y'``, either operator.
_COMPARED = re.compile(r"(?:errCode\([^()]*\)|\bcode)\s*[!=]==\s*'([a-z0-9_]+(?:\.[a-z0-9_]+)+)'")
#: Codes the browser gives itself, for an answer the server did not word.
_BROWSERS_OWN = {"http.unworded"}


def _compared() -> dict[str, set[str]]:
    found: dict[str, set[str]] = {}
    for path in sorted(_WEB.rglob("*.ts*")):
        if ".test." in path.name:
            continue
        for code in _COMPARED.findall(path.read_text(encoding="utf-8")):
            found.setdefault(code, set()).add(str(path.relative_to(_WEB)))
    return found


def test_every_code_the_web_branches_on_is_one_the_server_sends() -> None:
    found = _compared()
    # The reading works: these two are compared today.
    assert {"task.lease.held_by_other", "concurrency.stale_version"} <= set(found)
    known = {c.value for c in MessageCode} | _BROWSERS_OWN
    assert {c: sorted(where) for c, where in found.items() if c not in known} == {}
