"""SdI payment-method whitelists (CondizioniPagamento / ModalitaPagamento)
and resolver.

The two FatturaPA fields are constrained to closed enumerations by the
official XSD (see Specifiche Tecniche FatturaPA 1.2): an out-of-table
value is rejected by SdI (scarto). The maps below are the authoritative
source for both validation and the UI dropdown so the two never drift.

The resolver is the only entry point used by the XML build: it returns
the effective (CondizioniPagamento, ModalitaPagamento, GiorniTerminiPagamento)
triple. On a draft never issued the precedence is ``invoice > client > issuer >
system default``: NULL/empty at one level falls through to the next, and
``system default`` is TP02 (pagamento completo) + MP05 (bonifico), historically
hardcoded in ``invoice_format._build_xml`` and kept here for backward
compatibility. A document that has its date answers what was recorded on it
then, and no profile is read for it (docs/adr/0132 points 7 to 9).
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

    On a document that has its date all three are what was stored with it. On
    a draft ``terms_days`` are ``terms_days_to_state``.
    ``DataScadenzaPagamento`` is ``due_date``'s."""

    condizioni: str
    modalita: str
    terms_days: int | None


def resolve_payment(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
) -> ResolvedPayment:
    """What the payment block says, if the document has one
    (``states_payment``)."""
    if inv.document_date is not None:
        # The two are stored wherever there is a block (``record_payment_codes``).
        return ResolvedPayment(
            condizioni=inv.stated_payment_conditions_code or DEFAULT_CONDIZIONI,
            modalita=inv.stated_payment_method_code or DEFAULT_MODALITA,
            terms_days=inv.stated_terms_days,
        )
    condizioni, modalita = _codes_today(inv, client, issuer)
    return ResolvedPayment(
        condizioni=condizioni,
        modalita=modalita,
        terms_days=terms_days_to_state(inv, client, issuer),
    )


def _codes_today(
    inv: Invoice, client: ClientProfile | None, issuer: IssuerProfile | None
) -> tuple[str, str]:
    """Conditions and method by invoice > client > issuer > system default,
    each on its own. An empty string is treated like NULL (the UI may send
    ``""`` to mean "clear this override")."""

    def _pick(*values: str | None, default: str) -> str:
        for v in values:
            if v:
                return v
        return default

    return (
        _pick(
            inv.payment_conditions_code,
            client.default_payment_conditions_code if client is not None else None,
            issuer.default_payment_conditions_code if issuer is not None else None,
            default=DEFAULT_CONDIZIONI,
        ),
        _pick(
            inv.payment_method_code,
            client.default_payment_method_code if client is not None else None,
            issuer.default_payment_method_code if issuer is not None else None,
            default=DEFAULT_MODALITA,
        ),
    )


def inherited_iban(client: ClientProfile | None, issuer: IssuerProfile | None) -> str | None:
    """The IBAN a document without its own takes today: client > issuer."""
    return (client.payment_iban if client is not None else None) or (
        (issuer.default_iban if issuer is not None else None) or None
    )


def payment_iban(
    inv: Invoice, client: ClientProfile | None, issuer: IssuerProfile | None
) -> str | None:
    """The IBAN the document carries, or would carry if it were issued now, for
    the page, the XML and the PDF alike.

    Inherited only until the issue, which stores it (docs/adr/0132 point 9)."""
    if inv.payment_iban or inv.document_date is not None or not inv.inherits_payment_iban:
        return inv.payment_iban or None
    return inherited_iban(client, issuer)


def states_payment(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
    due: dt.date | None,
) -> bool:
    """Whether the document has a payment block at all: some of its payment
    data is its own, or it has an IBAN or a due date, inherited ones included.
    The usual conditions and method of its client and its issuer alone do not
    open one."""
    return bool(
        payment_iban(inv, client, issuer)
        or due
        or inv.payment_terms_days is not None
        or inv.payment_conditions_code
        or inv.payment_method_code
    )


