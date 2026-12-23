"""Which calendar date an invoice carries, for its issuer (docs/adr/0132).

An instant is not a date until a time zone reads it, and the zone that counts
for a fiscal document is its issuer's: a document issued at 00:30 on 1 January
in Rome is of 1 January, and of the new year, while UTC still says 31
December. Every date of an invoice (``Data``, the numbering year, the due
date, the PDF, the preview) comes from ``issuer_date``, with the instant
passed in: nothing in this module reads a clock on its own.

An issued document is not read again. Its date is stored when it is issued
(``Invoice.document_date``), so a later change of the issuer's zone, or of
this rule, cannot move a date that has been filed.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable
from zoneinfo import ZoneInfo

from mycelium_core.models.invoice import Invoice, IssuerProfile

#: Where a service reads the time, so that a test can hold it still.
Clock = Callable[[], dt.datetime]


def utc_now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


def default_timezone(country_code: str | None) -> str:
    """The zone of a profile that names none: Italy's for an Italian issuer
    (an unset country is Italian here, as in the profile's own default), UTC
    for any other. A country is not a zone in general (some have several), and
    a guess would put a wrong date on a fiscal document without saying so; UTC
    is what those issuers had, and it is shown on the profile."""
    return "Europe/Rome" if (country_code or "IT").upper() == "IT" else "UTC"


def issuer_date(issuer: IssuerProfile | None, instant: dt.datetime) -> dt.date:
    """The calendar date of ``instant`` where the issuer is. ``None`` is a
    draft that has no issuer yet.

    A zone the machine cannot load raises, unlike ``timewindow.resolve_tz``
    which reads it as UTC: a reminder an hour off is better than none, a fiscal
    document with a silently wrong date is not better than an error."""
    name = issuer.timezone if issuer is not None else None
    if name is None:
        name = default_timezone(issuer.country_code if issuer is not None else None)
    return instant.astimezone(ZoneInfo(name)).date()


def document_date(inv: Invoice, issuer: IssuerProfile | None, now: dt.datetime) -> dt.date:
    """The date the document carries: its own once issued, and before that
    the one it would take if it were issued ``now``."""
    return inv.document_date or issuer_date(issuer, now)
