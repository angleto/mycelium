"""No address the server composes carries a secret in its path or its query.

A proxy and a web server write the path and the query of a request in their
access logs, so whoever reads the logs reads what is there. The two mailed
links put their token in it (task ea300343); it is now in the fragment, which a
browser does not send.

The addresses are listed from the source: every f-string that begins with an
origin. What it interpolates before the ``#`` must be a name known to hold no
secret, so a new link is judged by whoever writes it, and an unknown name fails.

Not covered: an address put together without an f-string, and two that a
protocol dictates, sent by the browser to whoever they are for: the
authorisation code of OAuth (``services/oauth_consent.py``, one use, bound to
the client's verifier) and the ``state`` of a sign-in elsewhere.

Seen failing on 983e654b with the two mailed links, and no other.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]
_TREES = ("api/src", "core/src", "mcp/src", "sdi-inbound/src", "worker/src")

#: What an address begins with: a scheme, or a value that holds an origin.
_ORIGIN = re.compile(
    r"https?://|\{[^{}]*(base|issuer|iss|origin|mcp|ingest|CALENDAR_API|proto|scheme)[^{}]*\}(/|://)"
)

#: Names that hold no secret, interpolated in a path or a query today.
_NOT_SECRET = frozenset(
    """
    INGEST_RESOURCE_PATH annotation_id base_sha256 calendar_id collection
    connector.id connector.provider entity_id expected_version file_path host
    kind m.id name netloc.lower() note_id org_id outcome page parent_kind part_id
    parts.netloc path pid port project_id release_tag repo report.id request_id seg
    suffix_clean task_id
    """.split()
) | {
    # Which request the consent page answers. Whoever reads it and is signed in
    # can only use the request up: the answer goes to the address the client
    # registered, for the account that gave it. It lasts ten minutes.
    "urlencode({'request': request_id})",
    # A made-up address of the evaluation's corpus.
    "rng.randrange(10, 99)",
    "sub",
    # The webhook's address as an error shows it, cut after the host.
    "parts.hostname or ''",
    # The note part upload of the MCP server: a title, a language, a position.
    "qs",
}

#: Whole addresses that do carry one, each with the reason it stays.
_ALLOWED = {
    # The Bot API takes the bot's token in the path, and the server calls it
    # itself: it passes no proxy of ours, and ``process_logging`` cuts it from
    # the lines of the HTTP client.
    "https://api.telegram.org/bot{bot_token}",
    # Telegram's own link form. The code pairs one chat, once, and Telegram is
    # who must be told it.
    "https://t.me/{handle}?start={code}",
}


def _addresses(source: str) -> list[tuple[int, str, list[str]]]:
    """Line, text and what is interpolated before the fragment."""
    found = []
    for node in ast.walk(ast.parse(source)):
        if not isinstance(node, ast.JoinedStr):
            continue
        text, names, in_fragment = "", [], False
        for i, part in enumerate(node.values):
            if isinstance(part, ast.Constant):
                text += str(part.value)
                in_fragment = in_fragment or "#" in str(part.value)
            elif isinstance(part, ast.FormattedValue):
                name = ast.unparse(part.value)
                text += "{" + name + "}"
                if i and not in_fragment:
                    names.append(name)
        if _ORIGIN.match(text):
            found.append((node.lineno, text, names))
    return found


def _findings(sources: dict[str, str]) -> list[str]:
    return [
        f"{path}:{line}: {text} carries {name}"
        for path, source in sources.items()
        for line, text, names in _addresses(source)
        for name in names
        if name not in _NOT_SECRET and text not in _ALLOWED
    ]


def _tree() -> dict[str, str]:
    return {
        str(path.relative_to(_REPO_ROOT)): path.read_text()
        for tree in _TREES
        for path in sorted((_REPO_ROOT / tree).rglob("*.py"))
    }


def test_no_address_carries_a_secret_where_a_log_keeps_it() -> None:
    tree = _tree()
    assert _findings(tree) == []
    texts = {text for source in tree.values() for _, text, _ in _addresses(source)}
    assert texts >= _ALLOWED
    # The listing sees the mailed links, and the token is in their fragment.
    assert "{get_settings().frontend_base_url.rstrip('/')}/{page}#token={raw}" in texts


@pytest.mark.parametrize(
    "planted",
    [
        'f"{base}/verify-email?token={raw}"',
        'f"{base}/invite/{token}"',
        "f\"{s.frontend_base_url.rstrip('/')}/x?a={note_id}&k={secret}\"",
        'f"https://mycelium.example/x/{raw_code}"',
    ],
)
def test_a_link_that_carries_one_is_found(planted: str) -> None:
    assert len(_findings({"planted.py": f"url = {planted}\n"})) == 1