def _inherited_terms_days(client: ClientProfile | None, issuer: IssuerProfile | None) -> int | None:
    if client is not None and client.default_payment_terms_days is not None:
        return client.default_payment_terms_days
    return issuer.default_payment_terms_days if issuer is not None else None


def effective_terms_days(
    inv: Invoice, client: ClientProfile | None, issuer: IssuerProfile | None
) -> int | None:
    """The payment terms a computed due date is counted with, whether or not
    the document states them: invoice > client > issuer.

    A document that has its date inherits nothing any more. Its own column is
    the record of what its terms were (``record_payment_terms``), and None
    there is "none", not "inherit"."""
    if inv.payment_terms_days is not None or inv.document_date is not None:
        return inv.payment_terms_days
    return _inherited_terms_days(client, issuer)


def terms_days_to_state(
    inv: Invoice, client: ClientProfile | None, issuer: IssuerProfile | None
) -> int | None:
    """The days the document states as it is now (docs/adr/0132 point 8).

    Beside a due date set by hand, none: thirty days and a date sixty days
    away are two answers to one question. ``payment_due_date_from_terms`` false
    is not enough to say so: with no date (a payment connector's document)
    nothing answers in place of the days, and they stay."""
    if not inv.payment_due_date_from_terms and (
        inv.payment_due_date is not None or not states_payment(inv, client, issuer, None)
    ):
        return None
    return effective_terms_days(inv, client, issuer)


def due_date_from_terms(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
    document_date: dt.date,
) -> dt.date | None:
    """The payment terms counted from the date of the document; None when
    nobody set any."""
    days = effective_terms_days(inv, client, issuer)
    return None if days is None else document_date + dt.timedelta(days=days)


def record_payment_terms(
    inv: Invoice, client: ClientProfile | None, issuer: IssuerProfile | None
) -> None:
    """Give a document that has its date the terms it inherits today, unless
    it has its own, and store what follows from them. Called when it is
    issued, and when a person empties the terms of one sent back to draft.

    From here nothing about its terms is read from the profiles, so that a
    document sent again says the same whatever became of them. One without a
    payment block has no terms to record: recording them would open it."""
    if inv.payment_terms_days is None and (
        inv.payment_due_date_from_terms or states_payment(inv, client, issuer, inv.payment_due_date)
    ):
        inv.payment_terms_days = _inherited_terms_days(client, issuer)
    apply_recorded_terms(inv)


def apply_recorded_terms(inv: Invoice) -> None:
    """Store the due date and the days a document that has its date states,
    from the terms recorded on it."""
    assert inv.document_date is not None  # the callers' condition  # noqa: S101
    if inv.payment_due_date_from_terms:
        inv.payment_due_date = due_date_from_terms(inv, None, None, inv.document_date)
    inv.stated_terms_days = terms_days_to_state(inv, None, None)


def record_payment_codes(
    inv: Invoice,
    client: ClientProfile | None,
    issuer: IssuerProfile | None,
    *,
    conditions_emptied: bool = False,
    method_emptied: bool = False,
) -> None:
    """Store the conditions and the method a document that has its date states
    (docs/adr/0132 point 9). Called when it is issued, once its terms are
    recorded, and after every edit of one sent back to draft.

    Each is the document's own or, without one, what it already stated; the
    profiles of today are read only for a code a person just emptied and for a
    payment block that was not there. A document without a block states
    neither."""
    if not states_payment(inv, client, issuer, inv.payment_due_date):
        inv.stated_payment_conditions_code = inv.stated_payment_method_code = None
        return
    condizioni, modalita = _codes_today(inv, client, issuer)
    if inv.payment_conditions_code or conditions_emptied or not inv.stated_payment_conditions_code:
        inv.stated_payment_conditions_code = condizioni
    if inv.payment_method_code or method_emptied or not inv.stated_payment_method_code:
        inv.stated_payment_method_code = modalita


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
    "inherited_iban",
    "modalita_for_stripe_method",
    "payment_iban",
    "resolve_payment",
    "states_payment",
    "validate_condizioni",
    "validate_modalita",
    "validate_terms_days",
]
