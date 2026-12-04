# ADR-0085: A draft invoice is one versioned document

Status: Accepted (2026-12-03; Angelo accepted it after it shipped in 2.5.6,
implemented for task 9ccc15e8)
Relates to: ADR-0002 (optimistic concurrency, no silent lost update),
ADR-0009 (an emitted invoice is immutable), ADR-0046 (two-phase transmit and
its pre-dispatch commit).

This record decides that a draft invoice's header, lines and their
AltriDatiGestionali are one document with one version: every write to any of
them presents the version it was composed against, takes the invoice row
FOR UPDATE, re-checks that the document is still a draft under that lock, and
moves the version. It also records the reply shapes that let a caller chain
writes without re-reading.

## Context

A session working on the Kiwifarm draft (b05a06bb) saw a line edit made in
the web app change the total and leave the invoice at version 1. Measured on
2.5 at 7678ad7c, against Postgres:

| what | measured |
|---|---|
| version after a line write | unchanged: `add_line`, `update_line`, `delete_line` and `replace_line_altri_dati` never moved it, though all but the last rewrite the invoice's totals |
| which writes check the version | none: no invoice write on REST, MCP or the web app took `expected_version`; `update_draft` bumped it as a counter |
| how line writes read the invoice | without a lock, while `transmit` and `reopen_rejected` take it FOR UPDATE |
| a line write racing transmit, transmit held at its pre-dispatch checkpoint | the write passed the draft check on its unlocked read, queued on the foreign-key lock, and completed after the commit: the invoice ended transmitted with 2 lines in the database and 1 in the frozen XML, total 123.22 against 122.00 in the XML |
| four concurrent `add_line` | one failed on `uq_invoice_lines` with an IntegrityError, a 500 to its caller |

The third row is the serious one: the stored document disagreed with the one
sent to SdI.

## Decision

- One funnel, `_lock_draft` in `services/invoice.py`, is the entry of every
  draft write: `update_draft`, `add_line`, `update_line`, `delete_line`,
  `replace_line_altri_dati`, `delete_draft`. It locks the invoice row
  (FOR UPDATE, populate_existing), requires the draft state, requires the
  member role, then compares `expected_version`. Each write moves the version
  by one when it is done.
- `expected_version` is required on every draft write, on every surface. It
  is the INVOICE's version, also for a line write. A stale one is a 409
  `concurrency.stale_version` carrying `current_version`. When the document is
  no longer a draft, `invoice.not_draft` wins over a stale version, because it
  is the truer answer and reloading does not fix it.
- REST: `PATCH /invoices/{id}` and `POST`/`PUT .../lines` take it in the body;
  `DELETE .../lines/{line_id}`, `PUT .../altri-dati` (whose body is the bare
  list) and `DELETE /invoices/{id}` take it in the query.
- Replies carry the version the write produced. A line write returns the line
  with `invoice_version`. `PUT .../altri-dati` returns the line, no longer the
  bare list. `DELETE .../lines/{line_id}` returns the invoice (200), no longer
  an empty 204. A caller adding several lines, as the web app does when
  importing billable time, presents each reply's version on the next write.
- MCP: `add_invoice_line` and `set_invoice_line_altri_dati` take
  `expected_version` and return `invoice_version`. The CLI's
  `invoice add-line` takes `--expected-version`, and reads the current version
  first when it is omitted, as the note commands do.
- Code that composes a draft inside its own transaction (credit notes, the
  public compose API, the payment connectors) presents the version on the
  object it holds. Nobody else can see that draft yet, and each write moves
  the version on the same identity-mapped row. The two connector operations
  that discard drafts read the version and let the lock re-check it, so a
  draft edited in between is refused and skipped instead of deleted.
- The web app shows a refused write inside the invoice dialog. On a stale
  version it reloads the invoice and says the change was not saved.

## Consequences

- A write racing transmit now waits for transmit's pre-dispatch commit and is
  refused as `invoice.not_draft`; the database and the frozen XML describe
  one document. Two writes to one draft serialise, and the loser gets a 409,
  not a 500.
- Every caller of the draft-write endpoints and tools has to send a version.
  This is a breaking change for scripts and agents that called them without
  one: a missing field is a 422 on REST and an argument error on MCP. The web
  app, the CLI, the public API's compose path and the connectors are updated
  with it.
- A person who was editing the header when somebody else wrote loses the
  typed change: the dialog reloads the current invoice. This is the same
  behaviour as tasks and notes, and the message tells them to redo it.

What this does not cover (the first two are closed by ADR-0093, the third by
task 4553ce43):

- The state transitions (`transmit`, `mark_paid`, trash, restore, archive)
  lock the row but take no version. Whoever transmits does not state which
  version they reviewed. Task 74427926.
- The discard of a dry run deletes a shadow draft a person has edited, as
  long as the edit landed before the discard read it, and so does the
  recomposition of an event. Whether such a draft should survive is open,
  in the same task.
- MCP still has no tools to edit the header, edit or delete a line, or
  delete a draft (task 4553ce43). They must be built on this funnel.

## Alternatives rejected

- **`expected_version` optional, checked when present.** Rejected: a write
  that does not say which version it is for is exactly the blind write that
  lost the update. Every existing client was updated in the same change, so
  making it optional would have protected nobody.
- **A separate version per line.** Rejected: the lines and the header are one
  fiscal document, the totals live on the header and depend on every line,
  and the defect was precisely a line write that the header's version did not
  see.
- **Lock the row but keep version as a counter.** The lock alone closes the
  transmit race and the IntegrityError, but not the lost update between two
  people (or a person and an agent) who each read the draft and then write.
- **`optimistic_update` (one conditional UPDATE).** Rejected for these writes:
  they insert and delete line rows and recompute totals from them, so the row
  has to stay locked for the whole transaction, not for one statement.
