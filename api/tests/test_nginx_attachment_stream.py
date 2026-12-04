"""The edge lets a streaming attachment upload reach the backend whole.

``POST /api/attachments/stream`` is the route whose limit the backend
enforces while it reads (``attachment_stream_max_bytes``, 512 MiB by
default). Under the server-wide ``client_max_body_size 12m`` nginx answered
every upload over 12 MB with an HTML 413 before the backend saw a byte:
measured in production on 2026-12-04 with a 17 MB recording.

This is a static check of ``docker/nginx.conf``, and that is its limit: it
asserts the directives are there, not how nginx behaves with them. The
behaviour was verified on 2026-12-04 by running the image's nginx
(nginx:1.27-alpine, 1.27.5, the version production reports) on this file in
front of an upstream that counts the bytes it receives:

- previous file: 17 MB and 20 MB uploads 413, by Content-Length and chunked;
  even a 1 MB upload was spooled to a temporary file inside the container;
- this file: 1 MB, 17 MB and 20 MB arrive whole, by Content-Length and
  chunked, nothing is spooled to disk, and another route is still 413 at 20 MB.

Against the previous file this test fails on the missing location (observed
2026-12-04).

Not covered, measured the same day with the backend's pinned uvicorn and
FastAPI behind this file: when the backend refuses a body over its cap and
closes the connection while nginx is still sending, a Content-Length upload
usually gets nginx's 502 instead of the backend's JSON 413 (a chunked upload
gets the 413). Tracked as task e4b1371b.
"""

from __future__ import annotations

import re
from pathlib import Path

_CONF = Path(__file__).resolve().parents[2] / "docker" / "nginx.conf"
_LOCATION = "= /api/attachments/stream"


def _blocks() -> dict[str, str]:
    text = _CONF.read_text(encoding="utf-8")
    return {
        m.group(1).strip(): m.group(2)
        for m in re.finditer(r"^[ \t]*location\s+([^{\n]+)\{([^}]*)\}", text, re.MULTILINE)
    }


def _directive(block: str, name: str) -> list[str]:
    return re.findall(rf"^\s*{name}\s+([^;]+);", block, re.MULTILINE)


def test_the_stream_route_has_its_own_location() -> None:
    blocks = _blocks()
    assert _LOCATION in blocks
    # Exact match, so the /api/ prefix block (and its server-wide cap) never
    # takes this path; the query string is not part of the match.
    assert _directive(blocks[_LOCATION], "proxy_pass") == [
        "http://mycelium-backend.mycelium-production.svc.cluster.local:80/attachments/stream"
    ]


def test_nginx_does_not_cap_the_stream_body() -> None:
    """The backend is the only authority on the size of a streamed upload."""
    assert _directive(_blocks()[_LOCATION], "client_max_body_size") == ["0"]


def test_nginx_does_not_spool_the_stream_body_to_disk() -> None:
    block = _blocks()[_LOCATION]
    assert _directive(block, "proxy_request_buffering") == ["off"]
    # Without HTTP/1.1 nginx cannot pass a chunked body through unbuffered.
    assert _directive(block, "proxy_http_version") == ["1.1"]


def test_the_forwarding_headers_match_the_api_block() -> None:
    """The backend reads the same forwarded headers whichever block sent the
    request (issuer, client address)."""
    blocks = _blocks()

    def headers(block: str) -> set[str]:
        return {
            h.split()[0]
            for h in _directive(block, "proxy_set_header")
            if h.split()[0] not in {"Upgrade", "Connection"}
        }

    assert headers(blocks[_LOCATION]) == headers(blocks["/api/"])
