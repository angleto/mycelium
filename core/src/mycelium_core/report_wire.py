"""The wire contract between an installation that reports and the one that
receives (docs/adr/0130 decisions 14-17): one module, used by both sides.

What travels:

- **Pairing** (``Endpoint.pair``), the one unsigned call: a one-time code the
  receiver's administrator read out, and the public half of an Ed25519 key
  the reporting installation generated. The answer names the source and the
  key's fingerprint, which both administrators compare.
- **Every other call** carries ``Authorization: Bearer <token>``: a JWT signed
  with that key (EdDSA), issued by the source (``iss`` = its id), for this
  audience, living at most ``MAX_LIFETIME`` seconds, used once (``jti``), and
  bound to one request: the endpoint's method (``htm``) and path (``htu``)
  and the SHA-256 of the exact body bytes (``bsh``).
- **Bodies** are JSON objects closed at every level: an unknown key is
  refused, so neither side stores what nobody decided to keep.

The path is the endpoint's own name under ``/report-intake``, not the URL the
request came in on: a proxy in front of the receiver may add a prefix, and
what the token must bind is which operation it authorises.

What this does not protect against: a stolen private key signs anything the
source could until the receiver revokes it; the clock skew tolerated
(``CLOCK_SKEW``) lengthens a token's life by that much; a query string is
not signed, which is why no endpoint reads one.
"""

from __future__ import annotations

import base64
import binascii
import datetime as dt
import enum
import hashlib
import re
import secrets
import time
import uuid
from dataclasses import dataclass
from typing import Annotated, Any

import jwt
from cryptography.hazmat.primitives.asymmetric.ed25519 import (
    Ed25519PrivateKey,
    Ed25519PublicKey,
)
from cryptography.hazmat.primitives.serialization import Encoding, PublicFormat
from pydantic import BaseModel, ConfigDict, Field

from mycelium_core.models.user_report import ReporterAction, ReportInterface

AUDIENCE = "mycelium-report-intake"
#: The longest a token may live, from its ``iat`` to its ``exp``.
MAX_LIFETIME = 120
#: How far the two clocks may disagree.
CLOCK_SKEW = 60
#: A pairing code: 8 characters of Crockford's base32, 40 bits.
PAIRING_CODE_LENGTH = 8
PAIRING_CODE_TTL = dt.timedelta(minutes=15)
_CROCKFORD = "0123456789ABCDEFGHJKMNPQRSTVWXYZ"
#: Bounds read before a body is parsed. A report's text is at most 10 000
#: characters, which JSON escapes to at most 6 bytes each; the rest is the
#: declared reporter and the context. Files do not travel on this channel.
REPORT_BODY_MAX = 128 * 1024
SMALL_BODY_MAX = 64 * 1024
TOKEN_HEADER_MAX = 4096


class Endpoint(enum.StrEnum):
    pair = "pair"
    reports = "reports"
    messages = "messages"
    seen = "seen"
    changes = "changes"
    status = "status"

    @property
    def method(self) -> str:
        return "GET" if self is Endpoint.status else "POST"

    @property
    def path(self) -> str:
        return f"/report-intake/{self.value}"


#: What this receiver accepts, so a reporting installation uses an endpoint
#: only where it exists. Answered by pairing and by ``status``.
ACCEPTS: tuple[str, ...] = tuple(e.value for e in Endpoint if e is not Endpoint.pair)


class WireError(Exception):
    """A token or a key the contract refuses. Says nothing of why to the
    caller: the receiver answers every such refusal alike."""


#: What reading a token or a body somebody else wrote can raise besides the
#: library's own refusal: a time that is infinite or a list, text nested past
#: the parser's depth, an integer longer than Python converts, a character no
#: encoding holds. Each is the caller's mistake and never a fault here.
UNREADABLE = (ValueError, TypeError, OverflowError, RecursionError)

_JTI = re.compile(r"[A-Za-z0-9_-]{8,64}")
_DIGEST = re.compile(r"[A-Za-z0-9_-]{43}")


# ---------------------------------------------------------------------------
# Keys and codes


