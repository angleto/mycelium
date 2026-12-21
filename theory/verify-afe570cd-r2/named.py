"""named.py NAME [DOC]: print the pytest node ids of the tests whose text names NAME.

A line under core/tests or api/tests that contains NAME as a word belongs to the
test function around it; a mention outside every test function is printed as
the file alone, since it names no single test. With DOC, only lines that also
contain DOC count, as untested.sh reads a name several documents declare.
"""

import ast
import pathlib
import re
import sys

ROOT = pathlib.Path(__file__).resolve().parents[2]


def main() -> None:
    name = sys.argv[1]
    doc = sys.argv[2] if len(sys.argv) > 2 else None
    word = re.compile(rf"\b{re.escape(name)}\b")
    out: set[str] = set()
    for base in ("core/tests", "api/tests"):
        for path in sorted((ROOT / base).rglob("*.py")):
            text = path.read_text()
            hits = [
                i + 1
                for i, line in enumerate(text.splitlines())
                if word.search(line) and (doc is None or doc in line)
            ]
            if not hits:
                continue
            spans = [
                (n.lineno, n.end_lineno or n.lineno, n.name)
                for n in ast.walk(ast.parse(text))
                if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)
                and n.name.startswith("test")
            ]
            rel = path.relative_to(ROOT)
            for hit in hits:
                owner = [s for s in spans if s[0] <= hit <= s[1]]
                out.add(f"{rel}::{owner[0][2]}" if owner else f"{rel}")
    print("\n".join(sorted(out)))


if __name__ == "__main__":
    main()
