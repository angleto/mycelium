#!/usr/bin/env python3
# kit: baseline/hooks/commit_intent.py @ 2026-12   [copy]
"""Fail when a commit message does not say what the change was for.

Every commit states its intent in a trailer, and a correction says what it corrects and where
the defect surfaced:

    Change: feature | improvement | correction
    Corrects: <sha of the commit that was wrong, or the id of the task it belonged to>
    Found-by: self | review | verify | gate | ci | use | person

WHY A TRAILER AND NOT AN INFERENCE. The measurement that opened the rule: of 663 non-merge
commits of one governed repository between 2026-09-07 and 2026-12-06, 31 subjects matched fix,
revert, correct, repair or similar, and none was a revert. The subjects are descriptive
sentences, so a keyword count over them is an instrument of unknown recall, and the share of
work that was corrective could not be read from the history at all. Rework, defect age and the
stage that let a defect through are computable only from a recorded intent, which costs one line.

WHY `improvement` IS NOT A CORRECTION. A refactoring chosen because a better structure was seen
is an investment; one forced because the first structure did not hold is the cost of a defect.
Counting both as rework would teach whoever is measured to stop refactoring, so the two are kept
apart at the source, by the author, who is the only one who knows which it was.

What it accepts without a trailer, and why each is not a gap:

  a merge          its intent is the intent of the commits it brings, each of which was checked.
                   Recognised by MERGE_HEAD in a commit-msg hook and by `--no-merges` in a range.
  fixup!, squash!, amend!
                   a message that exists to disappear into another commit at the next autosquash;
                   the commit it lands in keeps its own trailer.

What it does not do: it cannot tell whether the declared intent is true. A correction declared as
an improvement passes. That is checked where the diff is read, by whoever verifies the change, and
a disagreement between the trailer and the diff is a finding of that verification.

    commit_intent.py --message FILE      one message, for a commit-msg hook (`-` reads stdin)
    commit_intent.py --range A..B        every non-merge commit in a range, for a pipeline

Exit 0 when every message examined states its intent, 1 when one does not, 2 when nothing could be
examined, which is reported as such and never as a pass.
"""

from __future__ import annotations

import re
import subprocess
import sys
from pathlib import Path

KINDS = ("feature", "improvement", "correction")
STAGES = ("self", "review", "verify", "gate", "ci", "use", "person")

# A reference to what was wrong: a commit sha, or the hexadecimal prefix of a task id in the work
# hub, which is how both are written in this practice. Seven digits is git's own shortest default
# abbreviation, so anything shorter could not have been copied from either.
REFERENCE = re.compile(r"\b[0-9a-f]{7,40}\b")

TRAILER = re.compile(r"^([A-Za-z][A-Za-z0-9-]*):[ \t]*(.*)$")
AUTOSQUASH = ("fixup! ", "squash! ", "amend! ")
SCISSORS = re.compile(r"^# -+ >8 -+$")

HELP = (
    "  End the message with a trailer paragraph, separated from the body by a blank line:\n"
    "\n"
    "      Change: feature | improvement | correction\n"
    "\n"
    "  and, for a correction, also\n"
    "\n"
    "      Corrects: <sha or task id of what was wrong>\n"
    "      Found-by: self | review | verify | gate | ci | use | person\n"
    "\n"
    "  improvement is a change chosen to make something better; correction is a change forced\n"
    "  because something was wrong. A refactoring can be either, and only its author knows which."
)


def clean(text: str) -> str:
    """The message as git will store it: comment lines and everything under the scissors gone.

    A commit-msg hook can receive the file before git's own cleanup, so a trailer-looking line in
    git's comment template would otherwise be read as the author's."""
    kept = []
    for line in text.splitlines():
        if SCISSORS.match(line):
            break
        if line.startswith("#"):
            continue
        kept.append(line.rstrip())
    return "\n".join(kept).strip()


def trailers(text: str) -> list[tuple[str, str]]:
    """The last paragraph, read as trailers if every line in it is one.

    That is git's own definition, narrowed: git also accepts a paragraph that is only mostly
    trailers, which would let a sentence that happens to contain a colon pass as one."""
    paragraphs = [p for p in re.split(r"\n\s*\n", text) if p.strip()]
    if len(paragraphs) < 2:
        return []
    found = []
    for line in paragraphs[-1].splitlines():
        match = TRAILER.match(line.strip())
        if not match:
            return []
        found.append((match.group(1).lower(), match.group(2).strip()))
    return found


