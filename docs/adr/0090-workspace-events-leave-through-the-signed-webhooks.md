# ADR-0090: Workspace events leave through the signed webhooks, at workspace scope

Status: Accepted (2026-12-03; Angelo asked for notifications to Zapier, n8n
and IFTTT when a task changes state or closes, and for a daily plan and a
Kiwiprocess link built on them; he approved the design in note fb36b7aa,
project mycelium, with the title and project name in the event and owners only;
task 5cb2e9bd)
Relates to: ADR-0047 (signed invoice webhooks, the mechanism extended here),
ADR-0086 (the inbound direction), ADR-0082 (notifications to a person, which
this is not).

An owner points an automation tool, or any HTTPS receiver, at the task and note
events of the workspace. The events travel through the webhook machinery of
ADR-0047, whose endpoints gain a scope.

## Context

Measured on 2.5 at 02dfd94c (2.5.6 and one ADR):

| what | measured |
|---|---|
| `webhook_endpoints` | bound to an issuer profile (`issuer_profile_id NOT NULL`); invoice events only |
| what that machinery already has | transactional outbox, HMAC over `{timestamp}.{body}`, encrypted and rotatable secret, SSRF guard repeated at send, retries with backoff, worker lease, dedupe on `(endpoint_id, dedupe_key)` |
| the destination URL | stored in clear; an IFTTT Maker URL ends with the account's key |
| where a task changes state | `tasks.set_state`, which already reads whether the target state is terminal |
| where tasks appear | `tasks.create_task`, and `recurrence.maybe_spawn_next` (writes `Task(...)` directly); `google_calendar` mirrors calendar events as tasks |
| where the assignee changes | `tasks.update_task`, through `assignee_id` |
| `event_bus` (ADR-0036) | garden proposals only |
| notifications (ADR-0082) | to a person, on a destination they proved |

## Decision

1. **One webhook mechanism with a scope.** An endpoint is `invoices` (bound to
   an issuer profile, as before) or `workspace` (no issuer profile). A CHECK
   ties the scope to the column. A workspace delivery names its subject in
   `entity` / `entity_id`. Migration 0047.
2. **A closed, versioned vocabulary:** `task.created`, `task.state_changed`,
   `task.closed` (beside `task.state_changed` when the target state is
   terminal), `task.assigned` (the assignee set to someone; clearing it is not
   an event), `note.created`. The names are a public contract and are not the
   audit log's action names.
3. **Emitted explicitly by the domain funnels**, after their write and in its
   transaction: `create_task`, the recurrence spawn, `set_state`, `update_task`
   when the assignee changes, `create_note`. The builder runs inside a
   savepoint and only if a workspace endpoint exists; every error is logged
   and swallowed, so a webhook never fails the write.
4. **Payload:** the event, the time, the schema version, the workspace, the
   actor kind, and the object's id, title, state (name, terminal), project
   (id, name), assignee id, due date and link to the app. Never a description,
   a note body or a comment. The body's `id` is the delivery id, the same as
   the `X-Webhook-Id` header and stable across retries, because some receivers
   (an IFTTT applet, a Zapier Catch Hook) do not expose headers.
5. **Filters per endpoint:** event types and projects; empty means all.
6. **Owners only**, in Settings, Connections; never an agent token. Events
   leave the workspace for a third party.
7. **The destination is sealed:** stored as a Fernet envelope like the signing
   secret, with a SHA-256 for the no-duplicate index and a hint (scheme and
   host) for the screen, the API and the audit log. A migration cannot encrypt
   (the key belongs to the application), so 0047 fills digest and hint and
   the worker seals existing URLs at start, whether or not deliveries are on.

## Consequences

- Zapier (Catch Hook), n8n (Webhook node) and IFTTT (Maker URL) receive the
  events with no code in Mycelium that names them.
- `MYCELIUM_WEBHOOKS_ENABLED` turns on both invoice and workspace deliveries;
  it is off by default and in every deploy configuration in this repository.
- The invoice API returns `url_hint` instead of `url`.
- A workspace with no endpoint pays one indexed lookup per audited write.

## Alternatives rejected

- **Deriving events from `audit.log`**, the one funnel of every write. It
  would make internal action names and diffs a public contract, and send out
  writes nobody chose to expose.
- **A second webhook system for the workspace.** Signature, SSRF guard and
  retries would drift apart, as key hashing did before ADR-0086.
- **Notifications (ADR-0082).** They go to a person on a proved destination;
  a webhook goes to a machine an owner chose.

## What it does not cover

- Tasks mirrored from Google Calendar do not emit `task.created`. They are a
  copy of another system's events, the first sync would flood the receiver,
  and an automation tool can read the calendar itself.
- Subscriptions created by the client (REST hooks for a Zapier app or an n8n
  node): with OAuth, ADR-0086 phase 3.
- Reading the day's plan, and actions on existing items: note bf6cdc97.
- A later revision drops the cleartext `url` column once no row carries it.
