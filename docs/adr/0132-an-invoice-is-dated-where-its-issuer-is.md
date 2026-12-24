# ADR-0132: An invoice is dated where its issuer is, on the day it is issued

Status: Proposed (2026-12-23; task b710ca8b, project mycelium, branch
invoice-dates-b710ca8b; migration 0130; points 7 and 8: task 2a31548a,
migration 0131; point 9: tasks 77a7b948 and 8c39999b, migrations 0132 and
0133). A person decided that the dates of an invoice are calendar
dates in the issuer's zone (2026-12-21), that a computed due date counts from
the day of issue and can be replaced by the person while the invoice is a draft
(2026-12-23), and that a due date chosen by hand is stated without the days of
the terms (2026-12-24); how is what is proposed here. Amends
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
7. **A due date the payment terms give counts from the document's date, and
   one a person chose is never moved.** Saving a draft used to write today
   plus the terms into the empty field: thirty days on a draft of 10 December
   issued on 5 January were due on 9 January, not 4 February, and the date
   could not be told from a chosen one.
   `invoices.payment_due_date_from_terms` now tells them apart.
   - While it is true, a draft not issued yet stores no due date. The preview,
     its XML and its PDF count it as if the invoice were issued today, and
     `computed_payment_due_date` gives it also beside a chosen one.
   - Issuing stores the date, and records in `payment_terms_days` the terms
     the document had, chosen date or not. On a document that has its date an
     empty column means it had no terms: nothing is inherited from the client
     or the issuer any more, so a document sent again says the same whatever
     became of theirs. While it is back in draft, only an edit of its due date
     or its terms moves them: new terms count from the date it already has, a
     cleared date is counted with the terms recorded, and emptied terms are
     inherited anew and recorded.
   - Any date written on a draft, by REST, MCP or the web, is a choice. Null
     hands the due date back to the terms. The web sends the field only when
     the person changed it, and shows the computed date beside it in words.
   - A payment connector states its own due date or none, and none stays none.
     The credit note it files for a refund states none, and inherits neither
     the IBAN nor the terms.
   - A credit note a person creates follows the same rule, from its own date.
8. **A due date chosen by hand is stated alone.** The XML, the PDF and the
   preview carry that date and no number of days: thirty days and a date sixty
   days away are two answers to one question, and the date is the person's.
   Clearing it brings back the days with the computed date. FatturaPA has both
   elements optional.
   - `terms_days_to_state` decides it, and what it decides is stored with the
     document's date in `invoices.stated_terms_days`, which the PDF, drawn
     again at each request, and the XML of a document sent again both read.
   - A document with no due date has nothing in place of the days, and keeps
     them: `payment_due_date_from_terms` false alone does not drop them.
   - A document issued before this rule goes on stating what it stated.
     Migration 0131 reads the days from the XML that was filed, and none
     where it has none. Only a document back in draft keeps no XML, so what it
     stated cannot be known: it gets the days it would have been sent again
     with, its own, its client's or its issuer's of that day.
9. **The payment method, the conditions and the IBAN are those of the day of
   issue.** They were read from the client and the issuer each time an issued
   invoice was drawn: an issuer whose usual method became the card turned the
   PDF of an invoice filed with a bank transfer into one paid by card, and a
   save of the notes after a failed send gave the document an IBAN its first
   sending did not have.
   - Issuing stores the two codes the document states in
     `stated_payment_conditions_code` and `stated_payment_method_code`, its own
     or inherited. The XML, the PDF, the preview, REST, MCP and the web form
     read those. None is a document without a payment block.
   - The IBAN has its column, and on a document that has its date an empty one
     means none. A draft without its own takes its client's or its issuer's
     when it is issued, as it does the due date; until then `payment_iban()`
     gives it to the page, the XML and the PDF alike. It used to reach a draft
     only when it was created or saved: an issuer that got an IBAN in between
     had it shown on the page of an invoice sent without one.
   - A document a payment connector writes takes none, whoever saves it
     afterwards: `invoices.inherits_payment_iban` is false on it. A person can
     still write one. Migrations 0131 and 0133 tell the documents already there
     by who wrote them in the activity log. Their links to the provider's
     objects do not say it: they go with a purged connector, and a draft it had
     left would have been sent as a bank transfer for money already collected.
   - While the document is back in draft, a code or an IBAN the person sets is
     stated, one the person empties is inherited anew and kept in its turn, and
     a payment block opened then takes the codes of that day. Any other save
     moves none of them.
   - Migration 0132 reads the codes of a document issued before from the XML
     that was filed. Only one back in draft has no XML, and gets those it would
     have been sent again with.

