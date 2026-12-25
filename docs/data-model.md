# Data model

Logical schema. Every org-scoped entity has `org_id`, `version`
(optimistic concurrency) and timestamps. Mandatory RLS on every
org-scoped entity. Memory is partitioned by `org_id`.

## Tenancy and taxonomy

- `organizations` (the tenant table; user-facing name "workspace",
  ADR-0024) `(id, name, fiscal_profile: { regime RF.., p_iva, cf,
  structured address, rea, cassa }, personal_owner_id -> users)`;
  `personal_owner_id` set marks the owner's personal workspace: only they
  are a member and no account-bound credential reaches it (ADR-0101)
- `users(id, email, password_hash, ...)` (global)
- `memberships(org_id, user_id, role[owner|admin|member|guest])`
- `tags(id, org_id, kind[generic|client|project|memory_channel], name,
  color, status, version)` — `client` and `project` are the
  **structural** kinds (cardinality-constrained on the junctions,
  ADR-0050); `generic` and `memory_channel` are free-form facets,
  unconstrained many-to-many
- `client_profile(tag_id PK FK->tags.id, ragione_sociale,
  id_fiscale_iva(country,id), codice_fiscale, address(indirizzo,cap,
  comune,provincia,nazione), codice_destinatario|pec)`
- `project_profile(tag_id PK FK->tags.id, client_tag_id FK->tags.id
  NOT NULL, rate, currency, budget, workflow_id?)` — every project has
  exactly one client (ADR-0050 (d)), and it is the truth from which a
  tagged entity's client is derived
