"""One spelling per push endpoint (task fcdd05c4, second correction).

The endpoint is the key of whose a device is (``push_endpoint_owners``), so
every spelling the client sends to the same push resource must come out of
``canonical_endpoint`` as one string, and the database must refuse any other
spelling written by any path. The verification of 2026-12-08 registered a
member's endpoint for a second person as ``FCM.googleapis.com``,
``:443``, ``:`` and a trailing ``?``: four owners of one device.

Two halves are pinned here: the function (aliases meet, ambiguous forms are
refused, and only the shape each push service hands out has a key, since the
third verification keyed ``?x=y`` appended to a Mozilla endpoint apart from
the device it reaches) and its agreement with the database CHECK, read on
the real engine, since Python's ``re`` and PostgreSQL's regular expressions
are two readers of one pattern.
"""

from __future__ import annotations

import re

import pytest
import sqlalchemy as sa

from mycelium_core import push_endpoints
from mycelium_core.config import get_settings
from mycelium_core.push_endpoints import (
    CANONICAL_ENDPOINT_PATTERN,
    DEFAULT_PUSH_SERVICE_HOSTS,
    EndpointRefused,
    canonical_endpoint,
    endpoint_refusal,
    normalise_hosts,
)

FCM = "https://fcm.googleapis.com/fcm/send/dX1:APA91b-_x"
MOZILLA = "https://updates.push.services.mozilla.com/wpush/v2/gAAAAABk-x_y"
APPLE = "https://web.push.apple.com/QGt-x_yZ"
WNS = "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2Bab%2F%3D"

# Each spelling reaches the same resource: the client sends the same request
# for it, or RFC 3986 section 6.2.2 makes it equivalent (case of scheme, host
# and percent-encoding digits, default port, encoded unreserved characters).
ALIASES = {
    FCM: (
        "HTTPS://fcm.googleapis.com/fcm/send/dX1:APA91b-_x",
        "https://FCM.GoogleApis.COM/fcm/send/dX1:APA91b-_x",
        "https://fcm.googleapis.com:443/fcm/send/dX1:APA91b-_x",
        "https://fcm.googleapis.com:0443/fcm/send/dX1:APA91b-_x",
        "https://fcm.googleapis.com:/fcm/send/dX1:APA91b-_x",
        "https://fcm.googleapis.com/fcm/send/dX1:APA91b-_x?",
        "https://fcm.googleapis.com/fcm/send/dX1:APA91b-_x#",
        "https://fcm.googleapis.com/fcm/send/dX1:APA91b-_x?#",
        "https://fcm.googleapis.com/fcm/send/%64X1:APA91b-_x",
        "https://fcm.googleapis.com/fcm/send/d%58%31:APA91b-_x",
        "https://fcm.googleapis.com/fcm/send/dX1%3aAPA91b-_x",
        "https://fcm.googleapis.com/%66cm/send/dX1:APA91b%2D%5F%78",
        # FCM hands out both prefixes for one registration token; they are
        # keyed as one (push_endpoints.PUSH_SERVICES says why).
        "https://fcm.googleapis.com/wp/dX1:APA91b-_x",
        "https://FCM.googleapis.com/w%70/dX1:APA91b-_x",
    ),
    MOZILLA: (
        "https://updates.push.services.mozilla.com:443/wpush/v2/gAAAAABk-x_y?",
        "https://updates.push.services.mozilla.com/wpush/%762/gAAAAABk%2Dx_y",
    ),
    APPLE: ("https://Web.Push.Apple.com/QGt-x_yZ#", "https://web.push.apple.com/%51Gt-x_yZ"),
    WNS: (
        "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2bab%2f%3d",
        "https://WNS2-PAR02P.notify.windows.com:443/w/?token=BQYAAAB%2bab%2F%3d",
        "https://wns2-par02p.notify.windows.com/w/?%74oken=%42QYAAAB%2Bab%2F%3D#",
    ),
    "https://fcm.googleapis.com/fcm/send/x%C3%A9": ("https://fcm.googleapis.com/fcm/send/x%c3%a9",),
}

