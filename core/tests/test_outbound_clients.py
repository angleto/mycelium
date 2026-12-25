"""Every HTTP client the server opens says who chose the address.

An address a person or a workspace chose is reached through
``outbound_http.PublicOnlyTransport`` and no other way; an address fixed in the
code or configured by the operator may use a plain client. Which of the two a
client is cannot be read from the call, so each place that opens one is named
here with its reason, and a new one fails until somebody says which it is (task
07f3ba84: the model providers' clients were plain ones, and nothing noticed).

Not covered: the command line, which runs on the person's own machine, and a
connection that is not HTTP.

Seen failing with a plain client planted in ``llm_openai.py`` and on the file as
it was before the task.
"""

from __future__ import annotations

import ast
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TREES = ("api/src", "core/src", "mcp/src", "sdi-inbound/src", "worker/src")
_OPENS = frozenset({"AsyncClient", "Client", "get", "post", "put", "delete", "request", "stream"})

#: Reaches addresses other people choose: every client in it must pass the
#: public-only transport.
_CHOSEN = "chosen by a person or a workspace"

_CLIENTS = {
    "core/src/mycelium_core/ai_providers.py": _CHOSEN,
    "core/src/mycelium_core/services/mcp_connections.py": _CHOSEN,
    "core/src/mycelium_core/services/notifications_webpush.py": _CHOSEN,
    "core/src/mycelium_core/services/source_session.py": _CHOSEN,
    "core/src/mycelium_core/services/webhooks.py": _CHOSEN,
    # An OAuth client's metadata document: it resolves and pins the address in
    # its own transport, over the same ``resolve_public``.
    "core/src/mycelium_core/oauth/cimd.py": "judged by resolve_public before it connects",
    "core/src/mycelium_core/google_api.py": "Google's own addresses, written in the module",
    "core/src/mycelium_core/telegram_client.py": "Telegram's own address",
    "core/src/mycelium_core/services/sdi_transport.py": "the operator's setting",
    "mcp/src/mycelium_mcp/main.py": "the server the person runs the bridge for, on their machine",
}


def _mentions_the_guard(node: ast.AST) -> bool:
    return any(isinstance(n, ast.Name) and n.id == "PublicOnlyTransport" for n in ast.walk(node))


def _findings(sources: dict[str, str]) -> list[str]:
    found = []
    for path, source in sources.items():
        nodes = list(ast.walk(ast.parse(source)))
        who = _CLIENTS.get(path)
        guarded = {
            target.id
            for node in nodes
            if isinstance(node, ast.Assign) and _mentions_the_guard(node.value)
            for target in node.targets
            if isinstance(target, ast.Name)
        }
        for node in nodes:
            if isinstance(node, ast.ImportFrom) and node.module == "httpx":
                hidden = sorted({a.name for a in node.names} & _OPENS)
                found += [f"{path}:{node.lineno}: import httpx, not {name}" for name in hidden]
            if not (
                isinstance(node, ast.Call)
                and isinstance(node.func, ast.Attribute)
                and node.func.attr in _OPENS
                and isinstance(node.func.value, ast.Name)
                and node.func.value.id == "httpx"
            ):
                continue
            if who is None:
                found.append(f"{path}:{node.lineno}: who chose this client's address?")
            elif who is _CHOSEN and not any(
                k.arg == "transport"
                and (
                    _mentions_the_guard(k.value)
                    or (isinstance(k.value, ast.Name) and k.value.id in guarded)
                )
                for k in node.keywords
            ):
                found.append(f"{path}:{node.lineno}: a plain client for an address {_CHOSEN}")
    return found


def _tree() -> dict[str, str]:
    return {
        str(path.relative_to(_REPO_ROOT)): path.read_text()
        for tree in _TREES
        for path in sorted((_REPO_ROOT / tree).rglob("*.py"))
    }


def test_every_client_says_who_chose_its_address() -> None:
    tree = _tree()
    assert _findings(tree) == []
    # The names above are of files that open one today, not of files that did.
    stale = [p for p in _CLIENTS if "httpx.AsyncClient(" not in tree.get(p, "")]
    assert stale == []


@pytest.mark.parametrize(
    ("path", "planted"),
    [
        ("core/src/mycelium_core/llm_openai.py", "httpx.AsyncClient(timeout=1)"),
        ("core/src/mycelium_core/llm_openai.py", "httpx.post(url, json=payload)"),
        ("core/src/mycelium_core/llm_openai.py", "from httpx import AsyncClient"),
        ("core/src/mycelium_core/ai_providers.py", "httpx.AsyncClient(timeout=1)"),
        ("core/src/mycelium_core/ai_providers.py", "httpx.AsyncClient(transport=None)"),
        ("core/src/mycelium_core/services/webhooks.py", "httpx.AsyncClient(transport=other)"),
    ],
)
def test_a_plain_client_is_found(path: str, planted: str) -> None:
    source = _tree()[path]
    assert len(_findings({path: f"{source}\n\nimport httpx\n{planted}\n"})) == 1
