# ADR-0100: Economic data is the owner's, and each person reads their own time

Status: Accepted (2026-12-08, by Angelo, comments 3dacbf91 and 7a0925e9 on task 2d7930d4; proposed 2026-12-06; project mycelium, branch 2.6).
Relates to: [ADR-0019](0019-metering-credits-billing.md) (credits and metering),
[ADR-0083](0083-agent-time-runs-beside-the-persons-and-is-billed-elapsed.md) (whose timer it is).
The general theory of roles, rates and what an aggregate lets one deduce is
task 7e5c2407 (note b10217e4); this record is the part of it that is decided.

## Context

Measured on 2.6 (afcee8a2): any membership of a workspace, a guest included,
read the workspace's money and every person's time. `GET /invoices`,
`GET /invoices/{id}` and `GET /billing/balance` checked no role;
`GET /time/entries`, its single entry and its CSV returned every person's hours
with their `rate_snapshot` unless the caller itself passed a `user_id`. The MCP
tools decided by the token's scope alone, and the web app hid only the billing
actions. The reports were the one place with a check, and it was the wrong
way round: a guest was refused the report but not the rows it is computed
from. Three surfaces, three answers to the same question.

## Decision

1. **The money is the owner's.** Invoices (list, detail, lines, XML, PDF,
   notifications), issuer profiles and their counters, the credit balance and
   ledger, the metered LLM usage and the rate cards are read only by the
   owner. An invoice write is the owner's too, because its answer is the
   invoice. Anyone else gets a refusal with the code `economics.owner_only`,
   never an empty list that reads as "there is nothing" and never a 500.
2. **Time is the person's.** The owner reads every person's time entries.
   Anyone else, member or guest, reads their own: the list, a single entry,
   the CSV, the reports and the work digest. Asking for another person by
   `user_id` is refused with `time_entry.own_only`; another person's single
   entry, read or corrected, is answered as a missing one, so a guessed id
   does not learn that it exists. Reading one's own time is never refused: a
   guest gets its own reports, which the old member minimum refused.
3. **One check, in the services.** `services/economics.py` holds the rule, and
   every service read above asks it with the caller's id. REST, MCP and the
   CLI reach the services, so they answer alike without a line of their own.
   The services keep unchecked loaders for their own composition (the timer
   operations, the payment connector, metering); a test scans every router,
   the MCP server and the CLI for a call to one of them.
4. **The role is the one the request acts as.** It is the effective role of
   `rbac.require_role`: the "act as" lever of the web app and of the CLI lowers
   it, never raises it, and a platform admin in admin mode acts as owner. An
   owner acting as a user reads like a user. The CLI asks for owner on the
   commands that read invoices or list time, clamped by the server to the
   membership like every request.
5. **`admin` counts as owner** until task bfa6d24a merges the workspace role
   `admin` into `owner`. Refusing it now would take the money away from the
   people who administer their workspace today.
6. **The workspace's own credentials are admitted by kind.** An issuer API key
   and a payment connector were set up by an owner, are confined to one issuer
   by their own checks, and run with the role pinned to `member` because they
   have no membership. Invoicing for their issuer is what they exist for.
7. **The web app follows.** `/billing` and `/invoices` show a page reserved to
   the owner instead of their requests, and their navigation entry is hidden;
   the issuer panel and the invoice-numbering widget are not offered. `/time`
   shows what the API returns, the caller's own entries, without the grouping
   by person; a guest gets no timer, correction or deletion control.

## Consequences

- A member who used to compose invoices no longer can. The rule says the
  invoice is the owner's, and a write that answers with the invoice is a read.
- An owner in the default "user" mode of the web app or the CLI is refused the
  billing pages and sees only their own time until switching to owner, as for
  every other owner operation.
- Totals a member sees (reports, digest) are their own totals. Budgets and the
  cost per minute of a project, the aggregates from which other people's hours
  could be deduced, are the owner's alone to read and to write: question D5 of
  note b10217e4, decided in ADR-0109.
- Not covered, and left to the inventory of the formalisation: the hourly
  rates on client profiles, the payment connectors' events and deliveries,
  the SdI mandates and the issuer API key list, the `meter` write.
- The check decides who reads through the services. It is not row-level
  security: a query written outside them reads what RLS lets the workspace
  read, which is everything in the workspace.

## Rejected

- **A check in each router and tool.** That is how the three surfaces came to
  disagree.
- **An empty list for a non-owner.** It cannot be told apart from a workspace
  with no invoices, and an agent would report that as a fact.
- **Answering a member who names someone else's `user_id` with its own
  entries.** The answer would look like the other person's.
- **Reading the stored membership rather than the role the request acts as.**
  The "act as" lever would bind on writes and not on reads.