def encode_public_key(key: Ed25519PublicKey) -> str:
    raw = key.public_bytes(Encoding.Raw, PublicFormat.Raw)
    return base64.urlsafe_b64encode(raw).rstrip(b"=").decode()


def decode_public_key(value: object) -> bytes:
    """The 32 raw bytes of an Ed25519 public key in its wire form, or
    ``WireError``. Loaded once, so a string of the right length that is not
    a point of the curve is refused here and not at the first signature."""
    if not isinstance(value, str) or len(value) > 64:
        raise WireError
    try:
        raw = base64.urlsafe_b64decode(value + "=" * (-len(value) % 4))
        Ed25519PublicKey.from_public_bytes(raw)
    except (binascii.Error, ValueError) as exc:
        raise WireError from exc
    return raw


def fingerprint(raw_public_key: bytes) -> str:
    """What both administrators compare: the first 64 bits of the key's
    SHA-256, in four groups."""
    h = hashlib.sha256(raw_public_key).hexdigest()[:16]
    return "-".join(h[i : i + 4] for i in range(0, 16, 4))


def new_pairing_code() -> str:
    return "".join(secrets.choice(_CROCKFORD) for _ in range(PAIRING_CODE_LENGTH))


_LOOKALIKES = str.maketrans("OIL", "011")


def normalize_pairing_code(code: str) -> str:
    """The code as typed, read as Crockford's base32 reads it: case and
    separators ignored, and the letters people mistake for digits read as
    those digits."""
    out = code.strip().upper().replace("-", "").replace(" ", "")
    return out.translate(_LOOKALIKES)


# ---------------------------------------------------------------------------
# Tokens


def body_hash(body: bytes) -> str:
    return base64.urlsafe_b64encode(hashlib.sha256(body).digest()).rstrip(b"=").decode()


def sign(
    private_key: Ed25519PrivateKey,
    *,
    source_id: uuid.UUID,
    endpoint: Endpoint,
    body: bytes,
    now: float | None = None,
    lifetime: int = MAX_LIFETIME,
    jti: str | None = None,
) -> str:
    """The token for one request of ``endpoint`` carrying exactly ``body``."""
    issued = int(now if now is not None else time.time())
    claims = {
        "iss": str(source_id),
        "aud": AUDIENCE,
        "iat": issued,
        "exp": issued + lifetime,
        "jti": jti or secrets.token_urlsafe(16),
        "htm": endpoint.method,
        "htu": endpoint.path,
        "bsh": body_hash(body),
    }
    return jwt.encode(claims, private_key, algorithm="EdDSA")


def bearer(authorization: str | None) -> str:
    """The token of an ``Authorization`` header, or ``WireError``."""
    if not authorization or len(authorization) > TOKEN_HEADER_MAX:
        raise WireError
    scheme, _, token = authorization.partition(" ")
    if scheme.lower() != "bearer" or not token:
        raise WireError
    return token


def claimed_issuer(token: str) -> uuid.UUID:
    """The source a token says it comes from, read before its signature is
    checked, to find the key to check it with. Nothing else is trusted."""
    try:
        if jwt.get_unverified_header(token).get("alg") != "EdDSA":
            raise WireError
        iss = jwt.decode(token, options={"verify_signature": False}).get("iss")
        return uuid.UUID(str(iss))
    except (jwt.PyJWTError, *UNREADABLE) as exc:
        raise WireError from exc


@dataclass(frozen=True, slots=True)
class Claims:
    source_id: uuid.UUID
    jti: str
    expires_at: dt.datetime
    body_hash: str


