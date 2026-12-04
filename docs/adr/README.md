# Architecture Decision Records

Each ADR records a non-obvious decision: context, decision,
consequences, rejected alternatives. Several decisions here correct the
naive choice that surfaced in critical review: they must not be
regressed.

Format: Status, Context, Decision, Consequences, Alternatives rejected.

## Index

- [0001 Architecture: Python monorepo, single service layer](0001-architecture-monorepo-python-service-layer.md)
- [0002 Multi-tenant: optimistic concurrency, mandatory RLS](0002-multi-tenant-optimistic-concurrency-rls.md)
- [0003 Unified tag with typed satellite profiles](0003-tag-unified-typed-satellite-profiles.md)
- [0004 Deterministic scheduler, not RCPSP](0004-deterministic-scheduler.md) — amended 2026-11-27: a parent spans its subtasks, a missing estimate is unknown, a due date bounds the finish, one slack; amended again 2026-11-27: one placement pass that waits for predecessors
- [0005 Hierarchical memory on pgvector, hybrid RRF retrieval](0005-hierarchical-memory-pgvector-hybrid-rrf.md)
- [0006 At-rest encryption at the volume level](0006-at-rest-volume-encryption.md)
- [0007 Hard memory isolation per (org, project)](0007-memory-hard-isolation-org-project.md)
- [0008 No-ubiquity: events entity](0008-no-ubiquity-events.md) — superseded by addendum: appointments unified onto `tasks` (mig 0094 / 0095 / 0096 / 0097); the legacy events table is gone
- [0009 Invoice immutability, soft-delete carve-out](0009-invoice-immutability.md)
- [0010 Conservation: free AdE service](0010-conservation-ade-free-service.md)
- [0011 SDI: intermediary/mandate model, v1 B2B/B2C](0011-sdi-intermediary-mandate-v1-b2b.md) — revised by [0053](0053-transmitter-not-emitter.md): the mandate is to TRANSMIT, so `TerzoIntermediarioOSoggettoEmittente` / `SoggettoEmittente=TZ` are no longer emitted; `IdTrasmittente` stands
- [0012 LLM/Embedder abstraction, reuse the bitvision pattern](0012-llm-embedder-abstraction.md) — the embedder half is revised by [0061](0061-the-embedder-seam-has-a-side.md): the seam carries a query/document side
- [0013 Planning advisory layer, deterministic core](0013-planning-advisory-layer.md)
- [0014 Personal domain and budget envelope](0014-personal-domain-budgets.md)
- [0015 RLS: two Postgres roles and SECURITY DEFINER provisioning](0015-rls-two-role-and-provisioning.md)
- [0016 Memory: human-like tiering and RAG-pattern alignment](0016-memory-human-tiering-and-rag-alignment.md)
- [0017 English-only project language; i18n-ready message catalog](0017-english-only-i18n-message-catalog.md)
- [0018 Archive backup target (dual copy), distinct from legal conservation](0018-archive-backup-target.md)
- [0019 Metering, credits wallet, rate cards, enforcement](0019-metering-credits-billing.md)
- [0020 Voice notes and conversational capture](0020-voice-notes-conversational-capture.md)
- [0021 Command/intent layer (natural language to deterministic actions)](0021-command-intent-layer.md)
- [0022 Hands-free activation (headphone button): native/OS-assistant](0022-handsfree-activation-native.md)
- [0023 Email connector abstraction and idempotent sync](0023-email-connector-abstraction.md)
- [0024 "Workspace": user-facing name of the tenant; personal-first](0024-workspace-user-facing-tenant-name.md)
- [0025 Resource-aware scheduling and human/LLM work orchestration](0025-work-orchestration-resource-scheduling.md) — amended 2026-11-27: the critical chain is removed (see 0004)
- [0026 Telegram as an in-process LLM assistant channel](0026-telegram-llm-assistant-channel.md)
- [0027 Adjudication framework for multi-agent convergence](0027-adjudication-framework.md)
- [0028 Identity-first addressing and explicit task ownership](0028-identity-first-addressing.md)
- [0029 Note garden ecosystem and typed note/task relations](0029-note-garden-ecosystem.md)
- [0030 Embedding model migration (dual-column)](0030-embedding-model-migration.md)
- [0031 Mindmap layout and edge weights](0031-mindmap-layout-edge-weights.md)
- [0032 `garden_classify(node_id)`: the proposal engine (incl. automatic maturity promotion)](0032-garden-classify-api.md)
- [0033 Anti-monoculture safeguards in `garden_classify`](0033-anti-monoculture-suggestions.md)
- [0034 Humus policy in the LLM walk](0034-humus-policy-walk-llm.md)
- [0035 Garden health sensors dashboard](0035-garden-sensors-dashboard.md)
- [0036 Event bus for multi-agent coordination on the graph](0036-agent-event-bus.md)
- [0037 Online learning loop on garden suggestions](0037-online-learning-loop.md)
- [0038 UUID-prefix entity resolver (`/lookup/{prefix}`)](0038-uuid-prefix-resolver.md)
- [0039 Fungal decomposition pipeline (humus producer)](0039-fungal-decomposition-pipeline.md)
- [0040 Mycelial 4-verb note-note link model](0040-mycelial-link-model.md) — revises ADR-0029 D3
- [0041 Autonomous retention spares the originals](0041-autonomous-retention-spares-originals.md)
- [0042 Tasks as graph nodes + complete auto-classify-on-ingest](0042-tasks-as-graph-nodes-and-complete-autoclassify.md)
- [0043 Human-gated review state for AI-generated nodes](0043-human-gated-review-state-for-ai-generated-nodes.md) — superseded in part by [0075](0075-a-proposal-is-read-before-it-is-decided.md): a reject is the stored state `declined`, not a soft-delete
- [0044 Temporal knowledge graph (Track B)](0044-temporal-knowledge-graph.md)
- [0045 Issuer-scoped API keys, public Invoice API, MCP invoice tools](0045-issuer-scoped-api-keys.md)
- [0046 Two-phase durable invoice transmit (lost-ACK safety)](0046-two-phase-durable-transmit.md)
- [0047 Signed outbound webhooks on invoice state changes](0047-signed-invoice-webhooks.md)
- [0048 Fuel-table retention: pruning is hygiene, not metabolism](0048-fuel-table-retention.md)
- [0049 Working memory is delegated to the calling agent](0049-working-memory-delegated-to-the-caller.md)
- [0050 Structural tag cardinality on tasks and notes](0050-structural-tag-cardinality.md) — revises ADR-0003 (silent on cardinality)
- [0051 Inbound payment connectors (provider webhooks -> FatturaPA)](0051-inbound-payment-connectors.md) — revised by [0054](0054-what-may-become-a-causale.md): a provider's free text never becomes a `Causale`
- [0052 Workflow interchange document (JSON, no database identity)](0052-workflow-interchange-document.md)
- [0053 Mycelium is the soggetto trasmittente, never the soggetto emittente](0053-transmitter-not-emitter.md)
- [0054 What may become a Causale, and where the tracciato's charset is enforced](0054-what-may-become-a-causale.md)
- [0055 Two views of one document, not two documents](0055-two-views-of-one-document.md) — revises the single-surface editor decision in `0228012`
- [0056 An indexing class on the row, not a read boundary](0056-index-scope-opt-out-from-automatic-indexing.md)
- [0057 The browser is a fourth surface, and it holds a scoped credential](0057-the-browser-is-a-fourth-surface.md) — decision 5 (the `externally_connectable` handshake) superseded by [0059](0059-the-extension-asks-to-be-let-in.md)
- [0058 Refuse to serve behind the schema, serve ahead of it](0058-refuse-to-serve-behind-the-schema.md)
- [0059 The extension asks to be let in, it is not handed a secret](0059-the-extension-asks-to-be-let-in.md) — supersedes decision 5 of [0057](0057-the-browser-is-a-fourth-surface.md)
- [0060 The fleet embedding dim is schema, and truncation is declared](0060-the-fleet-dim-is-schema-not-configuration.md)
- [0061 The embedder seam has a side, and the prefix comes from the checkpoint](0061-the-embedder-seam-has-a-side.md)
- [0062 The reranker's number has a scale, and the pipeline stops guessing it](0062-the-reranker-number-has-a-scale.md)
- [0063 Possession of a task is an object, not a column](0063-possession-is-not-state.md) — answers the shareable working-set object left open by [0049](0049-working-memory-delegated-to-the-caller.md)
- [0064 An MCP result is charged for the whole session, so the default shape is the cheap one](0064-a-result-is-charged-for-the-whole-session.md) — completes the input half of the short id in [0038](0038-uuid-prefix-resolver.md); amended 2026-11-27: note text is read by windows within a byte budget
- [0065 A live view asks how much changed, not what changed](0065-a-view-asks-how-much-changed-not-what-changed.md) — reads the activity log of [0002](0002-multi-tenant-optimistic-concurrency-rls.md); defers the push transport of [0036](0036-agent-event-bus.md)
- [0066 A person decides a suggestion; an agent may carry the decision out](0066-a-person-decides-an-agent-carries-it-out.md) — reads the append-only activity log of [0002](0002-multi-tenant-optimistic-concurrency-rls.md) as the record of who wrote a decision; amended 2026-11-26: a suggestion a person wrote is its own decision
- [0067 An instruction is a comment assigned to an agent](0067-an-instruction-is-a-comment-assigned-to-an-agent.md) — keeps closing an instruction a person's act, as [0066](0066-a-person-decides-an-agent-carries-it-out.md) does for accepting a suggestion
- [0068 One operation registry, bound by REST and MCP](0068-one-operation-registry-for-rest-and-mcp.md) — accepted; garden migrated, note reads and the paged note list migrated; makes the parity [0064](0064-a-result-is-charged-for-the-whole-session.md) and [0066](0066-a-person-decides-an-agent-carries-it-out.md) assume a property of construction
- [0069 Any MCP host connects through OAuth, and a person consents](0069-any-mcp-host-connects-and-a-person-consents.md) — reuses the request, answer, collect shape of the device grant (migration 0013) for public OAuth clients
- [0070 A period is reported from a collection, not from a summary](0070-a-period-is-reported-from-a-collection-not-a-summary.md) — reads the append-only activity log of [0002](0002-multi-tenant-optimistic-concurrency-rls.md); declared once on the registry of [0068](0068-one-operation-registry-for-rest-and-mcp.md)
- [0071 The graph reads the notes on its own, and a person decides what it believes](0071-the-graph-reads-the-notes-and-a-person-decides.md) — carries out the autonomous extraction deferred by [0044](0044-temporal-knowledge-graph.md) under the review rule of [0043](0043-human-gated-review-state-for-ai-generated-nodes.md); retires `garden_review_gate_enabled`; one point open (whether `kg_extract` is born proposed)
- [0072 A model declares work done only as the checker](0072-a-model-declares-work-done-only-as-the-checker.md) — the close guard reads the possession of [0063](0063-possession-is-not-state.md); one credential predicate replaces four; writing a workflow becomes a person's act and retires `workflows:write`
- [0073 What a person writes in a body is a link, and the graph reads it without guessing](0073-what-a-person-writes-is-a-link.md) — proposed; reopens item #F of [0038](0038-uuid-prefix-resolver.md); leaves the typed links of [0040](0040-mycelial-link-model.md) unchanged; proposals follow the review rule of [0043](0043-human-gated-review-state-for-ai-generated-nodes.md) and [0071](0071-the-graph-reads-the-notes-and-a-person-decides.md)
- [0074 A search can ask a source outside the workspace, and the workspace keeps the last word](0074-a-search-asks-an-outside-source-and-keeps-the-last-word.md) — proposed; generalises the parallel source of [0034](0034-humus-policy-walk-llm.md) to items that are not blobs; learning follows the properties of [0037](0037-online-learning-loop.md); written references of [0073](0073-what-a-person-writes-is-a-link.md) stay local
- [0075 A proposal is read before it is decided, and a decision never loses anything](0075-a-proposal-is-read-before-it-is-decided.md) — accepted, phases 1 to 3 implemented (pruning and directing a link on the web open); one proposal contract over the mechanisms of [0032](0032-garden-classify-api.md), [0043](0043-human-gated-review-state-for-ai-generated-nodes.md), [0071](0071-the-graph-reads-the-notes-and-a-person-decides.md) and [0073](0073-what-a-person-writes-is-a-link.md); supersedes the "no `rejected` is stored" sentence of [0043](0043-human-gated-review-state-for-ai-generated-nodes.md)
- [0076 An agent checks and revises what a model proposed, and a person keeps the last word unless they hand it over](0076-an-agent-checks-and-revises-a-person-keeps-the-last-word.md) — accepted, phase A implemented; opens the reading of [0075](0075-a-proposal-is-read-before-it-is-decided.md) to assistants; carries out the delegated verification foreseen by [0043](0043-human-gated-review-state-for-ai-generated-nodes.md); phase B implemented (the last word handed over per kind of decision, migration 0037)
- [0077 One way to connect two things, notes or tasks, and the graph follows the work](0077-one-way-to-connect-two-things.md) — accepted, phases A and B implemented; one connection panel and vocabulary over the links of [0029](0029-note-garden-ecosystem.md), [0040](0040-mycelial-link-model.md), [0042](0042-tasks-as-graph-nodes-and-complete-autoclassify.md) and the written references of [0073](0073-what-a-person-writes-is-a-link.md); subtasks and dependencies in the unified weave; whether tasks enter the retrieval walk is open
- [0078 A session is what a person steers, and it says when it needs them](0078-a-session-is-what-a-person-steers.md) — accepted; a session entity above the worker of [0063](0063-possession-is-not-state.md), joined by a server-minted key so the credential predicate of [0072](0072-a-model-declares-work-done-only-as-the-checker.md) is unchanged; its operations on the registry of [0068](0068-one-operation-registry-for-rest-and-mcp.md); steering from the web, over the instructions of [0067](0067-an-instruction-is-a-comment-assigned-to-an-agent.md), left to the next record
- [0079 A person writes to a session through its own inbox, and the page says whether it arrived](0079-a-person-writes-to-a-session-through-its-inbox.md) — accepted; a relay started by each session's hooks polls the server every 5 s and writes into Claude Code's per-session inbox socket, at most once; the server knows no host; only a person sends, never a model; answering a permission prompt from the page is left to a record on channels
- [0080 A session the machine lost is reopened by its id, in its window](0080-a-session-the-machine-lost-is-reopened-by-its-id.md) — accepted; the hooks of [0078](0078-a-session-is-what-a-person-steers.md) keep a `gone` session's directory and tmux place, and `mycelium sessions restore` reopens it through the host's adapter (`claude --resume <id>` for Claude Code)
- [0081 A reset is recommended in the shadow before anything decides it](0081-a-reset-is-recommended-in-the-shadow-before-it-is-decided.md) — proposed; records, inside the hooks of [0078](0078-a-session-is-what-a-person-steers.md), a cost rule's recommendation beside what the session did; local only per [0049](0049-working-memory-delegated-to-the-caller.md), allowed per project; acts on nothing
- [0082 A notification reaches only a destination its person proved](0082-a-notification-reaches-only-a-destination-its-person-proved.md) — accepted 2026-11-27; preferences become caller-only and their destination is derived (account e-mail, linked Telegram chat) instead of free text; migration 0040 rewrites stored targets; and adds `notifications.notify_self` (`mycelium notif send`), a message to oneself on those channels, bounded per hour
- [0083 An agent's time runs beside the person's, and is billed as elapsed](0083-agent-time-runs-beside-the-persons-and-is-billed-elapsed.md) — accepted; an agent's timer never stops the person's (decided by the caller class of [0072](0072-a-model-declares-work-done-only-as-the-checker.md)), belongs to its worker of [0063](0063-possession-is-not-state.md) and ends with its session of [0078](0078-a-session-is-what-a-person-steers.md); reports bill agents as the union of their intervals per client, at an agent rate that defaults to the person's
- [0084 The person at the terminal acts as themselves, and an agent stays an agent](0084-the-person-at-the-terminal.md) — accepted; `mycelium auth unlock` opens a person session the server ends 12 h after the unlock, used only by commands whose parent is the shell it was unlocked in; every other process keeps the agent token, so the caller classes of [0072](0072-a-model-declares-work-done-only-as-the-checker.md) and the timers of [0083](0083-agent-time-runs-beside-the-persons-and-is-billed-elapsed.md) hold for the CLI
- [0085 A draft invoice is one versioned document](0085-a-draft-invoice-is-one-versioned-document.md) — accepted 2026-12-03; every write to a draft (header, lines, AltriDatiGestionali, deletion) presents the invoice's version and goes through one locked funnel, closing the lost update of [0002](0002-multi-tenant-optimistic-concurrency-rls.md) and a line write racing the pre-dispatch commit of [0046](0046-two-phase-durable-transmit.md); replies carry the new version so writes chain
- [0086 An external system delivers notes and tasks through a connector of its own](0086-an-external-system-delivers-through-a-connector.md) — accepted 2026-12-02; an inbound connector owns a `mycelium_ck_` key and writes as its person; `POST /api/v1/ingest` creates notes or tasks and updates them by `external_ref` without overwriting a person's edit; keyed hashing of stored credentials becomes one module; routing by content and OAuth are later phases
- [0087 An upload capability streams on a streaming store, and is spent before the bytes](0087-an-upload-capability-streams-and-is-spent-before-the-bytes.md) — accepted; the single-use `attachment:write` capability opens `POST /attachments/stream` for the parent the query names, `upload_attachment_capability` hands out the route the store supports, and the streaming route claims the token before the body without waiting on a concurrent use
- [0088 The server alone decides what an attachment may render as, and the SPA reads it off the response](0088-the-server-alone-decides-what-an-attachment-may-render-as.md) — accepted; the download route serves `inline` only an allowlist of types, and the SPA keeps a blob's type only for an inline response, retyping everything else `application/octet-stream`
- [0089 An agent granted `time:log` adds the person's time, and the entry says who wrote it](0089-an-agent-granted-time-log-adds-the-persons-time-and-signs-it.md) — accepted; amends 0083 section 1: a model with the `time:log` grant adds a finished entry to the person's time, recorded with its writer (`entered_by_kind`, `entered_by`); pausing, corrections and deletions stay the person's
- [0090 Workspace events leave through the signed webhooks, at workspace scope](0090-workspace-events-leave-through-the-signed-webhooks.md) — accepted 2026-12-03; the endpoints of [0047](0047-signed-invoice-webhooks.md) gain a scope, and an owner points Zapier, n8n or IFTTT at `task.created`, `task.state_changed`, `task.closed`, `task.assigned` and `note.created`, filtered by event and project; the payload carries title, state, project and link, never a body; destination URLs are stored encrypted (migration 0047)
- [0091 An inbound connector is reached over OAuth, by a client that proves a secret and a person who chose the connector](0091-an-inbound-connector-is-reached-over-oauth.md) — accepted 2026-12-04; phase 3 of [0086](0086-an-external-system-delivers-through-a-connector.md): confidential clients (`mycelium_cc_` with a secret) registered in the settings, scope `ingest:deliver` turns the consent into a choice of connector, one-hour access tokens and single-use rotating refresh tokens bound to the grant, a replayed refresh token revokes it
- [0092 An inbound connector tags what it creates, once, with tags a person made](0092-an-inbound-connector-tags-what-it-creates.md) — accepted 2026-12-04; a connector carries generic `default` tags (every item) and `unplaced` tags (added when the delivery names no project), a delivery may name existing generic tags (`tags`, unknown name refused), and all are applied at creation only, never on re-delivery (migration 0049)
- [0093 An invoice transition is a versioned write, and a connector does not throw away a person's edit](0093-an-invoice-transition-is-a-versioned-write.md) — proposed; transmit, mark paid, trash, restore, archive and reopen go through the locked funnel of [0085](0085-a-draft-invoice-is-one-versioned-document.md) with `expected_version` on every surface (public API transmit included); `invoices.composed_version` (migration 0050) lets a shadow discard and a recompose keep a draft somebody changed
