#!/usr/bin/env python3
# kit: baseline/hooks/foreign_identifiers.py @ 2026-12   [copy]
"""Fail when a tracked file or a commit message cites an identifier this repository cannot resolve.

A citation of the shape two to four capitals, a hyphen and exactly two digits points at a
numbered item of some document. When that document is in the repository, or is a public standard,
its prefix is declared with `--allow` and every such citation resolves for a reader. When it is
not, the reader holds a reference they cannot follow, and the line that carries it usually says
less than it appears to, because the reason was left in the document the identifier points at.
The remedy is to write the reason where the line is and drop the identifier.

WHY A DECLARED LIST AND NOT A LIST OF FORBIDDEN PREFIXES. A list of what is forbidden has to name
the documents a repository must not cite, which is itself the disclosure, and it is short from the
day a new document appears. The declared list names only what is legitimately here, so it is
complete by construction: a prefix nobody declared is refused until somebody declares it, which is
a decision taken in review rather than a default.

WHY THE INDEX AND NOT THE CHANGED LINES. What lands is the whole index, not the diff. A repository
that already carries a citation is refused on every commit until it is gone, which is the point:
an identifier inherited from before this hook is exactly as unreadable as a new one.

Measured on the repository this was written for, on 2026-12-15: the shape alone matched 51
citations of its own requirements (prefix FR), one time-zone offset (prefix UTC) and eleven
citations of a document the repository does not contain. With `--allow FR --allow UTC` it reports
the eleven and nothing else.

What it does not catch: an identifier of another shape (three digits, a lower-case prefix, a dot
instead of a hyphen), and a reference written as prose. It reads text; a file holding a NUL byte
is skipped.

    python3 foreign_identifiers.py --allow FR                 the index, for a pre-commit hook
    python3 foreign_identifiers.py --allow FR --tree [PATH]   the committed tree, for the pipeline
    python3 foreign_identifiers.py --allow FR --message FILE  one message, for a commit-msg hook

`--allow` repeats, once per declared prefix.

Exit 0: it read something and found nothing undeclared. Exit 1: at least one citation, listed.
Exit 2: usage, or it could not establish that it read anything, which is never a clean answer.
"""

from __future__ import annotations

import argparse
import re
import subprocess
import sys
from pathlib import Path

CITATION = re.compile(r"(?<![A-Za-z0-9_-])([A-Z]{2,4})-([0-9]{2})(?![0-9A-Za-z_-])")
DECLARED = re.compile(r"^[A-Z]{2,4}$")


def scan(name: str, text: str, allowed: set[str]) -> list[str]:
    findings = []
    for number, line in enumerate(text.splitlines(), start=1):
        for hit in CITATION.finditer(line):
            if hit.group(1) not in allowed:
                findings.append(f"{name}:{number}: {hit.group(0)}    {line.strip()[:100]}")
    return findings


def git(repo: Path, *args: str, data: bytes | None = None) -> subprocess.CompletedProcess[bytes]:
    # Suppression reasons. S603: literal arguments of this file plus a path the caller named.
    # S607: git through PATH, which is how a hook finds it on every machine.
    return subprocess.run(  # noqa: S603
        ["git", "-C", str(repo), *args],  # noqa: S607
        input=data,
        capture_output=True,
        timeout=300,
        check=False,
    )


def scan_repository(repo: Path, staged: bool, allowed: set[str]) -> tuple[list[str], int] | None:
    """(findings, files read), or None when git did not answer."""
    # `--full-name` because `cat-file` resolves `:path` and `HEAD:path` from the top of the
    # repository, while `ls-files` answers relative to where it runs: from a subdirectory the two
    # disagree, and the batch reads files of the same name at the top instead of these.
    listing = git(repo, "ls-files", "-z", "--full-name", *(["--cached"] if staged else []))
    if listing.returncode != 0:
        return None
    names = [n for n in listing.stdout.decode("utf-8", "replace").split("\0") if n]
    prefix = "" if staged else "HEAD"
    # One process for every blob: one `git show` per path took 50 seconds on 443 files.
    batch = git(
        repo,
        "cat-file",
        "--batch",
        "-z",
        data="".join(f"{prefix}:{name}\0" for name in names).encode(),
    )
    if batch.returncode != 0:
        return None
    out, at, read, findings = batch.stdout, 0, 0, []
    for name in names:
        end = out.find(b"\n", at)
        if end < 0:
            break
        parts = out[at:end].decode("utf-8", "replace").split()
        at = end + 1
        if len(parts) != 3 or parts[1] != "blob":
            continue
        size = int(parts[2])
        body = out[at : at + size]
        at += size + 1
        if b"\0" in body:
            continue
        read += 1
        findings += scan(name, body.decode("utf-8", "replace"), allowed)
    return findings, read


def main() -> int:
    parser = argparse.ArgumentParser(
        description=__doc__, formatter_class=argparse.RawDescriptionHelpFormatter
    )
    parser.add_argument(
        "--allow",
        action="append",
        default=[],
        metavar="PREFIX",
        help="a prefix whose citations resolve for a reader; repeat for each",
    )
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--tree", action="store_true", help="read the committed tree, not the index")
    mode.add_argument("--message", metavar="FILE", help="read one commit message")
    parser.add_argument("path", nargs="?", default=".", help="the repository (default: here)")
    args = parser.parse_args()

    bad = [p for p in args.allow if not DECLARED.match(p)]
    if bad:
        print(
            f"foreign_identifiers: {', '.join(bad)} cannot be a citation prefix (two to four "
            f"capitals), so declaring it changes nothing",
            file=sys.stderr,
        )
        return 2
    allowed = set(args.allow)
    # The pattern is checked against a specimen before any absence is reported: a pattern that
    # had stopped matching would read every repository as clean.
    # Built by concatenation so that this file, copied into a repository, does not cite anything.
    if not scan("specimen", "see " + "QQ" + "-01 for the reason", allowed):
        print(
            "foreign_identifiers: the pattern no longer matches its own specimen, so a clean "
            "answer would mean nothing",
            file=sys.stderr,
        )
        return 2

    if args.message:
        try:
            text = Path(args.message).read_text(encoding="utf-8", errors="replace")
        except OSError as exc:
            print(f"foreign_identifiers: cannot read {args.message}: {exc}", file=sys.stderr)
            return 2
        # Lines git strips from the message are not part of it.
        text = "\n".join(line for line in text.splitlines() if not line.startswith("#"))
        findings, subject, read = scan("message", text, allowed), "the commit message", 1
    else:
        result = scan_repository(Path(args.path), not args.tree, allowed)
        if result is None:
            print(
                f"foreign_identifiers: git did not answer in {args.path}, so nothing was read",
                file=sys.stderr,
            )
            return 2
        findings, read = result
        subject = f"{read} file(s) of {'the committed tree' if args.tree else 'the index'}"
        if read == 0:
            print(
                f"foreign_identifiers: no text file in {args.path}, so nothing was read",
                file=sys.stderr,
            )
            return 2

    if not findings:
        print(f"foreign_identifiers: {subject} read, no undeclared citation")
        return 0
    print(
        f"foreign_identifiers: {subject}: a citation this repository cannot resolve",
        file=sys.stderr,
    )
    for finding in findings:
        print(f"  {finding}", file=sys.stderr)
    print(
        "\n  Write the reason where the line is and drop the identifier. If the prefix names a "
        "document that is in\n  this repository or a public standard, declare it with --allow "
        "where this hook is configured.",
        file=sys.stderr,
    )
    return 1


if __name__ == "__main__":
    sys.exit(main())
