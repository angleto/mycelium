# ADR-0132: An invoice is dated where its issuer is, on the day it is issued

Status: Proposed (2026-12-23; task b710ca8b, project mycelium, branch
invoice-dates-b710ca8b; migration 0130). That the dates of an invoice are
calendar dates in the issuer's zone was decided by a person on 2026-12-21;
how is what is proposed here. Amends
[ADR-0009](0009-invoice-immutability.md) (which year a number belongs to).
Relates to [ADR-0046](0046-two-phase-durable-transmit.md) (a resend reuses the
identity of the first attempt) and
[ADR-0051](0051-inbound-payment-connectors.md) (a document born of a payment).

## Context

Every date of an invoice was the UTC date of an instant, taken in six places,
each on its own: the due date filled from the terms, the preview, the parent a
credit note cites, the XML, the PDF, and the due date a payment connector
writes. Italy is one or two hours ahead of UTC. A document issued at 00:30 on
1 January in Rome was dated 31 December.

The numbering year had a second defect, at any hour. A draft took its year on
the day it was written, and kept it. Reproduced on the code before this
record: of two drafts written in December 2026, one sent on 12 December is
number 1 of 2026; a draft written and sent on 5 January 2027 is number 1 of
2027; the other December draft, sent the same 5 January at 10:00 UTC, was
number 2 **of 2026** with `Data` 2027-01-05. The `Numero` that is filed is the
series and the number without the year, so the next document of 2027 would have
been filed as number 2 with a date in 2027 as well: two documents, one
identity.

## Decision

1. **One function reads a date for an issuer.**
   `issuer_calendar.issuer_date(issuer, instant)`, with the instant passed in.
   The services take a clock as an argument, and the renderers of the XML and
   of the PDF are handed the date. `issued_at` stays a UTC instant.
2. **An issuer has a time zone.** `issuer_profiles.timezone`, an IANA name
   checked when it is written, on REST, MCP and the web form. Unset, it is
   `Europe/Rome` for an issuer whose fiscal country is Italy and `UTC` for any
   other, which is what those issuers had. It is not guessed from the country:
   several countries have more than one zone, and a wrong guess would be a
   wrong date that nobody was told about. A later change of country leaves it.
   A zone the machine cannot load is an error, never UTC.
3. **The date is stored when the document is issued.**
   `invoices.document_date`, written with `issued_at` and never computed again.
   The XML, the PDF, the preview and a credit note's reference read it, so a
   change of the issuer's zone moves no document already issued. A database
   check keeps the two set together.
4. **Documents already issued keep what was filed.** The migration fills the
   date from the `Data` of the frozen XML and, where there is none (a dispatch
   that failed, a rejected document reopened), from the UTC date the old code
   would have sent again. Year, number, version and `updated_at` are not
   touched.
5. **The year is that of the document's date, and the number is drawn from
   it.** Transmitting reads the date, takes the lock of that year's counter,
   and reads the date again under the lock; if the year turned while it waited
   it starts over on the new year's counter. Numbers and dates of one sequence
   therefore go in the same order. No number of the old year is spent.
   - A **draft** has no year of its own: `year` on an unissued one is where it
     was written, and the preview says the year and number it would take now.
     The web shows those, and a draft without a number is listed without a
     year. `POST /invoices` no longer takes a `year`.
   - A document **numbered elsewhere** (`number_label`) takes its date and year
     the same way, and no counter.
   - A **credit note** is numbered in the year of its own date, not in its
     parent's, and cites the parent's stored date.
   - A **retry** after a failed dispatch, and a rejected document sent again,
     keep number, year and date: they are the same document.
6. **What a client needs to show a counter comes from the server.**
   `numbering_year` on the issuer profile is the year a document issued now
   would be numbered in; the web no longer asks the browser.

## Consequences

- During a rolling release, a pod of the version before that issues a document
  after the migration is refused by the check, before anything is dispatched.
  The person sends it again.
- A caller that sent `year` when creating a draft is ignored, as any unknown
  field is. The only callers in this repository were tests.
- A draft of an issuer outside Italy is dated in UTC until its zone is set.
- **Not decided here:** a due date filled from the payment terms counts from
  the day the draft was written and stays when the draft is issued later. It
  was so before; it now counts from the right day.

## Alternatives rejected

- **Computing the date of an issued document from `issued_at` in the new
  zone.** It would change `Data` on every document issued between midnight and
  02:00 in Rome, and again at any change of zone.
- **A cut-over instant**, UTC before it and the issuer's zone after. It leaves
  the zone change unsolved and a constant in the code forever.
- **Fixing the year when the draft is created, and refusing to issue it in
  another year.** The person would have to write the document again to get the
  number the law already determines.
- **Reading a missing zone as UTC**, as reminders do. A reminder an hour off is
  better than none; a fiscal document with a silently wrong date is not better
  than an error.