# Forms with no single reading: refused rather than folded onto a guess.
REFUSED = (
    # IDN: never IDNA-mapped, so a Unicode spelling of a listed host is not
    # folded onto it.
    "https://ｆcm.googleapis.com/x",  # noqa: RUF001 -- the fullwidth f is the attack
    "https://fcm.googleapis.cöm/x",
    "https://fcm.googleapİs.com/x",
    "https://fcm。googleapis.com/x",
    # Characters the client would percent-encode: two spellings of one byte.
    "https://fcm.googleapis.com/fcm/send/é",
    'https://fcm.googleapis.com/fcm/send/a"b',
    "https://fcm.googleapis.com/fcm/send/a{b}",
    "https://fcm.googleapis.com/fcm/send/a`b",
    # Malformed percent-encoding.
    "https://fcm.googleapis.com/fcm/send/x%",
    "https://fcm.googleapis.com/fcm/send/x%4",
    "https://fcm.googleapis.com/fcm/send/x%zz",
    # Path segments a client removes or a server collapses.
    "https://fcm.googleapis.com/fcm/send//x",
    "https://fcm.googleapis.com//fcm/send/x",
    "https://fcm.googleapis.com/fcm/send/./x",
    "https://fcm.googleapis.com/fcm/x/../send/x",
    "https://fcm.googleapis.com/fcm/%2e%2E/send/x",
    "https://fcm.googleapis.com/fcm/send/x/.",
    "https://fcm.googleapis.com/fcm/send/x/%2E%2e",
    # A fragment with content, and queries that are not one name=value pair.
    "https://fcm.googleapis.com/fcm/send/x#frag",
    "https://fcm.googleapis.com/fcm/send/x?a",
    "https://fcm.googleapis.com/fcm/send/x?a=",
    "https://fcm.googleapis.com/fcm/send/x?=b",
    "https://fcm.googleapis.com/fcm/send/x?a=b&c=d",
    "https://fcm.googleapis.com/fcm/send/x?a=b&",
    "https://fcm.googleapis.com/fcm/send/x?a=b;c",
    "https://fcm.googleapis.com/fcm/send/x?a=b+c",
    "https://fcm.googleapis.com/fcm/send/x?a=b=c",
    # Not a host, not the https port, not https, credentials.
    "https://[::1]/x",
    "https://fcm.googleapis.com./x",
    "https://fcm.googleapis.com:8443/x",
    "http://fcm.googleapis.com/x",
    "https://u@fcm.googleapis.com/x",
    # Not a push service, or not the shape the service hands out: a query on
    # a service that hands out none, another path, a trailing slash, a
    # parameter, a second segment (push_endpoints.PUSH_SERVICES).
    "https://push.example/fcm/send/x",
    "https://notify.windows.com/w/?token=x",
    "https://fcm.googleapis.com/",
    "https://fcm.googleapis.com/x",
    "https://fcm.googleapis.com/fcm/send/",
    "https://fcm.googleapis.com/fcm/send/x/",
    "https://fcm.googleapis.com/fcm/send/x/y",
    "https://fcm.googleapis.com/fcm/send/x;p=1",
    "https://fcm.googleapis.com/fcm/send/x?x=y",
    "https://fcm.googleapis.com/fcm/send/x?token=y",
    "https://fcm.googleapis.com/wp/x?x=y",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAA?x=y",
    "https://updates.push.services.mozilla.com/wpush/gAAAA",
    "https://updates.push.services.mozilla.com/wpush/v3/gAAAA",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAA==",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAA%3D",
    "https://updates.push.services.mozilla.com/wpush/v2/gAAAA/",
    "https://updates.push.services.mozilla.com/wpush/v2/gA~A",
    "https://updates.push.services.mozilla.com/m/gAAAA",
    "https://web.push.apple.com/QGt?x=y",
    "https://web.push.apple.com/QGt/",
    "https://web.push.apple.com/QGt/x",
    "https://web.push.apple.com/QGt;x",
    "https://wns2-par02p.notify.windows.com/w/?Token=x",
    "https://wns2-par02p.notify.windows.com/w/?x=y",
    "https://wns2-par02p.notify.windows.com/w?token=x",
    "https://wns2-par02p.notify.windows.com/w/x?token=x",
    "https://wns2-par02p.notify.windows.com/w/",
)


@pytest.mark.parametrize(("canonical", "alias"), [(c, a) for c, al in ALIASES.items() for a in al])
def test_every_spelling_of_one_resource_is_one_string(canonical: str, alias: str) -> None:
    assert canonical_endpoint(alias) == canonical
    assert canonical_endpoint(canonical) == canonical


