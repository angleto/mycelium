"""How long work waits in a checking station, and where it goes from there.

A reading of verification that the next reader re-runs rather than rebuilds
(task 80a7b696): it reads the record through the CLI's JSON output, with no
MCP call, and prints Markdown tables.

    uv run python scripts/verification_wait.py --since 2026-12-07T21:32:00+00:00
    uv run python scripts/verification_wait.py --since ... --task 1d684424

What it reads, all in the window from ``--since``:
- ``mycelium --json task moves``: every move, take and handoff;
- ``mycelium --json task check-log``: every check recorded;
- with ``--task``, ``mycelium --json task leases <task> --history``: who held it.

What it computes, per stay in the station (from the move that entered it to
the move that left it, or to now for a stay still open):
- where the work went out, and after how long (table "exits");
- the time from entry to the first take by a worker other than the one that
  moved the work in, and from that take to the exit (table "stays");
- a cause per stay, the first that applies: still open with no checker;
  left with no checker's take (a person, or the author, moved it out); the
  wait for a checker was the longer part; the check itself was the longer
  part.

What it cannot see: whether a check waited for a deploy (the record has no
deploy), and whether a person is the task's named verifier (the moves do not
carry it). The workspace before 2.6.4 has no record of moves.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import shlex
import statistics
import subprocess
from collections import defaultdict
from collections.abc import Callable, Iterable
from dataclasses import dataclass
from typing import Any

Row = dict[str, Any]


def _at(raw: str) -> dt.datetime:
    return dt.datetime.fromisoformat(raw)


@dataclass(frozen=True)
class Stay:
    task_id: str
    entered_at: dt.datetime
    entered_by: str | None
    left_at: dt.datetime | None
    left_into: str | None
    left_by_class: str | None
    first_checker_take: dt.datetime | None
    checks: int

    def hours(self, now: dt.datetime) -> float:
        return ((self.left_at or now) - self.entered_at).total_seconds() / 3600

    def wait_for_checker_h(self) -> float | None:
        if self.first_checker_take is None:
            return None
        return (self.first_checker_take - self.entered_at).total_seconds() / 3600

    def check_h(self, now: dt.datetime) -> float | None:
        if self.first_checker_take is None:
            return None
        return ((self.left_at or now) - self.first_checker_take).total_seconds() / 3600

    def cause(self, now: dt.datetime) -> str:
        if self.first_checker_take is None:
            return (
                "open, no checker has taken it"
                if self.left_at is None
                else "left with no checker's take"
            )
        waited = self.wait_for_checker_h() or 0.0
        checked = self.check_h(now) or 0.0
        return "waited for a checker" if waited >= checked else "the check itself was long"


def stays(moves: Iterable[Row], checks: Iterable[Row], station: str) -> list[Stay]:
    """The stays in ``station``, read from the moves of the window, oldest
    entry first. A stay entered before the window is not seen: its entry is
    outside it."""
    by_task: dict[str, list[Row]] = defaultdict(list)
    for m in moves:
        by_task[m["task_id"]].append(m)
    checks_by_task: dict[str, list[dt.datetime]] = defaultdict(list)
    for c in checks:
        checks_by_task[c["task_id"]].append(_at(c["recorded_at"]))
    out: list[Stay] = []
    for task_id, rows in by_task.items():
        rows.sort(key=lambda r: (r["moved_at"], r["kind"] != "move"))
        open_: Row | None = None
        take: dt.datetime | None = None
        for r in rows:
            if r["kind"] == "move" and r["into_state"] == station and r["from_state"] != station:
                open_, take = r, None
            elif open_ is None:
                continue
            elif (
                r["kind"] == "take"
                and take is None
                and r.get("worker_id") != open_.get("worker_id")
            ):
                take = _at(r["moved_at"])
            elif r["kind"] == "move" and r["from_state"] == station:
                out.append(_close(task_id, open_, take, r, checks_by_task[task_id]))
                open_ = None
        if open_ is not None:
            out.append(_close(task_id, open_, take, None, checks_by_task[task_id]))
    return sorted(out, key=lambda s: s.entered_at)


def _close(
    task_id: str, entry: Row, take: dt.datetime | None, exit_: Row | None, checks: list[dt.datetime]
) -> Stay:
    entered = _at(entry["moved_at"])
    left = _at(exit_["moved_at"]) if exit_ else None
    return Stay(
        task_id=task_id,
        entered_at=entered,
        entered_by=entry.get("worker_id"),
        left_at=left,
        left_into=exit_["into_state"] if exit_ else None,
        left_by_class=exit_["mover_class"] if exit_ else None,
        first_checker_take=take,
        checks=sum(1 for c in checks if entered <= c and (left is None or c <= left)),
    )


def _median(xs: list[float]) -> str:
    return f"{statistics.median(xs):.1f}" if xs else ""


def render(found: list[Stay], now: dt.datetime) -> str:
    lines = ["## Exits", "", "| into | n | median h in station |", "|---|---|---|"]
    exits: dict[str, list[float]] = defaultdict(list)
    for s in found:
        if s.left_at is not None:
            exits[f"{s.left_into} (by {s.left_by_class})"].append(s.hours(now))
    for key in sorted(exits):
        lines.append(f"| {key} | {len(exits[key])} | {_median(exits[key])} |")
    lines += ["", "## Stays by cause", "", "| cause | n | median h in station |", "|---|---|---|"]
    causes: dict[str, list[float]] = defaultdict(list)
    for s in found:
        causes[s.cause(now)].append(s.hours(now))
    for key in sorted(causes):
        lines.append(f"| {key} | {len(causes[key])} | {_median(causes[key])} |")
    taken = [s for s in found if s.first_checker_take is not None]
    lines += [
        "",
        "## Where the time goes, for stays a checker took",
        "",
        "| part | n | median h |",
        "|---|---|---|",
        f"| entry to the first checker's take | {len(taken)} | "
        f"{_median([s.wait_for_checker_h() or 0.0 for s in taken])} |",
        f"| that take to the exit (or now) | {len(taken)} | "
        f"{_median([s.check_h(now) or 0.0 for s in taken])} |",
        "",
        f"Stays read: {len(found)}; with a recorded check: {sum(1 for s in found if s.checks)}.",
    ]
    return "\n".join(lines)


def render_holders(leases: list[Row]) -> str:
    lines = ["## Holders", "", "| taken | holder | released |", "|---|---|---|"]
    for x in sorted(leases, key=lambda x: x["acquired_at"]):
        released = (x.get("released_at") or "")[:19]
        lines.append(f"| {x['acquired_at'][:19]} | {x['holder_label']} | {released} |")
    return "\n".join(lines)


def cli_reader(command: str) -> Callable[..., Any]:
    base = shlex.split(command)

    def read(*args: str) -> Any:
        # The command is the one the person running the script names (--cli),
        # and every argument after it is a literal of this file or a value
        # passed as a separate argv element, never through a shell.
        done = subprocess.run(  # noqa: S603  -- argv list, no shell; see above
            [*base, "--json", *args], check=True, capture_output=True, text=True
        )
        return json.loads(done.stdout)

    return read


def main() -> None:
    p = argparse.ArgumentParser(description="How long work waits in a checking station.")
    p.add_argument("--since", required=True, help="ISO-8601 instant with its UTC offset.")
    p.add_argument("--station", default="verify", help="The checking station's state name.")
    p.add_argument("--task", help="Also list who held this task.")
    p.add_argument("--cli", default="mycelium", help="How to run the CLI (default: mycelium).")
    a = p.parse_args()
    read = cli_reader(a.cli)
    now = dt.datetime.now(dt.UTC)
    moves = read("task", "moves", "--since", a.since)
    checks = read("task", "check-log", "--since", a.since)
    print(f"# Verification wait since {a.since} (read {now:%Y-%m-%d %H:%M} UTC)\n")
    print(render(stays(moves, checks, a.station), now))
    if a.task:
        print()
        print(render_holders(read("task", "leases", a.task, "--history", "--since", a.since)))


if __name__ == "__main__":
    main()
