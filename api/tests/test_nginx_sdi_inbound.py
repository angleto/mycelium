"""The web host never forwards to sdi-inbound: SdI reaches it only through mutual TLS.

sdi-inbound trusts what arrives because Traefik checked the caller's client
certificate on sdi.mycelium.xeno.garden (TLSOption sdi-mtls, mycelium-deploy);
it does not verify the XAdES signature of the notifications. Until 2026-12-14
docker/nginx.conf still carried `location /sdi/` with a proxy_pass to
sdi-inbound, left from before the reception URL moved to the dedicated host,
and the web host asks for no client certificate: a GET of
https://mycelium.xeno.garden/sdi/notification, without one, was answered by
sdi-inbound (405 application/json from FastAPI), so a POST would have been
ingested.

This is a static check of ``docker/nginx.conf``, and that is its limit: it
asserts what the file says, not how nginx resolves it. The resolution was
verified by running nginx:1.27-alpine, the frontend image's base, on each file
(2026-12-14, the upstreams mapped to an address with nothing listening): with
the old file POST and GET /sdi/notification were proxied (502 from the missing
upstream), with this one both answered 404, and / still served the SPA.
"""

from __future__ import annotations

import re
from pathlib import Path

_CONF = Path(__file__).resolve().parents[2] / "docker" / "nginx.conf"


def _blocks() -> dict[str, str]:
    text = _CONF.read_text(encoding="utf-8")
    return {
        m.group(1).strip(): m.group(2)
        for m in re.finditer(r"^[ \t]*location\s+([^{\n]+)\{([^}]*)\}", text, re.MULTILINE)
    }


def test_no_location_proxies_to_sdi_inbound() -> None:
    """Seen failing on the file before this test: `location /sdi/` proxied to
    mycelium-sdi-inbound.mycelium-production.svc.cluster.local:8000."""
    text = _CONF.read_text(encoding="utf-8")
    assert not re.search(r"proxy_pass\s+\S*sdi-inbound", text)


def test_paths_under_sdi_are_answered_404_on_this_host() -> None:
    blocks = _blocks()
    assert "/sdi/" in blocks
    assert re.search(r"\breturn\s+404\s*;", blocks["/sdi/"])
    assert "proxy_pass" not in blocks["/sdi/"]