## Consequences

- During a rolling release, a pod of the version before that issues a document
  after the migration is refused by the check, before anything is dispatched.
  The person sends it again.
- A caller that sent `year` when creating a draft is ignored, as any unknown
  field is. The only callers in this repository were tests.
- A draft of an issuer outside Italy is dated in UTC until its zone is set.
- **Drafts that had a due date before migration 0131 keep it, as a chosen
  one.** Whether the service filled it or a person typed it is not recorded:
  the activity row of an invoice edit names no field, invoices keep no
  revisions, and the web sent the filled date back as its own at the next
  save, so even a log of the requests would show it as typed. That it equals
  the day of some edit plus the terms is a hint and not a proof. Moving it
  could move a date a person agreed with a client, so the draft shows it as
  set, with the computed one beside it and a button to go back to it.
- A draft issued without ever being edited carries the due date its client's
  or issuer's terms give. Before, it carried the days, or no payment block at
  all.
- As for the document's date, a pod of the version before that fills a due
  date after migration 0131 is refused by a check, and so is a payment
  connector of that version that writes one.
- A draft that already had a due date when migration 0131 ran has a chosen
  one, so it will state that date without the days, and the web says so beside
  the field. An invoice a payment connector writes with the day the money came
  in states that day alone, where it also stated the issuer's days.
- An invoice issued before and sent back to draft may state both. It does until
  the person changes its due date or its terms.
- The PDF of an invoice issued before states the days that were filed, also
  where the terms of the client or the issuer have changed since: it used to
  follow them, and could disagree with the XML.
- An invoice issued by a pod of the version before after migration 0131 has the
  right XML and a PDF without the days.
- An invoice sent back to draft without an IBAN does not take the one its
  client or its issuer was given meanwhile: the person writes it on the
  document.
- A draft issued without being saved again carries an IBAN, and so a payment
  block, where it had none.
- A connector of the version before that writes a draft after migration 0133
  leaves it to inherit the IBAN.
- The PDF of an invoice issued before states the method that was filed, also
  where that of the client or the issuer has changed since.
- The PDF still draws the names, the addresses and the tax regime of the issuer
  and the client from their profiles of today, also once the invoice is issued.

## Alternatives rejected

- **Clearing the due date at issue when it equals the draft's day plus the
  terms.** It guesses, and guesses wrong for a person who typed that same
  date.
- **Keeping the computed date in a second column beside the chosen one.**
  Every reader of the due date would have to know which of the two holds.
- **Deciding the days of an issued document from its row, like a draft's.**
  Every invoice issued before has `payment_due_date_from_terms` false, so the
  days would go from the PDF of each while its XML has them.
- **Recording the codes in `payment_method_code` and
  `payment_conditions_code`.** Each alone opens the payment block, so a
  document sent back whose only payment datum was its IBAN would keep a block
  after the person removes it; and what the person set could no longer be told
  from what was inherited.
- **Drawing the PDF of an issued invoice from its XML.** The document sent back
  to draft has none, and it is there that a new sending could say something
  else.
- **Stating the days between the document's date and the chosen one.** It gives
  as an agreed term a number nobody agreed.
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