@pytest.mark.parametrize("endpoint", REFUSED)
def test_a_form_with_no_single_reading_is_refused(endpoint: str) -> None:
    with pytest.raises(EndpointRefused):
        canonical_endpoint(endpoint)
    assert endpoint_refusal(endpoint, DEFAULT_PUSH_SERVICE_HOSTS) is not None


def test_the_url_as_written_is_what_the_send_rules_are_asked_of() -> None:
    """The URL stored and sent is the one written, so the send rules read it
    as written: a non-canonical spelling of a push service is sent as is,
    a fragment of any length is refused (a browser never writes one), and
    httpx, which sends, must connect where the key says."""
    for written in (
        "HTTPS://FCM.googleapis.com:443/fcm/send/dX1:APA91b-_x",
        "https://wns2-par02p.notify.windows.com/w/?token=BQYAAAB%2bab%2f%3d",
        "https://fcm.googleapis.com/fcm/send/dX1:APA91b-_x?",
    ):
        assert endpoint_refusal(written, DEFAULT_PUSH_SERVICE_HOSTS) is None, written
    assert endpoint_refusal(FCM + "#", DEFAULT_PUSH_SERVICE_HOSTS) == "fragment"


def test_a_url_httpx_reads_elsewhere_is_refused(monkeypatch: pytest.MonkeyPatch) -> None:
    """The last guard on the URL as written: whatever its key, the client
    must connect to the host the key names. Here the key is forged to name
    a listed host for a URL that does not."""
    monkeypatch.setattr(
        push_endpoints, "canonical_endpoint", lambda endpoint: "https://fcm.googleapis.com/x"
    )
    refusal = endpoint_refusal("https://attacker.example/x", DEFAULT_PUSH_SERVICE_HOSTS)
    assert refusal == "the client would connect elsewhere"


def test_the_push_services_in_use_are_accepted_as_they_hand_out_endpoints() -> None:
    for endpoint in (
        FCM,
        "https://updates.push.services.mozilla.com/wpush/v1/gAAAAABk-x_y",
        MOZILLA,
        APPLE,
        WNS,
    ):
        assert canonical_endpoint(endpoint) == endpoint
        assert endpoint_refusal(endpoint, DEFAULT_PUSH_SERVICE_HOSTS) is None
    assert (
        endpoint_refusal("https://fcm.googleapis.com/wp/dX1:APA91b-_x", DEFAULT_PUSH_SERVICE_HOSTS)
        is None
    )


@pytest.mark.parametrize(
    "entry",
    ["push.example", ".googleapis.com", "push.apple.com", ".push.apple.com", "notify.windows.com"],
)
def test_a_host_of_no_known_push_service_is_refused_at_startup(entry: str) -> None:
    """A host whose endpoints have no grammar here has no key, so listing it
    could only make devices nobody may register."""
    with pytest.raises(ValueError, match="known push service"):
        normalise_hosts([entry])
    assert normalise_hosts(["wns2-par02p.notify.windows.com"]) == ["wns2-par02p.notify.windows.com"]


def test_dot_segments_are_refused_by_the_path_rule_itself() -> None:
    """httpx removes dot segments too, so the read-back below would also
    refuse them; the path rule is asked on its own so neither layer leans
    on the other."""
    for path in ("/a/../b", "/a/./b", "/a/%2E%2e/b", "/a/.", "/a/.."):
        with pytest.raises(EndpointRefused, match="dot segment"):
            push_endpoints._canonical_path(path)


