"""The reading of verification waits (scripts/verification_wait.py) on rows
shaped as the CLI's JSON gives them: stays split at the right moves, the
author's own take not counted as a checker's, and each cause assigned."""

from __future__ import annotations

import datetime as dt
import importlib.util
import sys
from pathlib import Path
from typing import Any

_PATH = Path(__file__).resolve().parents[2] / "scripts" / "verification_wait.py"


def _load() -> Any:
    spec = importlib.util.spec_from_file_location("verification_wait", _PATH)
    assert spec and spec.loader
    mod = importlib.util.module_from_spec(spec)
    # A dataclass resolves its module through sys.modules while it is built.
    sys.modules[spec.name] = mod
    spec.loader.exec_module(mod)
    return mod


T0 = dt.datetime(2026, 12, 10, 8, 0, tzinfo=dt.UTC)


def _mv(
    task: str, h: float, kind: str, a: str | None, b: str | None, w: str | None, who: str = "agent"
) -> dict[str, Any]:
    return {
        "task_id": task,
        "moved_at": (T0 + dt.timedelta(hours=h)).isoformat(),
        "kind": kind,
        "from_state": a,
        "into_state": b,
        "worker_id": w,
        "mover_class": who,
    }


def test_stays_are_split_and_each_gets_its_cause() -> None:
    vw = _load()
    moves = [
        # t1: the author hands in at 0, takes it back itself at 1 (not a
        # checker), a checker takes it at 10 and sends it back at 11.
        _mv("t1", 0, "move", "in_progress", "verify", "author"),
        _mv("t1", 1, "take", "verify", "verify", "author"),
        _mv("t1", 10, "take", "verify", "verify", "checker"),
        _mv("t1", 11, "move", "verify", "todo", "checker"),
        # t1 again: back in at 20, closed at 21 by a checker that took it at 20.5.
        _mv("t1", 20, "move", "in_progress", "verify", "author"),
        _mv("t1", 20.5, "take", "verify", "verify", "checker"),
        _mv("t1", 21, "move", "verify", "done", "checker"),
        # t2: in at 2, a person moves it to done at 30 with no take.
        _mv("t2", 2, "move", "in_progress", "verify", "author"),
        _mv("t2", 30, "move", "verify", "done", None, "person"),
        # t3: in at 5, a checker takes it at 6 and still holds it at "now".
        _mv("t3", 5, "move", "in_progress", "verify", "author"),
        _mv("t3", 6, "take", "verify", "verify", "checker"),
        # t4: in at 40, nobody took it.
        _mv("t4", 40, "move", "in_progress", "verify", "author"),
    ]
    checks = [{"task_id": "t1", "recorded_at": (T0 + dt.timedelta(hours=11)).isoformat()}]
    now = T0 + dt.timedelta(hours=50)
    got = vw.stays(moves, checks, "verify")
    assert [(s.task_id, s.left_into) for s in got] == [
        ("t1", "todo"),
        ("t2", "done"),
        ("t3", None),
        ("t1", "done"),
        ("t4", None),
    ]
    causes = {(s.task_id, s.left_into): s.cause(now) for s in got}
    assert causes == {
        ("t1", "todo"): "waited for a checker",
        ("t2", "done"): "left with no checker's take",
        ("t3", None): "the check itself was long",
        ("t1", "done"): "waited for a checker",
        ("t4", None): "open, no checker has taken it",
    }
    first = got[0]
    assert (first.wait_for_checker_h(), first.check_h(now), first.checks) == (10.0, 1.0, 1)
    table = vw.render(got, now)
    assert "| done (by agent) | 1 | 1.0 |" in table
    assert "| done (by person) | 1 | 28.0 |" in table
    assert "| open, no checker has taken it | 1 | 10.0 |" in table


def test_a_stay_entered_before_the_window_is_not_invented() -> None:
    vw = _load()
    moves = [
        _mv("t", 1, "take", "verify", "verify", "c"),
        _mv("t", 2, "move", "verify", "done", "c"),
    ]
    assert vw.stays(moves, [], "verify") == []
