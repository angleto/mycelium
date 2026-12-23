# ADR-0086: An external system delivers notes and tasks through a connector of its own

Status: Accepted (2026-12-02; Angelo asked for an inbound endpoint with an API
key and routing, the same endpoint for notes and tasks, routing optional per
connector, API key or OAuth; he chose the phasing below from the design in
note 912701aa and the study in note bf6cdc97, project mycelium; task 5cb2e9bd)
Relates to: ADR-0047 (signed outbound webhooks, the shape this mirrors for the
other direction), ADR-0021 (a note with no project is personal), ADR-0069
(OAuth, for phase 3).

Note (2026-12-22): where this record calls a note with no project
personal, it means a note filed in no project. It is not private: the
reading boundary is the workspace, and every member of the workspace,
guests included, reads the note
([ADR-0101](0101-a-workspace-can-be-marked-personal.md)). The text below
is kept as decided.

This record decides how a system outside Mycelium (an automation tool such as
Zapier, n8n or IFTTT, a script, a phone agent) creates and updates notes and
tasks. It configures an **inbound connector**, which owns a bearer key and
writes as the person who created it, and posts to one endpoint,
`POST /api/v1/ingest`. Delivering the same `external_ref` again updates what
it became instead of creating a second one.

## Context

The first use is Plaud recordings through Zapier: one trigger, "Transcript &
Summary Ready", that fires again when Plaud re-transcribes or re-summarises the
same recording. Measured on 2.5 at 7678ad7c:

| what | measured |
|---|---|
| `POST /notes/quick-create` (the Apple Shortcut route) | no idempotency, project resolved by substring: a retry duplicates, a near name files into the wrong project |
| `POST /notes` | takes an `Idempotency-Key`, but the same key with a different body is a 422: a re-summary would fail, not update |
| agent tokens | a token with `notes:write` can edit every note in the workspace, far more than a sender of recordings needs |
| keyed hashing of stored credentials | written twice, in `services/issuer_api_keys.py` and `services/payment_connectors.py`; the second copy ignored `issuer_key_pepper_previous`, so a pepper rotation would have locked every payment connector out (the test that shows it fails on 7678ad7c) |
| who reads a note | the workspace: the `p_notes` policy filters `org_id` only; there is no project membership |

## Decision

1. **A connector is the configured unit** (`ingest_connectors`, migration
   0045): name, sending system, the kinds it may create (`note`, `task`), a
   default project, and a key `mycelium_ck_…` stored only as a keyed digest,
   with expiry, rotation with a bounded grace window, and revocation. A member
   creates one for themselves; the person it writes as, or an owner, manages
   it. Managing it is for a person in the app, never an agent token, the same
   carve-out as issuer keys and agent tokens.
2. **It writes as its person.** Every delivery runs in a tenant session whose
   actor is `acting_user_id`, with that person's real role and the actor kind
   `ingest_connector`, through the ordinary note and task services. It can do
   nothing its person cannot, and stops when they leave the workspace.
3. **One endpoint, two kinds.** The body says `kind`; a kind the connector does
   not accept is a 422. Task fields on a note are refused, not dropped.

   Amended 2026-12-04 (task 04b59727): a note delivery may say `note_kind`
   (`voice` for a recording, `text`, `conversation`). Omitted, a new note is
   `text` and an existing one keeps its kind. A note's kind is fixed once it
   exists, so a later delivery naming another one is a 422
   (`ingest.note_kind_mismatch`), and `note_kind` on a task is refused. The
   digest includes it only when it is stated, so every item delivered before
   the field existed still replays.
4. **Upsert by reference** (`ingest_items`, unique on
   `(connector_id, external_ref)`, claimed in the transaction of the write).
   The same payload replays the first answer; a changed payload updates the
   target only if its version is still the one the connector left. Otherwise a
   person edited it: a note gets the new content as a new part, a task is left
   alone. A target deleted in Mycelium is not brought back. The payload itself
   is not stored, only its digest.
5. **Keyed hashing has one implementation**, `keyed_secret`, with a domain
   separator per credential family; issuer keys keep the empty domain they were
   issued under. Payment connectors now honour the previous pepper.

6. Amended 2026-12-05 (task c72f3c6d, [ADR-0097](0097-a-connector-reads-a-source-through-an-adapter.md)):
   a connector has a `mode`. `push` is everything above. `pull` has no key:
   Mycelium reads a source the connector's person connected (ADR-0095)
   through a source adapter, on an interval or on "Sync now", and creates
   notes only. Its key columns are NULL, a CHECK keeps each mode's shape, a
   rotate is refused (`ingest_connector.not_push`), and the key's
   authentication never matches it. Rule 4 applies at the grain of a part:
   the sync rewrites a part only while it is at the version it left.

7. Amended 2026-12-05 (task c72f3c6d): a revoked connector can be deleted
   (`DELETE /ingest-connectors/{id}`, by whoever may manage it), so it does not
   stay as a dead row. A live one cannot (409 `ingest_connector.not_revoked`):
   revoking is the step that stops deliveries, and deleting only removes what
   is left. Its items, tags and OAuth grants go with it; the notes and tasks
   it delivered stay, because they are the person's.

## Phases

1. This record's decisions: connector, key, endpoint, upsert, settings screen.
2. Routing by content, optional per connector, into projects the connector
   allows, with a fallback project.
   Decided in ADR-0107.
3. OAuth on the connector, usable by any client that supports it (a Zapier
   app, an n8n OAuth2 credential), with the refresh grant ADR-0069 does not
   provide.
   Decided in ADR-0091.

Tags on what a connector creates are decided in ADR-0092.

The outbound direction (events from Mycelium, a read API for scheduled jobs,
actions on existing items) is studied in note bf6cdc97 and is not decided here.

## Consequences

- Zapier (Webhooks by Zapier), n8n (HTTP Request) and any HTTP client work
  today with the header `Authorization: Bearer mycelium_ck_…`. Nothing in the
  domain names a vendor.
- `activity_log` and `entity_revision` accept the actor kind `ingest_connector`;
  revisions a connector writes are on the `api` channel.
- A process that bumps a note's version without a person (none known today)
  would make the next delivery append instead of update: the error is towards
  keeping, never towards overwriting.

## Alternatives rejected

- **`quick-create` or `POST /notes` with an agent token.** No update by
  reference, and the credential is far broader than the job.
- **Reusing `api_idempotency`.** It answers replay or 422, never update.
- **Reusing the tasks' `external_*` columns.** They cover tasks only, and serve
  calendar sync.
- **Classifying the project inside the automation tool** (an AI step in a zap).
  The project list would be copied into the zap and drift, and the decision
  would be invisible in Mycelium.

## What it does not cover

- No per-connector rate limit and no IP allowlist. The key has 256 bits of
  entropy and every refusal is a security event; a flood by a valid key is
  bounded by the person who holds it. Revisit if a connector is ever shared
  outside its person's control.
- Project confidentiality: moving an item between projects does not change who
  reads it (see Context).
- IFTTT as a sender, until it is verified that its web request action can carry
  an `Authorization` header: the key never goes in a URL.
