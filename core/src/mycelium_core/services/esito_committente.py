"""EsitoCommittente outbound (ADR-0011 v1.1): we (as cessionario) build,
sign and persist the NotificaEsitoCommittente that tells SdI whether we
accept or reject a received invoice.

The wire shape is governed by ``MessaggiTypes_v1.1.xsd``:
``NotificaEsitoCommittente_Type`` carries IdentificativoSdI, optional
RiferimentoFattura, Esito (EC01 accepted | EC02 rejected), optional
Descrizione, optional MessageIdCommittente, and an optional XMLDSig
``ds:Signature`` enveloped in the root. Real SdI submissions require the
signature; this module produces an enveloped XMLDSig with ``signxml``.

Transport is opt-in: when ``MYCELIUM_SDI_CHANNEL=sdicoop`` and the mTLS
endpoint + client cert/key are configured, the persisted EC is POSTed to
SdI via ``services.sdi_transport.send_esito_via_sdicoop`` in the same
service call; the SdI ack is appended to the audit row's ``payload``.
With any of those missing (the default dev/test posture) the persistence
is the only side effect, so the call stays usable offline.

What stays out of scope here:
- Qualified signature (CAdES/XAdES with EU-trusted CA): post-v1.1, the
  XMLDSig is sufficient for the buyer-side EC submission to AdE.
- Retry strategy for a transient transport failure. We currently log the
  exception into the payload but do not auto-retry; an operator (or a
  follow-up worker) replays the EC by re-submitting via the API, which
  picks the next message_id and produces a fresh audit row.
"""

from __future__ import annotations

import datetime
import logging
import uuid

import httpx
import lxml.etree as ET
from signxml.algorithms import (
    DigestAlgorithm,
    SignatureConstructionMethod,
    SignatureMethod,
)
from signxml.signer import XMLSigner
from sqlalchemy import select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.ext.asyncio import AsyncSession

from mycelium_core.config import get_settings
from mycelium_core.errors import DomainError, NotFoundError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.invoice import BuyerVerdict
from mycelium_core.models.sdi_notification import ReceivedInvoiceNotification
from mycelium_core.models.sdi_received import ReceivedInvoice
from mycelium_core.services import audit
from mycelium_core.services.economics import require_owner
from mycelium_core.services.sdi_notification_xsd import NS_MESSAGGI, validate_sdi_notification
from mycelium_core.services.sdi_transport import esito_filename, send_esito_via_sdicoop
from mycelium_core.services.system_settings import get_sdi_intermediary_id_codice

_log = logging.getLogger(__name__)

# EC esito codes -> committente verdict mapping. The XSD restricts the
# Esito element to exactly these two values (EC01 ACCETTAZIONE, EC02
# RIFIUTO); see MessaggiTypes_v1.1.xsd.
_ESITO_VERDICT: dict[str, BuyerVerdict] = {
    "EC01": BuyerVerdict.accepted,
    "EC02": BuyerVerdict.rejected,
}


def _load_signing_material() -> tuple[bytes, bytes]:
    """Return (key_pem, cert_pem) from settings. Raises ``DomainError`` if
    EC outbound was not provisioned, so the operator gets a precise error
    instead of a cryptic libxml failure deep inside signxml."""
    s = get_settings()
    if not s.sdi_ec_signing_key_pem or not s.sdi_ec_signing_cert_pem:
        raise DomainError(
            MessageCode.DOMAIN_ERROR,
            detail=(
                "EC outbound not provisioned: set sdi_ec_signing_key_pem / sdi_ec_signing_cert_pem"
            ),
        )
    return s.sdi_ec_signing_key_pem.encode(), s.sdi_ec_signing_cert_pem.encode()


def build_esito_committente_xml(
    *,
    identificativo_sdi: str,
    esito: str,
    descrizione: str | None = None,
    message_id_committente: str | None = None,
) -> bytes:
    """Build the unsigned ``NotificaEsitoCommittente`` element and sign it
    with an XMLDSig enveloped signature. Returns the signed XML bytes ready
    for SdI submission.

    The element layout mirrors ``MessaggiTypes_v1.1`` exactly (root in the
    messaggi namespace, children unqualified). XSD validation of the signed
    bytes is run as a self-check; a configuration that produces an invalid
    payload fails here instead of being silently shipped to SdI.
    """
    if esito not in _ESITO_VERDICT:
        raise DomainError(
            MessageCode.DOMAIN_ERROR, detail=f"esito must be EC01 or EC02, got {esito!r}"
        )

    root = ET.Element(
        f"{{{NS_MESSAGGI}}}NotificaEsitoCommittente",
        nsmap={"m": NS_MESSAGGI},
        attrib={"versione": "1.0"},
    )
    ET.SubElement(root, "IdentificativoSdI").text = identificativo_sdi
    ET.SubElement(root, "Esito").text = esito
    if descrizione:
        ET.SubElement(root, "Descrizione").text = descrizione
    if message_id_committente:
        ET.SubElement(root, "MessageIdCommittente").text = message_id_committente

    key_pem, cert_pem = _load_signing_material()
    signer = XMLSigner(
        method=SignatureConstructionMethod.enveloped,
        signature_algorithm=SignatureMethod.RSA_SHA256,
        digest_algorithm=DigestAlgorithm.SHA256,
    )
    # signxml accepts the key as PEM bytes directly (no need to materialise
    # a cryptography key object, which would yield a union type wider than
    # signxml's signature). The cert is passed as the PEM text.
    signed = signer.sign(root, key=key_pem, cert=cert_pem.decode("ascii"))

    payload: bytes = ET.tostring(signed, xml_declaration=True, encoding="UTF-8")
    # Self-check: a misconfigured signer is a deploy bug; surface it here
    # rather than at the SdI esito.
    errors = validate_sdi_notification(payload)
    if errors:
        raise DomainError(
            MessageCode.DOMAIN_ERROR,
            detail="generated EC fails XSD: " + "; ".join(errors[:3]),
        )
    return payload