def test_what_the_client_would_send_differently_is_refused(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The last guard: whatever the parsing rules let through, the stored
    string must be the one httpx sends. Here the path rule and the service's
    shape are switched off, and the read-back still refuses a path httpx
    would rewrite."""
    monkeypatch.setattr(push_endpoints, "_canonical_path", lambda path: path)
    monkeypatch.setattr(push_endpoints, "_SERVICE_KEYS", {"fcm": re.compile(".*")})
    with pytest.raises(EndpointRefused, match="another URL"):
        canonical_endpoint("https://fcm.googleapis.com/fcm/x/../send/y")


def _corpus() -> list[str]:
    out = [*ALIASES, *(a for al in ALIASES.values() for a in al), *REFUSED]
    out += [
        "https://fcm.googleapis.com/fcm/send/x%41",
        "https://fcm.googleapis.com/fcm/send/x%21",
        "https://fcm.googleapis.com/fcm/send/x!",
        "https://fcm.googleapis.com/fcm/send/x%2F",
        "https://fcm.googleapis.com/fcm/send/x%2f",
        "https://fcm.googleapis.com/fcm/send/x%3F",
        "https://fcm.googleapis.com/fcm/send/x%25",
        "https://fcm.googleapis.com/fcm/send/x/",
        "https://fcm.googleapis.com/fcm/send/x?a=%41",
        "https://fcm.googleapis.com/fcm/send/x?a=%21",
        "https://fcm.googleapis.com/fcm/send/x?a=!",
        "https://fcm.googleapis.com/fcm/send/x?a=%3A",
        "https://fcm.googleapis.com/fcm/send/x?a=%3a",
        "https://fcm.googleapis.com/fcm/send/x?a=b#",
        "https://wns2-par02p.notify.windows.com/w/?token=a%41",
        "https://wns2-par02p.notify.windows.com/w/?token=a%21",
        "https://wns2-par02p.notify.windows.com/w/?token=a!",
        "https://wns2-par02p.notify.windows.com/w/?token=a%3A",
        "https://wns2-par02p.notify.windows.com/w/?token=a%3a",
        "https://fcm.googleapis.com/fcm/send/..x",
        "https://fcm.googleapis.com/fcm/send/.x",
        "https://fcm.googleapis.com/fcm/send/x/..",
        "https://fcm.googleapis.com/fcm/send/x/..?a=b",
        "https://169.254.169.254/x",
    ]
    # Every byte, percent-encoded both ways and as itself, inside the token of
    # each service's shape and at the start of it.
    shapes = (
        "https://fcm.googleapis.com/fcm/send/a{}b",
        "https://fcm.googleapis.com/fcm/send/{}b",
        "https://fcm.googleapis.com/wp/a{}b",
        "https://updates.push.services.mozilla.com/wpush/v1/a{}b",
        "https://web.push.apple.com/a{}b",
        "https://web.push.apple.com/{}b",
        "https://wns2-par02p.notify.windows.com/w/?token=a{}b",
        "https://wns2-par02p.notify.windows.com/w/?to{}en=ab",
    )
    for byte in range(256):
        for digits in (f"{byte:02X}", f"{byte:02x}"):
            out += [shape.format(f"%{digits}") for shape in shapes]
    for code in range(0x21, 0x7F):
        out += [shape.format(chr(code)) for shape in shapes]
    return out


def test_the_pattern_accepts_exactly_what_the_function_returns() -> None:
    """In Python: a string matches the pattern if and only if the function
    returns it unchanged."""
    pattern = re.compile(CANONICAL_ENDPOINT_PATTERN)
    for endpoint in _corpus():
        try:
            fixed_point = canonical_endpoint(endpoint) == endpoint
        except EndpointRefused:
            fixed_point = False
        assert bool(pattern.fullmatch(endpoint)) is fixed_point, endpoint


def test_the_database_check_is_the_pattern_and_reads_it_the_same_way() -> None:
    """In PostgreSQL, on the CHECK the migrations installed: the definition is
    the pattern, and it accepts a string if and only if the function returns
    it unchanged."""
    corpus = _corpus()
    engine = sa.create_engine(get_settings().database_url_sync)
    try:
        with engine.connect() as conn:
            definition = conn.execute(
                sa.text(
                    "SELECT pg_get_constraintdef(oid) FROM pg_constraint"
                    " WHERE conrelid = 'push_subscriptions'::regclass"
                    " AND conname = 'ck_push_subscriptions_endpoint_key_canonical'"
                )
            ).scalar_one()
            verdicts = conn.execute(
                sa.text("SELECT e, e ~ :p FROM unnest(CAST(:es AS text[])) AS e"),
                {"p": CANONICAL_ENDPOINT_PATTERN, "es": corpus},
            ).all()
    finally:
        engine.dispose()
    assert CANONICAL_ENDPOINT_PATTERN.replace("'", "''") in definition
    assert len(verdicts) == len(corpus)
    for endpoint, matches in verdicts:
        try:
            fixed_point = canonical_endpoint(endpoint) == endpoint
        except EndpointRefused:
            fixed_point = False
        assert matches is fixed_point, endpoint