def judge(label: str, raw: str) -> list[str]:
    text = clean(raw)
    if not text:
        return []  # git aborts an empty message itself; there is nothing to refuse
    if text.startswith(AUTOSQUASH):
        return []
    found = trailers(text)
    values: dict[str, list[str]] = {}
    for key, value in found:
        values.setdefault(key, []).append(value)
    changes = values.get("change", [])
    problems = []
    if not changes:
        return [
            f"{label}: no `Change:` trailer, so nobody can tell whether this was new work, an "
            f"improvement or the correction of a defect"
        ]
    if len(changes) > 1:
        problems.append(
            f"{label}: {len(changes)} `Change:` trailers; a commit has one intent, and "
            f"two are two commits"
        )
    kind = changes[0].lower()
    if kind not in KINDS:
        problems.append(f"{label}: `Change: {changes[0]}` is not one of {', '.join(KINDS)}")
        return problems
    corrects, stages = values.get("corrects", []), values.get("found-by", [])
    if kind == "correction":
        if not corrects:
            problems.append(
                f"{label}: a correction with no `Corrects:` trailer; what was wrong is "
                f"the half of the record that makes a defect's age computable"
            )
        for value in corrects:
            if not REFERENCE.search(value):
                problems.append(f"{label}: `Corrects: {value}` names no commit sha and no task id")
        if len(stages) != 1:
            problems.append(
                f"{label}: a correction needs exactly one `Found-by:` trailer, found {len(stages)}"
            )
        elif stages[0].lower() not in STAGES:
            problems.append(f"{label}: `Found-by: {stages[0]}` is not one of {', '.join(STAGES)}")
    else:
        if corrects or stages:
            problems.append(
                f"{label}: `Change: {kind}` with a `Corrects:` or `Found-by:` trailer; "
                f"a change that corrects something is a correction"
            )
    return problems


def report(problems: list[str], examined: int, unit: str) -> int:
    if problems:
        print("commit_intent: a commit does not state what it was for", file=sys.stderr)
        for problem in problems:
            print(f"  {problem}", file=sys.stderr)
        print(file=sys.stderr)
        print(HELP, file=sys.stderr)
        return 1
    print(f"commit_intent: {examined} {unit} state their intent")
    return 0


def in_merge(message_file: Path) -> bool:
    """True when the commit being written is a merge. The hook runs in the checkout's top level,
    and the message file sits in that checkout's git directory, which also holds MERGE_HEAD while
    a merge is being concluded."""
    return (message_file.resolve().parent / "MERGE_HEAD").exists()


def message(arg: str) -> int:
    if arg == "-":
        return report(judge("message", sys.stdin.read()), 1, "message(s)")
    path = Path(arg)
    if not path.is_file():
        print(
            f"commit_intent: cannot check: {path} is not a file. Nothing was examined, which is "
            f"not the same as finding nothing.",
            file=sys.stderr,
        )
        return 2
    if in_merge(path):
        print("commit_intent: a merge; its commits carry their own intent")
        return 0
    return report(judge(str(path), path.read_text(encoding="utf-8")), 1, "message(s)")


def messages_in(rev_range: str) -> list[tuple[str, str]] | None:
    # Suppression reasons: S603/S607: git through PATH with a range given by the caller
    # as a single argument, never interpolated into a shell.
    result = subprocess.run(  # noqa: S603
        ["git", "log", "--no-merges", "--format=%H%x00%B%x01", rev_range],  # noqa: S607
        capture_output=True,
        text=True,
        check=False,
    )
    if result.returncode != 0:
        print(
            f"commit_intent: cannot check: git log {rev_range} failed: {result.stderr.strip()}",
            file=sys.stderr,
        )
        return None
    found = []
    for record in result.stdout.split("\x01"):
        if "\x00" in record:
            sha, body = record.strip("\n").split("\x00", 1)
            found.append((sha[:10], body))
    return found


def in_range(rev_range: str) -> int:
    found = messages_in(rev_range)
    if found is None:
        return 2
    if not found:
        print(
            f"commit_intent: cannot check: no commit in {rev_range}. Nothing was examined, which "
            f"is not the same as finding nothing.",
            file=sys.stderr,
        )
        return 2
    problems = []
    for label, body in found:
        problems.extend(judge(label, body))
    return report(problems, len(found), "commit message(s)")


def main(argv: list[str]) -> int:
    args = argv[1:]
    if len(args) == 2 and args[0] == "--message":
        return message(args[1])
    if len(args) == 2 and args[0] == "--range":
        return in_range(args[1])
    print("usage: commit_intent.py --message FILE|-  |  --range A..B", file=sys.stderr)
    return 2


if __name__ == "__main__":
    raise SystemExit(main(sys.argv))
