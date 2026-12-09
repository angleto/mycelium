#!/usr/bin/env python3
"""Generate the CLI's copy of the redaction, ``cli/src/mycelium_cli/redact.py``,
from the one place its rules are written, ``core/src/mycelium_core/redact.py``.

The CLI is installed on its own (its sdist is what Homebrew builds) and does
not depend on the core, yet the hook must redact with the same rules the
server applies (docs/adr/0079, amendment of 2026-12-08). A hand-kept second
copy would drift the first time a rule is added on one side; a copy written
by this script cannot, because ``cli/tests/test_redact_generated.py`` fails
whenever the committed file differs from what this script writes.

Usage::

    python scripts/gen_cli_redact.py            # rewrite the CLI's copy
    python scripts/gen_cli_redact.py --check    # exit 1 if it is stale
"""

from __future__ import annotations

import argparse
import sys
from pathlib import Path

ROOT = Path(__file__).resolve().parent.parent
SOURCE = ROOT / "core" / "src" / "mycelium_core" / "redact.py"
TARGET = ROOT / "cli" / "src" / "mycelium_cli" / "redact.py"

HEADER = (
    "# Generated from core/src/mycelium_core/redact.py by scripts/gen_cli_redact.py.\n"
    "# Do not edit: change the core's file and run the script.\n"
    "\n"
)


def render() -> str:
    """What the CLI's copy must hold: the core's module, under a header."""
    return HEADER + SOURCE.read_text(encoding="utf-8")


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--check", action="store_true", help="fail if the copy is stale")
    args = parser.parse_args(argv)
    want = render()
    have = TARGET.read_text(encoding="utf-8") if TARGET.exists() else ""
    if args.check:
        if have != want:
            print(
                f"{TARGET.relative_to(ROOT)} is stale: run python scripts/gen_cli_redact.py",
                file=sys.stderr,
            )
            return 1
        return 0
    if have != want:
        TARGET.write_text(want, encoding="utf-8")
    return 0


if __name__ == "__main__":
    sys.exit(main())
