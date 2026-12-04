# ADR-0093: An invoice transition is a versioned write, and a connector does not throw away a person's edit

Status: Proposed (2026-12-04; implemented for task 74427926 on branch
invoice-transition-occ-2.5, awaiting Angelo's review)
Relates to: ADR-0002 (optimistic concurrency), ADR-0046 (two-phase
transmit), ADR-0085 (a draft invoice is one versioned document), whose
"does not cover" list this closes.

ADR-0085 made every write to a draft's content present the invoice's
version under a row lock. This record does the same for the transitions
of any invoice, and decides what a payment connector may delete when a
person has written into a document it composed.

## Context

Measured on 2.5 at 6f32dcd4:

| what | measured |
|---|---|
| transitions that take a version | none: `transmit`, `mark_paid`, trash, restore, archive, unarchive and reopen were all blind |
| transitions that lock the row | `transmit` and `reopen` only. `mark_paid`, trash, restore and archive read the row, then wrote `version + 1` computed from that read: two at once both wrote the same version, and one change was lost without a conflict |
| the case that matters | a person reviews a draft at version N, somebody adds a line (N+1), the first person presses Transmit: the line they never saw is filed with SdI |
| discarding a shadow run | read each shadow's current version and deleted it: a shadow a person had corrected, to promote it, went with the rest |
| recomposing an event | deleted the event's draft whatever a person had written into it |
| the web app's "delete permanently" | the request left before the confirm dialog was answered (the action was handed an already-started request): Cancel deleted the draft anyway. Found while adding the version, proved by an e2e that fails with the old order |

## Decision

- One funnel, `_lock_invoice` in `services/invoice.py`, is the entry of
  every write to an invoice: the row FOR UPDATE, the caller's state check
  under the lock, the member role, then `expected_version`. `_lock_draft`
  is that funnel with the draft check. The order is the one of ADR-0085: the
  state answer ("no longer a draft", "not rejected", "a dispatch is in
  flight") wins over a stale version, because reloading does not fix it.
- `transmit`, `mark_paid`, `soft_delete_invoice`, `restore_invoice`,
  `archive_invoice` (archive and unarchive) and `reopen_rejected` require
  `expected_version`. A stale one is a 409 `concurrency.stale_version` with
  `current_version`, and nothing changes.
- Every surface sends it. REST: `POST /invoices/{id}/transmit` in its body,
  the other transitions in the query. Public API: `POST
  /api/v1/invoices/{id}/transmit?expected_version=`, and `PublicInvoiceOut`
  now carries `version`; the version is part of the idempotency request
  hash. MCP: `transmit_invoice(expected_version)`. CLI: `invoice transmit
  --expected-version`, reading the current one when omitted, as `add-line`
  does. The web app sends the version the row or the dialog shows, and on a
  conflict reloads and says why nothing happened.
- Code acting on a document it holds presents that document's version:
  the connectors (composition, settle, mark paid, archive, promote), the
  public API's compose-and-transmit, and the resume leg of an idempotent
  transmit, which re-drives a request whose version was checked when it was
  claimed.
- The lock flushes the session before it reloads the row. The session does
  not autoflush and the lock uses `populate_existing`, so a change set on the
  object and not yet flushed was silently reverted by the reload; the
  connector's shadow flag was, until the flush.
- `invoices.composed_version` (migration 0050) is the version a payment
  connector left a document at after its own last write; NULL for a
  document no connector composed. The connector's own later writes (marking
  it paid) move it along; anybody else's write does not.
- Discarding a shadow run deletes a document only while `version` still
  equals `composed_version`. A document somebody changed is kept, with its
  shadow claims, still promotable, and the reply counts it (`kept`).
- Recomposing an event refuses a draft somebody changed, with
  `payment_connector.draft_edited`, and the event list no longer offers
  Recompose on it. The operator transmits it or deletes it from the
  invoices, where the edit is visible.

## Consequences

- What is filed with SdI is the version the person or the program
  reviewed. Two transitions from one read serialise, and the second gets a
  409 instead of overwriting the first.
- Breaking for every caller of a transition that did not send a version,
  including integrators of the public API's transmit: a missing
  `expected_version` is a 422. The web app, the CLI, MCP and the connectors
  are updated with it; external integrators read `version` from the compose
  reply or `GET /api/v1/invoices/{id}`.
- A shadow a person corrected outlives the discard of its run. If nobody
  promotes it, it stays in the archive until deleted by hand.
- Migration 0050 backfills `composed_version = version` on every draft a
  connector claimed, so the documents that exist today stay discardable and
  recomposable as they were. An edit made to one of them before the
  migration is not detected: nothing recorded it.

What this does not cover:

- `promote_dry_run` takes no version from its caller: the operator acts
  from the event list, which does not show the document's version. It
  presents the version it reads, so a write landing in between is refused.
- Credit notes are composed and transmitted in one connector transaction
  and are never shadows; their `composed_version` is stamped for recompose
  only.

## Alternatives rejected

- **A version on `transmit` only.** The lost update on `mark_paid`,
  trash and archive is the same defect with a smaller blast radius, and a
  funnel that covers some transitions is two funnels.
- **Keeping the public API's transmit unversioned for compatibility.** A
  transmit that does not say what it reviewed is the blind write this
  closes, and the public API is where an external program and a person in
  the web app are most likely to act on one draft.
- **Deciding "edited by a person" from the audit log.** The log records
  actors, not which writes a later discard must respect, and the connector
  writes under its own actor id in several steps. A column compared with
  `version` answers the one question asked, in the row that is locked.
- **Asking the operator for the version on recompose.** The event list does
  not show the document; the operator would be confirming a number they
  never saw. Refusing an edited draft, and saying so, is the honest answer.
