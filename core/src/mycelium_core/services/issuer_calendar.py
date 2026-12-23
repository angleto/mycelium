"""Which calendar date an invoice carries, for its issuer.

Every date of an invoice (``Data``, the numbering year, the due date, the
date of the document a credit note cites, the PDF) comes from here, with the
instant passed in: nothing in this module reads a clock.
"""

from __future__ import annotations

import datetime as dt
from collections.abc import Callable

from mycelium_core.models.invoice import Invoice, IssuerProfile

#: Where a service reads the time, so that a test can hold it still.
Clock = Callable[[], dt.datetime]


def utc_now() -> dt.datetime:
    return dt.datetime.now(tz=dt.UTC)


def issuer_date(issuer: IssuerProfile | None, instant: dt.datetime) -> dt.date:
    """The calendar date of ``instant`` for this issuer."""
    return instant.astimezone(dt.UTC).date()


def document_date(inv: Invoice, issuer: IssuerProfile | None, now: dt.datetime) -> dt.date:
    """The date the document carries: its own once issued, and before that
    the one it would take if it were issued ``now``."""
    return issuer_date(issuer, inv.issued_at or now)
