"""SdI payment-method whitelists (CondizioniPagamento / ModalitaPagamento)
and resolver.

The two FatturaPA fields are constrained to closed enumerations by the
official XSD (see Specifiche Tecniche FatturaPA 1.2): an out-of-table
value is rejected by SdI (scarto). The maps below are the authoritative
source for both validation and the UI dropdown so the two never drift.

The resolver is the only entry point used by the XML build: it returns
the effective (CondizioniPagamento, ModalitaPagamento, GiorniTerminiPagamento)
triple, applying precedence ``invoice > client > issuer > system default``.
NULL/empty at one level falls through to the next; ``system default`` is
TP02 (pagamento completo) + MP05 (bonifico), historically hardcoded in
``invoice_format._build_xml`` and kept here for backward compatibility.
"""

from __future__ import annotations

import datetime as dt
from dataclasses import dataclass

from mycelium_core.errors import DomainError
from mycelium_core.i18n import MessageCode
from mycelium_core.models.client_profile import ClientProfile
from mycelium_core.models.invoice import Invoice, IssuerProfile

# CondizioniPagamento (FatturaPA 1.2: TP01..TP03).
CONDIZIONI_PAGAMENTO: dict[str, str] = {
    "TP01": "pagamento a rate",
    "TP02": "pagamento completo",
    "TP03": "anticipo",
}

# ModalitaPagamento (FatturaPA 1.2: MP01..MP23). The label is the SdI
# short description; we keep both code and label so the UI does not need
# its own translation table.
MODALITA_PAGAMENTO: dict[str, str] = {
    "MP01": "contanti",
    "MP02": "assegno",
    "MP03": "assegno circolare",
    "MP04": "contanti presso Tesoreria",
    "MP05": "bonifico",
    "MP06": "vaglia cambiario",
    "MP07": "bollettino bancario",
    "MP08": "carta di pagamento",
    "MP09": "RID",
    "MP10": "RID utenze",
    "MP11": "RID veloce",
    "MP12": "RIBA",
    "MP13": "MAV",
    "MP14": "quietanza erario stato",
    "MP15": "giroconto su conti di contabilita' speciale",
    "MP16": "domiciliazione bancaria",
    "MP17": "domiciliazione postale",
    "MP18": "bollettino di c/c postale",
    "MP19": "SEPA Direct Debit",
    "MP20": "SEPA Direct Debit CORE",
    "MP21": "SEPA Direct Debit B2B",
    "MP22": "trattenuta su somme gia' riscosse",
    "MP23": "PagoPA",
}

#: Stripe's ``payment_method_details.type`` -> FatturaPA ModalitaPagamento.
#: A FACT read off the charge, not an assumption about the account: the charge
#: object says how the money actually moved, and it is the only place that
#: does (an ``invoice.paid`` payload carries the charge as a bare id, and a
#: webhook body cannot be expanded).
#:
#: Only entries where the mapping is unambiguous are here. Anything absent
#: falls back to what the operator configured on the connector, because a
#: guessed code on a fiscal document is worse than a declared one: SdI does not
#: check this field, so a wrong value is never bounced back and simply misleads
#: the recipient's accounts-payable software about whether money is owed.
STRIPE_METHOD_TO_MODALITA: dict[str, str] = {
    "card": "MP08",  # carta di pagamento
    "card_present": "MP08",
    "link": "MP08",  # Link settles on a card or a bank debit; the card is the common case
    "sepa_debit": "MP19",  # SEPA Direct Debit
    "us_bank_account": "MP05",  # bonifico
    "bacs_debit": "MP19",
    "acss_debit": "MP19",
    "au_becs_debit": "MP19",
    "customer_balance": "MP05",  # funded by a bank transfer into the Stripe balance
    "sofort": "MP05",
    "ideal": "MP05",
    "bancontact": "MP05",
    "giropay": "MP05",
    "eps": "MP05",
    "p24": "MP05",
    # Deliberately ABSENT, each for a reason rather than an oversight:
    #   paypal, klarna, afterpay_clearpay, affirm -- the tracciato has no code
    #     for a wallet or a deferred-payment provider, and MP08 would assert a
    #     card that may not exist;
    #   cashapp, alipay, wechat_pay -- same, and outside the Italian tables;
    #   boleto, oxxo, konbini -- local instruments with no MP equivalent.
}


