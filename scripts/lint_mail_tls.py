"""A mail connection over TLS must say which context verifies the server.

``imaplib.IMAP4_SSL(host)``, ``smtplib.SMTP_SSL(host)`` and ``starttls()`` with
no context encrypt and verify nothing: any certificate is accepted, and whoever
stands between the two ends reads the password. The three mail connections of
this server were written that way (task 54e9805d). The call is well-typed and
works against every honest server, so neither mypy nor a passing test says
anything; ruff's rules know the unverified contexts a program names, not the
one the standard library picks when none is named.

So every such call must pass ``mail_transport.verified_tls_context(...)``,
written in the call itself: a variable would have to be followed to know what
is in it. A class that extends one of the clients is held to the same, wherever
it is called. ``CERT_NONE`` and ``check_hostname = False`` are refused too,
since they are how a context that verifies stops doing so.

What it does not cover: a mail connection that never asks for TLS, a client
from a third-party library (none is a dependency today), and a client reached
through a name built at run time.

Usage: ``python scripts/lint_mail_tls.py [path ...]`` -- with no argument,
every first-party source tree, and then finding no call at all is a failure
too: the three that exist would have been renamed out of its sight. Prints one
line per finding and exits 1 when there is any.
"""

from __future__ import annotations

import ast
import sys
from collections.abc import Iterable
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

# Tests are excluded on purpose: they build the bad call to see it refused.
DEFAULT_TREES = (
    "agent-harness-adapters/src",
    "api/src",
    "cli/src",
    "core/src",
    "mcp/src",
    "sdi-inbound/src",
    "worker/src",
)

_CLIENTS = frozenset({"IMAP4_SSL", "SMTP_SSL"})
_UPGRADE = "starttls"
_CONTEXT = "verified_tls_context"
_CONTEXT_ARGUMENTS = frozenset({"context", "ssl_context"})


def _last_name(node: ast.AST) -> str | None:
    """``IMAP4_SSL`` for both ``imaplib.IMAP4_SSL`` and a bare import."""
    if isinstance(node, ast.Attribute):
        return node.attr
    if isinstance(node, ast.Name):
        return node.id
    return None


def _clients_and_subclasses(trees: Iterable[ast.AST]) -> frozenset[str]:
    """The TLS clients of the standard library and every class that extends
    one, however far down."""
    bases = {
        node.name: {_last_name(base) for base in node.bases}
        for tree in trees
        for node in ast.walk(tree)
        if isinstance(node, ast.ClassDef)
    }
    known = set(_CLIENTS)
    while more := {name for name, of in bases.items() if of & known} - known:
        known |= more
    return frozenset(known)


def _is_verified(call: ast.Call) -> bool:
    given = [k.value for k in call.keywords if k.arg in _CONTEXT_ARGUMENTS]
    if _last_name(call.func) == _UPGRADE:
        # ``imaplib`` takes it by position, ``smtplib`` by name only.
        given += call.args[:1]
    return any(isinstance(v, ast.Call) and _last_name(v.func) == _CONTEXT for v in given)


def check_sources(sources: dict[str, str]) -> tuple[list[str], int]:
    """The findings in ``sources`` (label -> text) and how many calls that
    open TLS were read to reach them."""
    trees = {label: ast.parse(text) for label, text in sources.items()}
    clients = _clients_and_subclasses(trees.values())
    findings: list[str] = []
    calls = 0
    for label, tree in trees.items():
        # Where a client may be named without being called.
        accounted = {
            id(base) for n in ast.walk(tree) if isinstance(n, ast.ClassDef) for base in n.bases
        }
        for node in ast.walk(tree):
            if isinstance(node, ast.Call):
                called = _last_name(node.func)
                if called in clients or called == _UPGRADE:
                    accounted.add(id(node.func))
                    calls += 1
                    if not _is_verified(node):
                        findings.append(
                            f"{label}:{node.lineno}: {called}() without "
                            f"{_CONTEXT}(...): any certificate would be accepted"
                        )
            elif isinstance(node, ast.Assign):
                off = isinstance(node.value, ast.Constant) and not node.value.value
                if off and any(_last_name(t) == "check_hostname" for t in node.targets):
                    findings.append(f"{label}:{node.lineno}: the server's name is not verified")
        for node in ast.walk(tree):
            if not isinstance(node, ast.Name | ast.Attribute):
                continue
            name = _last_name(node)
            if name == "CERT_NONE":
                findings.append(f"{label}:{node.lineno}: CERT_NONE verifies nothing")
            elif name in _CLIENTS and id(node) not in accounted:
                findings.append(
                    f"{label}:{node.lineno}: {name} is handed on rather than called, "
                    f"so nothing says which context it will get"
                )
    return findings, calls


def _sources(trees: tuple[str, ...]) -> list[Path]:
    return sorted(
        path
        for tree in trees
        for path in (REPO_ROOT / tree).rglob("*.py")
        if "__pycache__" not in path.parts
    )


def _label(path: Path) -> str:
    try:
        return str(path.relative_to(REPO_ROOT))
    except ValueError:
        return str(path)


def main(argv: list[str]) -> int:
    paths = [Path(a) for a in argv] if argv else _sources(DEFAULT_TREES)
    findings, calls = check_sources({_label(p): p.read_text() for p in paths})
    for line in findings:
        print(line)
    if findings:
        print(f"\n{len(findings)} mail connection(s) that do not verify the server.")
        return 1
    if not argv and not calls:
        print("no call that opens TLS to a mail server was found: this check reads nothing")
        return 1
    print(f"{calls} call(s) that open TLS to a mail server, all verified")
    return 0


if __name__ == "__main__":
    raise SystemExit(main(sys.argv[1:]))