- `task_tags(task_id, tag_id)` (one relation per kind: exactly one
  `client` row and exactly one `project` row per task, the client
  being that project's `client_tag_id`)

## Tasks, dependencies, scheduling

- `tasks(id, org_id, title, description, state_id, priority,
  start_date?, due_date?, estimate_effort_h?, remaining_effort_h,
  actual_start?, is_milestone, executor_kind[human|llm_agent],
  executor_user_id?, schedule_mode[auto|manual],
  constraint_kind[none|SNET|MSO|MFO], constraint_date?,
  monetary_cost?, location?, necessity[must|should|nice], budget_id?,
  index_scope[org|none], parent_task_id?, created_by, version)`; also
  `work_round` (reopenings, migration 0060) and `check_round` (rounds of
  verification: exits from a checking station plus reopenings, kept by the
  trigger `tasks_check_round`, migration 0100)
  - `index_scope='none'` keeps title and description out of the
    automatic search index. It is not a read boundary and not a filter
    on the free-text `q=`; see ADR-0056.
  - context/preconditions via `generic` tags with a namespace
    convention (e.g. `ctx:requires-computer`, `place:hardware`)
- `task_assignees(task_id, user_id)`
- `task_dependencies(id, org_id, predecessor_id, successor_id,
  type[FS|SS|FF|SF], lag_working_minutes signed, reason?)`; `reason` is why
  the successor waits, asked of whoever sets one, null on those set before
  migration 0108. Who set it is the `create` entry of `activity_log`,
  who last put it back its latest `restore` entry (docs/adr/0129)
  - constraints: no self-dependency, unique(predecessor_id,
    successor_id, type), predecessor and successor same `org_id`
- `removed_dependencies(id, org_id, predecessor_id, successor_id, type,
  lag_working_minutes, reason?, set_at, removed_at)`: a dependency that was
  removed, kept under its id so it can be put back equal; deleted when it is
  put back, or with either task. Listed as an ended wait
  (`GET /dependencies/ended`) while the same wait is neither in place nor
  ended again later. Who ended it is the latest `delete` entry of
  `activity_log` (docs/adr/0129)
- `schedule(task_id PK, es, ef, ls, lf, slack (signed),
  on_logical_critical_path, scheduled_start, scheduled_end,
  estimate_missing, dates_lower_bound, due_margin_minutes,
  computed_at, input_fingerprint)` (derived; not subject to user
  optimistic concurrency; the most recent recompute supersedes the
  previous)

## Calendars and appointments

- `working_calendars(id, org_id, name, is_default, weekly_hours,
  timezone)`
- `calendar_holidays(calendar_id, date)`
- `user_calendar(user_id, calendar_id, daily_capacity_h)`
- **Appointments are tasks** (migration 0094, ADR-0008 addendum): a
  task with `start_at` (timestamptz) + `duration_minutes` (int) IS
  the calendar block. The pair is enforced by a CHECK constraint
  (both set or both NULL).
- `task_participants(task_id, identity_id, org_id, start_at,
  duration_minutes)` — additional identities pinned to an
  appointment-task. The window is denormalised so the GiST EXCLUDE
  constraint
  `no_overlap_task_participants(identity_id, tstzrange(...))` enforces
  no-ubiquity per identity. The 0096 trigger
  `sync_task_assignee_participant` mirrors the assignee into a
  participant row, so the single EXCLUDE covers both the assignee
  and every extra invitee. The 0095 trigger
  `sync_task_participants_window` keeps the denormalised columns
  aligned with the parent task and removes all participants if the
  appointment status is dropped (duration_minutes → NULL).
- Google Calendar ingest writes appointment-tasks; the sync state
  (`external_provider`, `external_id`, `external_subscription_id`)
  lives on `tasks` (migration 0097, partial UNIQUE on
  `(external_subscription_id, external_id)`). The legacy `events` /
  `event_participants` tables are gone.

## Workflow

- `workflow_defs(id, org_id, name, is_default)`
- `workflow_states(id, workflow_id, name, ord, is_initial, is_terminal)`
- `workflow_transitions(id, workflow_id, from_state_id, to_state_id)`
- project override via `project_profile.workflow_id`

## Time tracking

- `time_entries(id, org_id, task_id, user_id, started_at, ended_at?,
  duration?, billable, rate_snapshot, description, version)`

## Personal domain and budget

- `budgets(id, org_id, name, category, period[month|quarter|year|
  custom], period_start, period_end, amount, currency, version)`
- `tasks.budget_id? FK -> budgets.id`; `tasks.monetary_cost?`;
  `tasks.location?`; `tasks.necessity[must|should|nice]`
- Advisory capabilities (what-can-i-do-now, errand bundling,
  prioritization within budget) live in the service layer, not in
  tables: deterministic queries over
  `tasks` (incl. appointment-tasks) / `schedule` /
  `task_participants` / `budgets` accessible to the user within an
  org.

## Metering and credits

- `wallets(org_id PK, balance_credits, version)`
- `credit_ledger(id, org_id, kind[grant|debit], credits, operation_id,
  ref, created_at)` append-only (trigger); idempotent on
  (org_id, operation_id)
- `model_rate_cards(model_id PK, provider, credits_in_per_ktok,
  credits_out_per_ktok, markup_pct, tier,
  is_active)`
- `storage_rates(scope[db|s3] PK, credits_per_gb_month)`
- `usage_records(id, org_id, op, model_id?, tokens_in?, tokens_out?,
  cache_read?, cache_write?, cache_write_1h?, reasoning?, provider?,
  provider_cost?, currency?, price_source?, (cost NULL = unknown; units_in is the whole prompt)
  bytes?, period?, credits, created_at)`
- `byok_accounts(id, org_id, user_id, provider, secret_ref,
  platform_fee_factor)` (encrypted key, ADR-0006)
- Enforcement in the service layer (choke point, like RBAC); admin
  grant via an audited privileged path. See ADR-0019.

## Notes and voice capture

- `notes(id, org_id, kind[voice|text|conversation], title?, summary?,
  audio_ref?, status, index_scope[org|none], created_by, version)` (the
  body lives in `note_part`; migration 0012 dropped `notes.transcript`)
  - `index_scope` is on the note, not on the part, so a part added to a
    scoped-out note is born scoped out too. ADR-0056.
- `note_tags(note_id, tag_id)` (one relation per kind, like
  `task_tags`; migration 0016 dropped `notes.project_id`, so the
  junction is the only truth). A note carries exactly one `client` row
  and AT MOST one `project` row: no project = the no-project search
  filter (`memory_blobs.project_id` NULL), a first-class state and not
  a missing field. It does not restrict who reads the note: every
  member of the workspace does (ADR-0101). ADR-0050.
- `note_turns(note_id, ord, role[user|llm], content)` (conversation
  kind)
- `note_tasks(note_id, task_id)` (action item -> Task, the email->task
  flow)
- raw audio on S3 (`audio_ref`), never in the DB; configurable
  retention (default: delete after confirmed transcription)
- rate card / `usage_records`: first-class unit
  (token|audio_minutes|tts_chars|gb_month), refines ADR-0019
- workspace isolation + provenance for cascading GDPR erasure
  (S3 audio + transcript + memory blob + generated tasks). See
  ADR-0020.

## Email

- `email_accounts(id, org_id, user_id, connector[gmail_oauth|
  proton_bridge|generic_imap], imap_*, smtp_*, server_certificate?,
  auth_type, secret_ref, bridge_endpoint?, status, version)`
- `email_messages(id, org_id, account_id, message_id, thread_id,
  "from", subject, snippet, body_ref, received_at,
  thread_last_activity, linked_task_id?, linked_note_id?)`. A message
  becomes one task and one note at most: each link is set once and never
  moved to another target (trigger, migration 0116), except by a note
  merge, which moves the note link from the trashed source to the target
  that supersedes it; a purged target clears it. A merge undone by hand
  (the source out of the trash and an earlier revision of each note) does
  not move the link back: the email keeps the note it was merged into.

## Memory

- `memory_blobs(id, org_id, project_id?, namespace, text?, summary?,
  embedding vector, model_id, dim, fts tsvector, trgm, importance,
  concept_id?)`
  - `PARTITION BY org_id`; mandatory RLS on `org_id`: the
    workspace is the reading boundary (ADR-0101). `project_id` is a
    filter: a search that names no project reads the whole workspace, and
    one that names a project also finds the blobs whose reach is the
    workspace (ADR-0123). NULL means written in no project, where a
    projectless note indexes, and can be asked for explicitly (ADR-0050)
  - `memory_blob_tags` holds at most one project tag per blob, and it
    agrees with `project_id` (enforced by the database, migration 0081);
    the other tags are not limited, since consolidation unions those of
    the blobs it merges as provenance (ADR-0050)
  - per-partition indexes: HNSW on `embedding`, GIN on `fts`, GIN/GiST
    trigram on `trgm`
  - `text_written_by`, `text_worker_id`, `text_model_id`,
    `text_written_at` sign the text the memory has now; `created_by` and
    `created_at` say who began it (ADR-0123)
- `memory_blob_revision(blob_id, text, written_by?, person_id?, worker_id?,
  origin_model_id?, written_at, replaced_at, similarity?, sources[])`: a text
  a merge replaced. Erased with its memory, with the person who wrote it
  (`person_id`) and with any source it names (ADR-0123)
- `memory_exposure(id, org_id, blob_id, at, event[served|opened|cited],
  call_id?, rank?, surface?, probability?, source_kind?, source_id?,
  worker_id?, task_id?, lease_id?)`: what a memory was given and cited for
  (ADR-0135). `served` has the call, the rank and the surface; `cited` has the
  text that names the memory. No text is copied. Goes with its memory, loses
  the session, the task and the hold when those go, pruned after
  `memory_exposure_retention_days`
- `blob_sources(blob_id, source_kind, source_id, created_at)`
  (explicit N:1 provenance for GDPR deletion)

## Invoicing and conservation

- `invoices(id, org_id, client_tag_id, kind[invoice|credit_note],
  parent_invoice_id?, number, series, year, state[draft|transmitted|
  terminal], identificativo_sdi?, sdi_status, payment_status, paid_at?,
  paid_amount?, xml_ref, version)`
  - immutable after emission; the number is allocated concurrency-safe
    only at the draft -> transmitted transition
  - `document_date` is the calendar date of `issued_at` in the issuer's zone
    (`issuer_profiles.timezone`, an IANA name), written with it and never
    recomputed; `year` is the year of that date, and on a draft not issued yet
    only the year it was written in. ADR-0132, migration 0130.
  - `payment_due_date_from_terms` says whether the payment terms give
    `payment_due_date`; while they do, a draft not issued yet stores none and
    the date is counted from `document_date` at the issue. ADR-0132, migration
    0131.
  - `payment_terms_days` is what was set on a draft, null meaning inherited;
    once there is a `document_date` it is the record of the document's terms,
    null meaning none. `stated_terms_days` are the days the XML and the PDF of
    such a document carry: null beside a due date chosen by hand. ADR-0132.
  - `stated_payment_conditions_code` and `stated_payment_method_code` are the
    codes such a document carries, its own or those it inherited when it was
    issued: null without a payment block. `payment_conditions_code` and
    `payment_method_code` stay what was set on it, and an empty `payment_iban`
    means none. ADR-0132, migration 0132.
  - `inherits_payment_iban` says whether a draft with an empty `payment_iban`
    takes its client's or its issuer's when it is issued: false on a document
    a payment connector wrote. ADR-0132, migration 0133.
- `invoice_lines(invoice_id, ..., natura?, esigibilita_iva?, ritenuta?,
  cassa?, bollo?)`
  - `quantity` / `unit_price` are `Numeric(_,4)` and the XML emits them
    at those same 4 decimals, so `PrezzoTotale` equals the product of
    the operands the receiver reads (SdI re-checks that arithmetic)
- `invoice_line_altri_dati(invoice_line_id, ord, tipo_dato,
  riferimento_testo?, riferimento_numero?, riferimento_data?)`
  - FatturaPA `AltriDatiGestionali` (2.2.1.16), 0..N per line and
    ORDERED (`ord`, unique per line): a typed child table rather than
    JSONB on the line, per ADR-0003. Empty by default; editable only
    while the invoice is a draft (ADR-0009). Migration 0088.
- `sdi_mandates(id, org_id, scope, valid_from, valid_to, revoked_at,
  audit)`
- `conservation_records(invoice_id|receipt_id, provider[ade_free],
  adhesion_status, in_coverage bool, hash?, conserved_at?)`
- `invoices` also carries `progressivo_invio` / `nome_file` (the emitted SdI
  file identity, COMMITTED before dispatch and reused verbatim on a resend;
  partial index `ix_invoices_nome_file` — it is the lost-ACK correlation key),
  `sdi_dispatch_started_at` (the two-phase dispatch lease: non-null = an
  unsettled dispatch owns the invoice; expired + null `identificativo_sdi` =
  retryable) and `sdi_env_used` (the SdI environment stamped at the
  pre-dispatch commit; a retry under a flipped environment is refused).
  ADR-0045/ADR-0046.
- `issuer_api_keys(id, org_id, issuer_profile_id FK cascade, created_by FK
  users set-null, name, key_public_id UNIQUE, secret_hash UNIQUE (=HMAC-SHA256
  (pepper, raw)), permissions text[], previous_secret_hash?, rotated_at?,
  previous_secret_expires_at?, previous_secret_last_used_at?, expires_at NOT
  NULL, last_used_at?, revoked_at?, version)` -- a per-issuer credential for the
  public Invoice API (`/api/v1`); ENABLE RLS so the SECURITY DEFINER
  `authenticate_issuer_api_key` reads a row with no tenant GUC (ADR-0045).
- `api_idempotency(id, org_id, issuer_profile_id?, actor_id?, endpoint,
  idempotency_key, request_hash, response_snapshot jsonb?, invoice_id?,
  created_at)` -- exactly one principal per row; partial UNIQUE
  `(issuer_profile_id, endpoint, idempotency_key)` for the invoice API and
  `(org_id, actor_id, endpoint, idempotency_key)` for the creates of a task, a
  note, a task comment and a memory blob, whose snapshot is only the created
  id (`services/idempotency`); FORCE RLS. The atomic claim that stops a retry
  double-filing an invoice or creating a second object. An executor's step
  key (migration 0100, [executor contract](executor-contract.md)) also sets
  `task_id?` (cascade) and `check_round?`, is unique on `(org_id, actor_id,
  idempotency_key)`, keeps the whole answer as its snapshot, and is deleted
  when the task's `check_round` advances (`trg_tasks_step_keys_end`).
- `issuer_key_rate_limit(key_id, endpoint_class, org_id, window_start, count)` --
  the per-key fixed-window rate bucket (FORCE RLS).
- `auth_throttle(bucket, window_start, count)` -- the fixed-window bucket of
  the open `/auth` routes (migration 0106, `services/auth_throttle`): one row
  per route class and network origin, or per address an auth mail is asked for,
  keyed by a SHA-256 digest so no address is stored in clear. No tenant and
  no RLS, as `password_reset_tokens`; each charge deletes the rows whose
  window has ended, so a row lives at most one window past its last charge.
- `auth_login_failures(bucket, failures, last_failure_at, not_before?)` -- the
  failed password logins of one claimed address or one trusted device
  (migration 0107, [ADR-0128](adr/0128-a-failed-login-slows-the-unrecognised-client.md)):
  attempts charged since the last session, and the instant before which the
  next is refused. SHA-256 bucket keys, no RLS; a row is deleted 30 days after
  its last charge.

## Inbound payment connectors (ADR-0051, migrations 0092-0098)

- `payment_connectors(id, org_id, issuer_profile_id FK cascade, created_by FK
  users set-null, provider[stripe|mycelium], label, signing_secret_ciphertext,
  previous_signing_secret_ciphertext?, previous_signing_secret_expires_at?,
  signing_secret_ciphertext NULLABLE (a vendor connector exists before its
  provider has issued one -- the URL carries its id, so it must exist first;
  ENABLING is what requires a secret), api_key_hash?, previous_api_key_hash?,
  previous_api_key_expires_at? (armed only for providers that can send a
  custom header, i.e. the native contract), enabled,
  invoice_mode[transmit|draft|dry_run|off],
  credit_note_mode[transmit|draft|dry_run|off],
  emission_event[invoice.paid|payment_intent.succeeded|
  checkout.session.completed], refund_event[refund.created|charge.refunded],
  payment_sync_enabled, series?,
  default_purpose?, default_vat_rate?, default_vat_nature?,
  default_line_description?, amounts_include_vat,
  default_payment_conditions_code?, default_payment_method_code?,
  default_country_code?, vat_pricing[auto|gross|net], metadata_vat_keys text[], metadata_tax_code_keys
  text[], metadata_sdi_keys text[], metadata_pec_keys text[], revoked_at?,
  last_event_at?, version)` -- UNIQUE `(issuer_profile_id, label)`;
  `emission_event` and `refund_event` are each ONE value rather than a set,
  because a provider announces the same money several times in both directions
  and honouring every announcement would double-invoice (emission) or file two
  credit notes for one refund (reversal: the two Stripe announcements only
  deduplicate while the charge carries expanded `refunds.data`). The signing
  secret is a reversible Fernet envelope, the optional ingress key a peppered
  one-way hash. ENABLE (not FORCE) RLS, so the SECURITY DEFINER
  `resolve_payment_connector(uuid)` reads a row with no tenant GUC; it returns
  nothing for a revoked row and NULLs an expired grace copy.
- `payment_connector_refusals(connector_id PK FK cascade, org_id FK cascade,
  window_start, count)` -- fixed-window cap on how many REFUSED deliveries per
  connector get appended to the ledger, so an unauthenticated caller who
  learned a URL cannot grow it without bound. Counts refusals, never requests:
  a signed burst is by definition the provider. ENABLE (not FORCE) RLS, like
  `payment_connectors`, because it is maintained on the no-tenant ingress path.
- `payment_connector_events(id, org_id, connector_id FK cascade,
  provider_event_id, event_type, payload jsonb, occurred_at?,
  status[pending|processing|done|ignored|no_billing_data|needs_attention|dead],
  attempt_count, max_attempts, next_attempt_at, last_attempt_at?, processed_at?,
  provider_customer_id?, dry_run, dry_run_xml?, last_error?, error_detail?,
  invoice_id? FK invoices
  set-null)` -- the ingress ledger and the work queue. UNIQUE
  `(connector_id, provider_event_id)`; index on `(connector_id, created_at)`
  plus partial indexes on `next_attempt_at WHERE status='pending'`, on
  `last_attempt_at WHERE status='processing'`, on `(connector_id, created_at)
  WHERE status IN ('needs_attention','dead')` and on `(connector_id,
  provider_customer_id) WHERE status='no_billing_data'` (the re-arm sweep).
  FORCE RLS.
- `payment_object_links(id, org_id, connector_id FK cascade, object_kind[invoice|
  payment_intent|checkout_session|charge|credit_note|refund], object_id,
  invoice_id FK invoices RESTRICT)` -- UNIQUE `(connector_id, object_kind,
  object_id)`, index on `invoice_id`. FORCE RLS.
- `payment_webhook_deliveries(id, org_id, connector_id FK cascade, provider,
  outcome[accepted|duplicate|signature_invalid|disabled|payload_invalid|
  too_large], http_status, event_id? FK payment_connector_events set-null,
  provider_event_id?, body_bytes, body_sha256?, signature_present,
  api_key_present, received_at)` -- one row per inbound delivery attempt; the
  body is represented by its SHA-256, never stored. Index on
  `(connector_id, received_at)` plus a partial one `WHERE outcome NOT IN
  ('accepted','duplicate')`. FORCE RLS.
- `payment_customer_links(id, org_id, connector_id FK cascade,
  provider_customer_id, client_tag_id)` -- UNIQUE `(connector_id,
  provider_customer_id)`, index on `client_tag_id`. Like
  `invoices.client_tag_id` it is a bare UUID with no FK. Holds NO fiscal data:
  the counterpart's fiscal identity lives in `client_profile`, fed from the
  provider's customer events through `taxonomy.fill_client_gaps`. FORCE RLS.
- Migration 0092 also widens the `activity_log` and `entity_revision`
  actor-kind CHECKs with `payment_connector`.

## Inbound connectors over OAuth (ADR-0091, migration 0048)

- `oauth_clients` gains `client_secret_hash` (keyed digest, only on hand-registered
  `mycelium_cc_` rows; partial UNIQUE) and `client_secret_rotated_at`.
- `oauth_authorization_requests` gains `purpose[assistant|ingest]` and
  `ingest_connector_id` (no FK: the connector is re-read at the exchange).
- `ingest_oauth_grants(id, org_id, connector_id FK cascade, client_id,
  client_name, client_registration, redirect_uri, approved_by_id FK users
  set-null, approved_at, last_used_at, revoked_at, revoked_reason[person|
  refresh_reuse|client_removed])` -- `revoked_at` and `revoked_reason` are set
  together.
- `ingest_oauth_tokens(id, org_id, grant_id FK cascade, kind[access|refresh],
  token_hash UNIQUE, expires_at, used_at)` -- `used_at` only on refresh tokens.
- Both tables are org-scoped under RLS; the `SECURITY DEFINER` functions
  `authenticate_ingest_oauth_access(bytea)` and `find_ingest_oauth_refresh(bytea)`
  resolve a token before the tenant is known.

## Inbound connector tags (ADR-0092, migration 0049)

- `ingest_connector_tags(org_id, connector_id FK cascade, role[default|unplaced],
  tag_id FK tags cascade)` -- PK `(connector_id, role, tag_id)`, index on
  `tag_id` for the cascade. Generic tags only, checked by the service. FORCE
  RLS. Read once per delivery that creates an item; never consulted on an
  update.

## Notifications, collaboration, audit

- `notifications(id, org_id, user_id, channel, event_type, payload,
  status)`
- `notification_prefs(user_id, event_type, channels)`
- `comments(id, org_id, task_id, user_id, body, created_at)`
- `attachments(id, org_id, task_id?, email_message_id?, blob_ref)`
- `activity_log(id, org_id, actor_id, entity, entity_id, action, diff,
  ts)` (append-only)
