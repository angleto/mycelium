# ADR-0109: Economic data leaves only through the owner's grant

Status: Proposed (2026-12-08; project mycelium, branch 2.6; task 2d7930d4).
Amends: [ADR-0100](0100-economic-data-is-the-owners.md) (who reads economic data).
Relates to: [ADR-0019](0019-metering-credits-billing.md) (credits and metering),
[ADR-0068](0068-one-operation-registry-for-rest-and-mcp.md) (operations bound to both surfaces).

## Context

ADR-0100 put the owner's rule in one function, `services/economics.py`, and
asked every service read to call it. Two reads did not, and nothing noticed:

- `GET /garden/health` answered every member, a guest included, with the
  metric `autonomous_spend_today`: the credits the autonomous LLM jobs spent
  today and the daily cap (measured on 8d8d3452: a guest got 200 with
  `{"value": 0.0, "floor": 7.5}` while `/billing/usage` refused it);
- `POST /invoices/credit-note` loaded the parent invoice before asking the
  rule, so a member learned the invoice's state from the error: 409
  `invoice.credit_note_parent_invalid` on a draft, 404 on an id that does not
  exist.

An inventory of every surface found more of the same kind: the dry-run XML
and the payload of a payment connector event (checked for `member`), the
received invoices' outcome message, the invoice webhook deliveries, the
balance inside the `INSUFFICIENT_CREDITS` error, the credits of a metered
call, and economic fields inside answers that are not economic as a whole: a
client's hourly rates and IBAN, a project's budget, a task's cost and its
credit budget, a time entry's rate and amount, an agent run's credits, an
executor's credit budget, a schedule's projected cost, the cost of a check,
the credits of a budget escalation, the workspace's credit cap. ADR-0100
listed the rates and the connectors as not covered, and left budgets open
(question D5).

A rule that each read has to remember is forgotten by the next read too.

## Decision

1. **The rule is carried by a type.** `services/economics.py` mints an
   `EconomicGrant` for the owner (`require_owner`, `grant_if_reader`) and for
   the server's own composition (`system_grant`, which names its purpose).
   Nothing else can build one: the constructor takes a module-private key.
   A grant covers one workspace.
2. **Economic loaders take the grant.** Every loader of the invoice, billing,
   budget and payment connector services takes `grant` as a required
   argument and checks that it covers the workspace before it reads. A
   public service function asks for the grant first, before any lookup, so a
   refusal never depends on the state or the existence of what was named.
3. **An economic value inside an ordinary answer is `Economic[T]`.** The
   field accepts only `Economic.of(grant, value)`: a bare value, or a model
   built from an ORM row, fails validation on the first call. It publishes
   the value with a grant and `null` without; its schema is the value or
   `null`, marked `x-economic`. Answers built as plain mappings (the MCP
   tools) pass the value through `economics.reveal_str(grant, value)`. A
   revision snapshot and an escalation's measured detail withhold their
   economic keys by name.
4. **Economic, for this rule, means:** invoices, issuers, connectors, credits
   and their ledger, rate cards and usage (as in ADR-0100), and also the
   client's rates and IBAN, the project's budget, budgets, the task's cost
   and credit or token budget and spend, the time entry's rate and amount,
   the agent run's credits, the executor's credits, the projected costs, the
   cost of a check and the workspace's credit cap. A non-owner still reads
   their own hours, without the rate or the amount, and the seconds budget
   of a task. This answers D5 of ADR-0100 for budgets: they are the owner's.
5. **The garden does not carry the spend.** `autonomous_spend_today` leaves
   the garden health metrics and is removed from the stored daily snapshots
   (migration 0068); the owner reads the autonomous budget from
   `GET /billing/autonomous-budget` (MCP `billing_autonomous_budget`). The
   garden's pause log no longer prints the figures.
6. **The web app reads the capability, it does not deduce it.**
   `GET /workspaces/me` answers `reads_economics` for the role the request
   acts as; the web app keys its copy of that answer by workspace, acting
   role and admin mode, and stops mirroring the rule in the client.
7. **The act-as lever only lowers.** Unchanged from ADR-0100, and now tested
   on the grant: a request asking for owner with a member's membership gets
   no grant, and an owner who does not ask for owner gets none either. MCP
   has no act-as: an agent acts with its person's stored membership.

## Consequences

- A new endpoint that returns an economic field either passes it through a
  grant or fails its first test: the field refuses a bare value. A new
  surface cannot mint a grant: a static test scans the surfaces for
  `system_grant` and for any economic attribute of a mixed entity read
  outside `Economic.of` or `reveal_str`.
- A sweep test seeds a distinctive value in each economic field and calls
  every GET route and every MCP read tool as a guest, a member, the member
  accountable for the task, and the owner acting as a member, and finds none;
  the owner, swept as the control, finds every one.
- A member who sets a task's cost, or a client's rate through a person
  holding owner, does not read it back. Writing an economic value is not
  restricted by this record.
- `INSUFFICIENT_CREDITS` no longer says the balance or the cost; the owner
  reads both on the billing page.
- An owner's agent over MCP reads as the owner. Lowering it needs an act-as
  on the MCP transport, which this record does not add.

## Rejected

- **A check in each router and tool.** It is what ADR-0100 already rejected,
  and what the two reads above forgot.
- **Filtering the economic fields out of the JSON on the way out.** A filter
  by field name is a second list to keep in step with the models, and it
  fails open on a field it does not know. The type fails closed.
- **Leaving the spend in the garden for the owner only.** The garden health
  is a member's page; one metric with a different audience makes every
  reader of the metrics ask who is reading.