def modalita_for_stripe_method(method_type: str | None) -> str | None:
    """The MP code for a Stripe instrument, or None when we will not guess."""
    if not method_type:
        return None
    return STRIPE_METHOD_TO_MODALITA.get(method_type)


DEFAULT_CONDIZIONI = "TP02"
DEFAULT_MODALITA = "MP05"


def validate_condizioni(code: str | None) -> str | None:
    """Reject an unknown CondizioniPagamento code with a clean domain
    error before it can reach the XML build. NULL passes through (means
    "inherit from the next level")."""
    if code is None or code == "":
        return None
    if code not in CONDIZIONI_PAGAMENTO:
        raise DomainError(MessageCode.DOMAIN_ERROR, detail=f"payment_conditions_code '{code}'")
    return code


def validate_modalita(code: str | None) -> str | None:
    if code is None or code == "":
        return None
    if code not in MODALITA_PAGAMENTO:
        raise DomainError(MessageCode.DOMAIN_ERROR, detail=f"payment_method_code '{code}'")
    return code


def validate_terms_days(days: int | None) -> int | None:
    """GiorniTerminiPagamento is XSD ``xs:integer`` with no upper bound,
    but a negative or excessive value is almost certainly a typo. Allow
    [0, 365] (one year covers every realistic net-term scenario)."""
    if days is None:
        return None
    if days < 0 or days > 365:
        raise DomainError(MessageCode.DOMAIN_ERROR, detail=f"payment_terms_days '{days}'")
    return days


@dataclass(frozen=True)
class ResolvedPayment:
    """The values that will actually land in the XML.

    ``terms_days`` is None when no level set it; ``DataScadenzaPagamento``
    is ``due_date``'s (a chosen date needs no terms)."""

    condizioni: str
    modalita: str
    terms_days: int | None


def resolve_payment(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
) -> ResolvedPayment:
    """Apply invoice > client > issuer > system-default precedence,
    independently per field. An empty string is treated like NULL (the
    UI may send ``""`` to mean "clear this override")."""

    def _pick(*values: str | None, default: str) -> str:
        for v in values:
            if v:
                return v
        return default

    condizioni = _pick(
        inv.payment_conditions_code,
        client.default_payment_conditions_code if client is not None else None,
        issuer.default_payment_conditions_code if issuer is not None else None,
        default=DEFAULT_CONDIZIONI,
    )
    modalita = _pick(
        inv.payment_method_code,
        client.default_payment_method_code if client is not None else None,
        issuer.default_payment_method_code if issuer is not None else None,
        default=DEFAULT_MODALITA,
    )
    terms_days: int | None = (
        inv.payment_terms_days
        if inv.payment_terms_days is not None
        else (
            client.default_payment_terms_days
            if client is not None and client.default_payment_terms_days is not None
            else (issuer.default_payment_terms_days if issuer is not None else None)
        )
    )
    return ResolvedPayment(condizioni=condizioni, modalita=modalita, terms_days=terms_days)


def due_date_from_terms(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
    document_date: dt.date,
) -> dt.date | None:
    """The payment terms counted from the date of the document; None when
    nobody set any."""
    days = resolve_payment(inv, client, issuer).terms_days
    return None if days is None else document_date + dt.timedelta(days=days)


def due_date(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
    document_date: dt.date,
) -> dt.date | None:
    """The due date the document carries (docs/adr/0132), for the XML, the PDF
    and the preview alike. ``document_date`` is the date it carries or, on a
    draft, would carry if it were issued now.

    An issued document answers what is stored, whatever happened since to the
    terms of its client or its issuer."""
    if inv.payment_due_date_from_terms and inv.document_date is None:
        return due_date_from_terms(inv, client, issuer, document_date)
    return inv.payment_due_date


__all__ = [
    "CONDIZIONI_PAGAMENTO",
    "DEFAULT_CONDIZIONI",
    "DEFAULT_MODALITA",
    "MODALITA_PAGAMENTO",
    "STRIPE_METHOD_TO_MODALITA",
    "ResolvedPayment",
    "modalita_for_stripe_method",
    "resolve_payment",
    "validate_condizioni",
    "validate_modalita",
    "validate_terms_days",
]