def verify(
    token: str, raw_public_key: bytes, *, endpoint: Endpoint, now: float | None = None
) -> Claims:
    """The claims of a token signed by ``raw_public_key`` for ``endpoint``,
    or ``WireError``. The body is not read here: its hash is returned, for
    the caller to compare once the body is in."""
    key = Ed25519PublicKey.from_public_bytes(raw_public_key)
    at = now if now is not None else time.time()
    try:
        claims: dict[str, Any] = jwt.decode(
            token,
            key,
            algorithms=["EdDSA"],
            audience=AUDIENCE,
            leeway=CLOCK_SKEW,
            options={"require": ["iss", "aud", "iat", "exp", "jti", "htm", "htu", "bsh"]},
        )
    except (jwt.PyJWTError, *UNREADABLE) as exc:
        raise WireError from exc
    iat, exp = claims["iat"], claims["exp"]
    if not isinstance(iat, int | float) or not isinstance(exp, int | float):
        raise WireError
    if exp < iat or exp - iat > MAX_LIFETIME or iat > at + CLOCK_SKEW or exp + CLOCK_SKEW < at:
        raise WireError
    if claims["htm"] != endpoint.method or claims["htu"] != endpoint.path:
        raise WireError
    jti, bsh = claims["jti"], claims["bsh"]
    if not isinstance(jti, str) or not _JTI.fullmatch(jti):
        raise WireError
    if not isinstance(bsh, str) or not _DIGEST.fullmatch(bsh):
        raise WireError
    return Claims(
        source_id=uuid.UUID(str(claims["iss"])),
        jti=jti,
        expires_at=dt.datetime.fromtimestamp(exp + CLOCK_SKEW, tz=dt.UTC),
        body_hash=bsh,
    )


# ---------------------------------------------------------------------------
# Bodies


class _Closed(BaseModel):
    model_config = ConfigDict(extra="forbid")


class ClientInfo(_Closed):
    system: str = Field(default="", max_length=200)
    instance: str = Field(default="", max_length=200)
    build: str = Field(default="", max_length=200)


class PairIn(_Closed):
    pairing_code: str = Field(min_length=1, max_length=32)
    public_key: str = Field(min_length=1, max_length=64)
    client: ClientInfo = Field(default_factory=ClientInfo)


class PairOut(_Closed):
    source_id: uuid.UUID
    source_name: str
    key_fingerprint: str
    accepts: list[str]


class DeclaredReporter(_Closed):
    """Who reported, as the reporting installation says: shown as declared,
    never matched to a person here."""

    name: str = Field(min_length=1, max_length=200)
    handle: str = Field(min_length=1, max_length=120)


class WireContext(_Closed):
    route: str | None = Field(default=None, max_length=500)
    viewport: str | None = Field(default=None, pattern=r"^\d{1,5}x\d{1,5}$")
    user_agent: str | None = Field(default=None, max_length=500)
    build: str | None = Field(default=None, max_length=100)


#: Names one attempt, so a retry is told from a second thing to say. Printable
#: ASCII: it is compared, never read, and a character the store refuses would
#: fail at every retry.
IdempotencyKey = Annotated[str, Field(pattern=r"^[!-~]{1,200}$")]


class ReportIn(_Closed):
    idempotency_key: IdempotencyKey
    body: str = Field(min_length=1, max_length=10_000)
    reporter: DeclaredReporter
    interface: ReportInterface
    context: WireContext = Field(default_factory=WireContext)


class MessageIn(_Closed):
    idempotency_key: IdempotencyKey
    report_id: uuid.UUID
    body: str = Field(default="", max_length=5_000)
    action: ReporterAction | None = None
    #: Who wrote it on the reporting installation, as declared.
    author: DeclaredReporter


class SeenIn(_Closed):
    report_id: uuid.UUID
    message_ids: list[uuid.UUID] = Field(min_length=1, max_length=100)


class ChangesIn(_Closed):
    after: int = Field(default=0, ge=0, lt=2**63)
    limit: int = Field(default=50, ge=1, le=100)


class SnapshotMessage(_Closed):
    """A message the receiver's operators wrote to the reporter."""

    id: uuid.UUID
    body: str
    asks_answer: bool
    open_question: bool
    author_handle: str
    created_at: dt.datetime


class ReportSnapshot(_Closed):
    report_id: uuid.UUID
    phase: str
    withdrawn_at: dt.datetime | None
    confirmed_at: dt.datetime | None
    messages: list[SnapshotMessage]


class ChangesOut(_Closed):
    cursor: int
    more: bool
    reports: list[ReportSnapshot]


class StatusOut(_Closed):
    source_id: uuid.UUID
    source_name: str
    #: Whether a report filed now would be accepted: reports are on here and
    #: have a destination.
    accepting: bool
    accepts: list[str]
