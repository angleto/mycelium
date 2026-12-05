"""Where a webhook delivery may connect (task cb9174a9).

The sender used to check a destination with one DNS lookup and then let httpx
connect by name, which is a second lookup: a public name that answers with a
private address the second time reached that address. Its classifier, built
from ``is_private`` and friends, also let through 100.64.0.0/10 (shared address
space, where Kubernetes clusters commonly put pods) and fec0::/10.

Now ``DefaultSender`` sends through ``outbound_http.PublicOnlyTransport``: one
lookup, every address checked, the connection made to the address checked.
These tests drive the real sender over a fake network (``inner``) and a fake
resolver; the check between them is the production one.

Observed failing against the previous code on 2026-12-05:
- ``test_create_refuses_shared_and_site_local_space``: the old classifier
  accepted ``https://100.64.0.1/`` and ``https://[fec0::1]/``;
- ``test_a_send_connects_to_the_address_it_checked`` and
  ``test_a_name_that_rebinds_reaches_nothing``: with the sender built on the
  inner transport alone (no ``PublicOnlyTransport``, as before), the request
  reached the network under the name and the rebinding send was delivered.
"""

from __future__ import annotations

import httpx
import pytest

from mycelium_core.errors import UnprocessableError
from mycelium_core.services import webhooks as svc


class _Network(httpx.AsyncBaseTransport):
    """Records what the sender actually connected to; answers ``status``."""

    def __init__(self, status: int = 204, headers: dict[str, str] | None = None) -> None:
        self.requests: list[httpx.Request] = []
        self._status = status
        self._headers = headers or {}

    async def handle_async_request(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        return httpx.Response(self._status, headers=self._headers, request=request)


def _resolver(*answers: list[str]):
    """A resolver that gives ``answers`` in turn, one per lookup."""
    queue = list(answers)
    calls: list[str] = []

    async def resolve(host: str, port: int) -> list[str]:
        calls.append(host)
        return queue.pop(0)

    resolve.calls = calls  # type: ignore[attr-defined]  # test-only introspection
    return resolve


async def _send(sender: svc.DefaultSender, url: str = "https://hooks.example.org/in"):
    return await sender.send(url=url, headers={"x-test": "1"}, body=b"{}", timeout_s=5)


@pytest.mark.parametrize(
    "url",
    [
        "https://100.64.0.1/hook",
        "https://100.127.255.254/hook",
        "https://[fec0::1]/hook",
        "https://127.0.0.1/hook",
        "https://10.0.0.1/hook",
        "https://169.254.169.254/hook",
        "https://[::ffff:10.0.0.1]/hook",
        "http://1.1.1.1/hook",
    ],
)
async def test_create_refuses_shared_and_site_local_space(url: str) -> None:
    with pytest.raises(UnprocessableError):
        await svc.assert_safe_destination(url)


async def test_create_refuses_a_name_with_any_non_public_answer() -> None:
    with pytest.raises(UnprocessableError):
        await svc.assert_safe_destination(
            "https://hooks.example.org/in", resolve=_resolver(["93.184.216.34", "100.64.3.4"])
        )
    await svc.assert_safe_destination(
        "https://hooks.example.org/in", resolve=_resolver(["93.184.216.34"])
    )


async def test_a_send_connects_to_the_address_it_checked() -> None:
    net = _Network()
    result = await _send(svc.DefaultSender(inner=net, resolve=_resolver(["93.184.216.34"])))
    assert result.ok
    (req,) = net.requests
    assert req.url.host == "93.184.216.34"
    assert req.headers["host"] == "hooks.example.org"
    assert req.extensions["sni_hostname"] == "hooks.example.org"


async def test_a_name_that_rebinds_reaches_nothing() -> None:
    net = _Network()
    resolve = _resolver(["93.184.216.34"], ["10.0.0.5"])
    sender = svc.DefaultSender(inner=net, resolve=resolve)
    assert (await _send(sender)).ok
    second = await _send(sender)
    assert not second.ok
    assert second.error == "unsafe destination: not a public https address"
    # The refused send never reached the network, and the stored error names
    # no address.
    assert len(net.requests) == 1
    assert "10.0.0.5" not in (second.error or "")


async def test_a_redirect_is_not_followed() -> None:
    net = _Network(302, {"location": "https://10.0.0.1/steal"})
    result = await _send(svc.DefaultSender(inner=net, resolve=_resolver(["93.184.216.34"])))
    assert not result.ok
    assert result.status_code == 302
    assert len(net.requests) == 1