async def send_esito_committente(
    session: AsyncSession,
    *,
    org_id: uuid.UUID,
    actor_id: uuid.UUID,
    received_invoice_id: uuid.UUID,
    esito: str,
    descrizione: str | None = None,
) -> ReceivedInvoiceNotification:
    """Build the signed EC, persist it on ``received_invoice_notifications``
    with ``direction='out'`` and update the denormalized committente verdict
    on the parent received invoice. The actual SdI submission is decoupled
    from this call (handled by a transport adapter, F7c) -- this is the
    durable persistence step.

    The owner's, and asked before the received invoice is looked up: a
    supplier's invoice is the workspace's money, and a member answered
    "not found" for a guessed id and accepted for a real one learned which
    received invoices exist (docs/adr/0109).
    """
    await require_owner(session, org_id=org_id, actor_id=actor_id)
    ri = (
        await session.execute(
            select(ReceivedInvoice).where(ReceivedInvoice.id == received_invoice_id)
        )
    ).scalar_one_or_none()
    if ri is None:
        raise NotFoundError(MessageCode.DOMAIN_ERROR, detail="received_invoice not found")

    message_id = uuid.uuid4().hex[:14]
    signed_xml = build_esito_committente_xml(
        identificativo_sdi=ri.identificativo_sdi,
        esito=esito,
        descrizione=descrizione,
        message_id_committente=message_id,
    )

    notif = ReceivedInvoiceNotification(
        org_id=org_id,
        received_invoice_id=ri.id,
        kind="EC",
        direction="out",
        file_name=None,
        message_id=message_id,
        raw_xml=signed_xml,
        payload={"esito": esito, "descrizione": descrizione},
    )
    session.add(notif)

    verdict = _ESITO_VERDICT[esito]
    ri.buyer_verdict = verdict
    ri.buyer_verdict_at = datetime.datetime.now(tz=datetime.UTC)
    ri.version += 1

    try:
        await session.flush()
    except IntegrityError as exc:
        # Same EC message_id already sent for this received invoice: that is
        # a caller bug (re-issuing the same id), surface it cleanly.
        await session.rollback()
        raise DomainError(
            MessageCode.DOMAIN_ERROR,
            detail="EC with this message_id already exists for this received invoice",
        ) from exc

    # Opt-in live transport: post the signed EC to SdI over mutual TLS when
    # the channel is wired. Skipped silently in dev/test/manual_export so the
    # service stays usable offline. Transport failure does NOT roll back the
    # persisted EC -- the buyer's intent is durable; the operator replays via
    # the API which picks a new message_id and a fresh audit row.
    s = get_settings()
    # Resolved from system_settings, where an operator can correct it without a
    # redeploy, falling back to the env value while that is unset.
    id_codice = await get_sdi_intermediary_id_codice(session)
    if (
        s.sdicoop_active
        and s.sdi_endpoint_url
        and s.sdi_client_cert
        and s.sdi_client_key
        # No ``or "0"``. That fabricated IT0_XXXXX_ES_001.xml and POSTed it to
        # SdI, with the failure swallowed into a log warning -- garbage sent
        # under a name that identifies nobody. It was only ever safe because
        # the boot guard made the value non-empty for the process lifetime, and
        # that guard is gone now the value is runtime-editable. Not sending is
        # the honest outcome: the EC stays persisted and the operator replays
        # it from the API once the channel is configured.
        and id_codice
    ):
        filename = esito_filename(
            country_code=s.sdi_intermediary_id_paese,
            vat_number=id_codice,
            progressivo=message_id[:5].upper(),
            esito_seq="001",
        )
        try:
            ack = await send_esito_via_sdicoop(
                signed_xml=signed_xml,
                filename=filename,
                endpoint_url=s.sdi_endpoint_url,
                client_cert=s.sdi_client_cert,
                client_key=s.sdi_client_key,
                ca_bundle=s.sdi_ca_bundle or None,
            )
            notif.payload = {**notif.payload, "ack": ack, "filename": filename}
        except (httpx.HTTPError, ValueError) as exc:
            _log.warning(
                "EC submission to SdI failed for received_invoice_id=%s message_id=%s: %s",
                ri.id,
                message_id,
                exc,
            )
            notif.payload = {**notif.payload, "transport_error": str(exc)[:200]}
        await session.flush()

    await audit.log(
        session,
        org_id=org_id,
        actor_id=actor_id,
        entity="received_invoice",
        entity_id=ri.id,
        action="sdi_ec_sent",
        diff={"esito": esito, "message_id": message_id, "ack": notif.payload.get("ack")},
    )
    return notif
