"""Every place in the database that could keep a note's text, and what the
erasure of a note does about it (docs/adr/0106, point 12).

Five rounds of the erasure were complete only up to the list somebody wrote
by hand, and each check found a place that list did not hold. This module
is the list, and ``core/tests/test_note_erasure_places.py`` compares it with
the live schema in both directions:

- ``PLACES`` names every table with a column that can hold text: text,
  character, JSON, bytes, a search vector, an embedding, or an array of
  them. A table the schema has and this does not, or the reverse, fails.
- ``UNKEYED`` names every ``uuid`` column with no foreign key (the primary
  key alone excepted): a reference the database does not follow, so a row
  that names an erased note by it outlives the note unless somebody says
  what happens to it.

Each entry says one of four things, and the test checks what it can:

- ``CASCADE``: the table holds a note's text, and a chain of foreign keys
  that delete on delete leads to it from ``notes``. Checked against the
  catalogue.
- ``ERASED``: the table holds text written from a note, and the erasure
  deletes it, empties it or makes the row a tombstone. ``proof`` names the
  test that plants a marker there and sees it go; the test checks that
  the function exists.
- ``NOTHING``: no writer of Mycelium puts a note's text there. ``why`` says
  what the columns hold. What a person types there, or an outside agent
  sends in a call of its own, is theirs: the first two limits of the ADR.
- ``LIMIT``: Mycelium may keep a note's text there and the erasure does not
  reach it. The ADR's Limits name the table; the test checks that they do.

The entries are pairs read in order, never a mapping: a name written twice
is a duplicate the test reports, where a dict would keep the last one.
"""

from __future__ import annotations

import enum
from dataclasses import dataclass


class Keeps(enum.Enum):
    CASCADE = "cascade"
    ERASED = "erased"
    NOTHING = "nothing"
    LIMIT = "limit"


@dataclass(frozen=True, slots=True)
class Place:
    #: A table, or ``table.column`` for an entry of ``UNKEYED``.
    name: str
    keeps: Keeps
    why: str
    #: ``path::test_function`` for ``ERASED``: the test that sees it go.
    proof: str = ""


_MATRIX = "core/tests/test_note_erasure_matrix.py::test_cell"
_LEAVES = (
    "core/tests/test_note_erasure_derivatives.py::test_erasure_leaves_nothing_written_from_the_note"
)
_READ_SET = "core/tests/test_note_erasure_read_set.py"
_SETTINGS = "workspace or account configuration, written by a person; no note text"
_AUTH = "credentials, their digests and the bookkeeping of sign-in; no note text"
_BILLING = "billing and metering: amounts, models, operation ids; no note text"
_INVOICING = "electronic invoicing (parties, lines, SDI files) a person writes; no note text"


PLACES: tuple[Place, ...] = (
    Place("_mycelium_test_database", Keeps.NOTHING, "the mark of a test database"),
    Place(
        "activity_log",
        Keeps.ERASED,
        "diff can hold a part's or a task's words; the rows about every erased note, part, "
        "task and comment get the marker in place of their diff (activity_log_redact_erasure)",
        "core/tests/test_note_erasure_derivatives.py::test_the_log_keeps_no_words_of_an_erased_note",
    ),
    Place(
        "activity_log_erasure_pending",
        Keeps.NOTHING,
        "the ids one erasure declares, kind and id, gone at its commit",
    ),
    Place(
        "adjudication_steps",
        Keeps.LIMIT,
        "an adjudication's payloads and their embeddings, fed by note_conflict, which no "
        "path of the product calls",
    ),
    Place(
        "adjudications",
        Keeps.LIMIT,
        "note_conflict.detect_and_open_conflict writes the first 500 characters of a note "
        "body into context_json; no path of the product calls it",
    ),
    Place(
        "agent_machines",
        Keeps.NOTHING,
        "a machine's name, the names of the projects it may work in, its seats and the "
        "services it offers, declared by its orchestrator",
    ),
    Place(
        "agent_orders",
        Keeps.LIMIT,
        "the instruction a person writes for an outside agent a machine starts",
    ),
    Place(
        "agent_runs",
        Keeps.NOTHING,
        "status, a blocked reason code and an error: the rendered message of a coded domain "
        "error or of a provider failure, none of whose parameters is a note's text",
    ),
    Place("agent_session_boundaries", Keeps.NOTHING, "causes, prompt ids and a token digest"),
    Place(
        "agent_session_exchanges",
        Keeps.LIMIT,
        "what a person or an agent sent an outside agent session, and its reply",
    ),
    Place(
        "agent_session_messages",
        Keeps.LIMIT,
        "messages between outside agent sessions, written by the agents",
    ),
    Place("agent_sessions", Keeps.LIMIT, "an outside agent session's own title and labels"),
    Place("agent_tokens", Keeps.NOTHING, _AUTH),
    Place("agent_workers", Keeps.NOTHING, "a worker's label, model and provider, declared"),
    Place("ai_assistant_oauth_grants", Keeps.NOTHING, _AUTH),
    Place("ai_assistants", Keeps.NOTHING, _SETTINGS),
    Place("alembic_version", Keeps.NOTHING, "the schema revision"),
    Place(
        "api_idempotency",
        Keeps.ERASED,
        "the answer kept for a keyed call can show a note; one naming anything erased or a "
        "host is replaced by a marker (idempotency.erase_answers)",
        "core/tests/test_note_erasure_handoffs.py::"
        "test_a_kept_answer_naming_what_went_is_forgotten_and_its_key_stays_spent",
    ),
    Place(
        "attachments",
        Keeps.CASCADE,
        "a note's files, with notes; their bytes in object storage go before the rows",
    ),
    Place("auth_login_failures", Keeps.NOTHING, _AUTH),
    Place("auth_throttle", Keeps.NOTHING, _AUTH),
    Place(
        "blob_sources",
        Keeps.NOTHING,
        "the provenance of a memory blob: a kind and an id, read by the erasure to find the "
        "blobs it deletes",
    ),
    Place(
        "body_reference",
        Keeps.CASCADE,
        "the words around a citation in a body, with its part; a tombstoned task is "
        "projected again with no text",
    ),
    Place("body_reference_source", Keeps.CASCADE, "the digest of a part's body, with its part"),
    Place("budgets", Keeps.NOTHING, _BILLING),
    Place("capability_tokens", Keeps.NOTHING, _AUTH),
    Place(
        "classification_feedback",
        Keeps.LIMIT,
        "a person's verdict on a suggestion: ids and the classifier's structural signals",
    ),
    Place(
        "classification_jobs",
        Keeps.ERASED,
        "the classifier's queue: a node's kind and id, an error; deleted for an erased note",
        _LEAVES,
    ),
    Place(
        "classification_personal_prior",
        Keeps.NOTHING,
        "a person's prior per feature, keyed by tag id or link target id (feature_key)",
    ),
    Place(
        "classification_personal_prior_snapshot",
        Keeps.NOTHING,
        "a copy of those priors, keyed the same way",
    ),
    Place("client_profile", Keeps.NOTHING, _INVOICING),
    Place("comment_index_pointer", Keeps.CASCADE, "a comment blob's content digest, with notes"),
    Place(
        "comments",
        Keeps.CASCADE,
        "annotations on a part go with the part; those a model wrote from what went, and "
        "their replies, are deleted by the erasure (test_a_comment_the_assistant_wrote_"
        "from_a_note_goes); a person's comment on a task that becomes a tombstone keeps "
        "the words it quotes (Limits)",
    ),
    Place("credit_ledger", Keeps.NOTHING, _BILLING),
    Place(
        "decision_requests",
        Keeps.LIMIT,
        "the question, context and recommendation an agent writes when it returns a task "
        "to a person, and the person's answer",
    ),
    Place("default_rate_card", Keeps.NOTHING, _BILLING),
    Place(
        "delegated_decision",
        Keeps.LIMIT,
        "the reason an assistant gives, in its own call, for a decision under delegation",
    ),
    Place("device_authorizations", Keeps.NOTHING, _AUTH),
    Place(
        "dispatch_requests",
        Keeps.NOTHING,
        "a dispatch's status and short cause code (dispatch_request.reason)",
    ),
    Place("email_accounts", Keeps.NOTHING, _SETTINGS),
    Place(
        "email_messages",
        Keeps.ERASED,
        "the message a note was made from becomes a tombstone with no content",
        "core/tests/test_note_erasure_writers.py::"
        "test_the_message_a_note_was_made_from_stays_a_tombstone",
    ),
    Place(
        "email_responder_jobs",
        Keeps.ERASED,
        "a reply drafted from what went becomes a tombstone with no draft",
        _MATRIX,
    ),
    Place("email_verification_tokens", Keeps.NOTHING, _AUTH),
    Place(
        "entity_revision",
        Keeps.ERASED,
        "snapshots of notes, tasks and comments: an erased note's go with it "
        "(trg_note_revision_cascade), a host's that photographed a part that went are "
        "deleted, a tombstoned task's and a deleted comment's go",
        _MATRIX,
    ),
    Place(
        "event_outbox",
        Keeps.NOTHING,
        "workspace events: kinds, ids, model ids and a person's reject reason",
    ),
    Place("executors", Keeps.NOTHING, "an executor's name, provider, model and capabilities"),
    Place(
        "garden_graph_snapshot",
        Keeps.LIMIT,
        "ids and graph measures of the notes, recomputed",
    ),
    Place("garden_health_daily", Keeps.NOTHING, "daily counts of the garden"),
    Place("google_calendar_subscriptions", Keeps.NOTHING, _SETTINGS),
    Place("identities", Keeps.NOTHING, "an identity's kind and handle"),
    Place("ingest_connector_tags", Keeps.NOTHING, _SETTINGS),
    Place("ingest_connectors", Keeps.NOTHING, _SETTINGS),
    Place(
        "ingest_items",
        Keeps.ERASED,
        "a connector's reference becomes a tombstone with no fingerprint and no answer",
        "core/tests/test_source_sync.py::test_an_erased_recording_is_not_pulled_again",
    ),
    Place("ingest_oauth_grants", Keeps.NOTHING, _AUTH),
    Place("ingest_oauth_tokens", Keeps.NOTHING, _AUTH),
    Place("invoice_counters", Keeps.NOTHING, _INVOICING),
    Place("invoice_line_altri_dati", Keeps.NOTHING, _INVOICING),
    Place("invoice_lines", Keeps.NOTHING, _INVOICING),
    Place("invoice_notifications", Keeps.NOTHING, _INVOICING),
    Place("invoices", Keeps.NOTHING, _INVOICING),
    Place("issuer_api_keys", Keeps.NOTHING, _AUTH),
    Place("issuer_key_rate_limit", Keeps.NOTHING, _AUTH),
    Place("issuer_profiles", Keeps.NOTHING, _INVOICING),
    Place(
        "kg_edge",
        Keeps.ERASED,
        "facts read in a note of the closure or a host are deleted (kg.erase_by_source, "
        "note_derivation.facts_from)",
        _MATRIX,
    ),
    Place(
        "kg_entity",
        Keeps.ERASED,
        "entities named from such a note go with their last source",
        _MATRIX,
    ),
    Place("kg_note_extraction", Keeps.CASCADE, "a note's extraction digest, with notes"),
    Place(
        "link_proposal",
        Keeps.LIMIT,
        "the built-in proposers keep no text: a mention's quote is read from its part each "
        "time it is shown, so it goes with the part; what an outside proposer sends as its "
        "evidence is its own call's text",
    ),
    Place("link_proposal_exposure", Keeps.NOTHING, "where and to whom a proposal was shown"),
    Place("mcp_connections", Keeps.NOTHING, _SETTINGS),
    Place(
        "memory_blobs",
        Keeps.ERASED,
        "every blob citing a note, part, host, message, task or comment that went, and every "
        "blob written from their lineage (memory.erase_blobs_citing)",
        _MATRIX,
    ),
    Place(
        "note_note_link",
        Keeps.CASCADE,
        "a typed link: its kind and the proposer's evidence reference, an id; with notes",
    ),
    Place("note_part", Keeps.CASCADE, "a note's text, with notes; parts moved out are deleted"),
    Place("note_part_index_pointer", Keeps.CASCADE, "a part blob's digest, with its part"),
    Place("note_part_trash", Keeps.CASCADE, "a binned part's text, with notes"),
    Place("note_task_link", Keeps.CASCADE, "the kind of a link, with notes"),
    Place("note_turns", Keeps.CASCADE, "a conversation note's turns, with notes"),
    Place(
        "notes",
        Keeps.ERASED,
        "the note and every note of its closure are deleted (trash.purge_rows)",
        _MATRIX,
    ),
    Place(
        "notifications",
        Keeps.ERASED,
        "notifications quote a task's title; those of a task that becomes a tombstone go. "
        "None quotes a note",
        f"{_READ_SET}::test_a_coordination_notification_quoting_such_a_task_goes",
    ),
    Place("oauth_authorization_requests", Keeps.NOTHING, _AUTH),
    Place("oauth_clients", Keeps.NOTHING, _AUTH),
    Place("oauth_codes", Keeps.NOTHING, _AUTH),
    Place("org_embedder_provider", Keeps.NOTHING, _SETTINGS),
    Place("org_llm_provider", Keeps.NOTHING, _SETTINGS),
    Place("organizations", Keeps.NOTHING, _SETTINGS),
    Place("password_reset_tokens", Keeps.NOTHING, _AUTH),
    Place("payment_connector_events", Keeps.NOTHING, _BILLING),
    Place("payment_connectors", Keeps.NOTHING, _BILLING),
    Place("payment_customer_links", Keeps.NOTHING, _BILLING),
    Place("payment_object_links", Keeps.NOTHING, _BILLING),
    Place("payment_webhook_deliveries", Keeps.NOTHING, _BILLING),
    Place(
        "person_decisions",
        Keeps.NOTHING,
        "a person's decision on tasks and the reason they typed",
    ),
    Place(
        "precomputed_suggestions",
        Keeps.ERASED,
        "the classifier's cached suggestions for a note, deleted for an erased note",
        _LEAVES,
    ),
    Place("project_profile", Keeps.NOTHING, _SETTINGS),
    Place(
        "proposal_check",
        Keeps.CASCADE,
        "a checker's findings on a proposal note, with that note",
    ),
    Place("push_endpoint_owners", Keeps.NOTHING, _AUTH),
    Place("push_subscriptions", Keeps.NOTHING, _AUTH),
    Place("rate_cards", Keeps.NOTHING, _BILLING),
    Place("received_invoice_notifications", Keeps.NOTHING, _INVOICING),
    Place("received_invoices", Keeps.NOTHING, _INVOICING),
    Place(
        "reference_migration_ledger",
        Keeps.CASCADE,
        "a body before and after the @ migration of references, kept to take the rewrite "
        "back: with its part, task, comment or checklist item; the rows of a task that "
        "becomes a tombstone are deleted",
    ),
    Place("refresh_tokens", Keeps.NOTHING, _AUTH),
    Place(
        "removed_dependencies",
        Keeps.NOTHING,
        "a removed dependency and the reason its remover typed",
    ),
    Place("report_source_tokens", Keeps.NOTHING, _AUTH),
    Place("report_sources", Keeps.NOTHING, _AUTH),
    Place(
        "retrieval_trace",
        Keeps.NOTHING,
        "the ids and ranks a search returned, no text",
    ),
    Place("revoked_tokens", Keeps.NOTHING, _AUTH),
    Place(
        "schedule",
        Keeps.NOTHING,
        "a planned slot: a digest of its inputs and a reason code",
    ),
    Place("sdi_mandates", Keeps.NOTHING, _INVOICING),
    Place("sdi_transmission_counters", Keeps.NOTHING, _INVOICING),
    Place(
        "search_clicks",
        Keeps.LIMIT,
        "the words a person searched and the id of what they opened",
    ),
    Place("session_alert_prefs", Keeps.NOTHING, _SETTINGS),
    Place("session_reset_projects", Keeps.NOTHING, _SETTINGS),
    Place("system_settings", Keeps.NOTHING, _SETTINGS),
    Place(
        "tags",
        Keeps.NOTHING,
        "tag names, created by an explicit call; the classifier suggests existing tags by id",
    ),
    Place(
        "task_checklist_items",
        Keeps.CASCADE,
        "a checklist in a note goes with it; no model writes a checklist item",
    ),
    Place("task_commitments", Keeps.NOTHING, "a repository and a commit sha"),
    Place(
        "task_contract_revisions",
        Keeps.ERASED,
        "the contract frozen from a task that becomes a tombstone is emptied by the database",
        "core/tests/test_verify_ef7d062d_port_attacks.py::"
        "test_the_contract_frozen_from_a_model_written_task_goes_with_its_text",
    ),
    Place(
        "task_dependencies",
        Keeps.NOTHING,
        "a dependency between tasks and the reason its author typed",
    ),
    Place(
        "task_escalations",
        Keeps.LIMIT,
        "the reason code and detail an agent gives when it returns a task to a person",
    ),
    Place(
        "task_handoffs",
        Keeps.ERASED,
        "a handoff's message quotes its task's title; it is emptied for a tombstoned task",
        f"{_READ_SET}::test_what_the_workspace_made_of_such_a_task_goes_with_it",
    ),
    Place(
        "task_index_pointer",
        Keeps.ERASED,
        "a task blob's digest; a tombstoned task is indexed again with no text",
        f"{_READ_SET}::test_a_task_the_assistant_created_from_a_note_becomes_a_tombstone",
    ),
    Place(
        "task_leases",
        Keeps.NOTHING,
        "who holds a task, and the release reason code",
    ),
    Place("task_moves", Keeps.NOTHING, "who moved a task, and the kind of move"),
    Place("task_reminders", Keeps.NOTHING, "a reminder's channels"),
    Place(
        "task_verifications",
        Keeps.LIMIT,
        "what a checker reported on a task: commands, attacks, criteria",
    ),
    Place(
        "tasks",
        Keeps.ERASED,
        "a task a model created or rewrote from what went becomes a tombstone",
        f"{_READ_SET}::test_a_task_the_assistant_created_from_a_note_becomes_a_tombstone",
    ),
    Place(
        "telegram_assistant_jobs",
        Keeps.ERASED,
        "a reply written from what went is deleted",
        _MATRIX,
    ),
    Place(
        "telegram_conversations",
        Keeps.ERASED,
        "the turns that hold a deleted reply go from the conversation",
        f"{_READ_SET}::test_a_later_turn_written_from_an_earlier_reply_goes_too",
    ),
    Place("telegram_link_codes", Keeps.NOTHING, _AUTH),
    Place("telegram_links", Keeps.NOTHING, "a chat's username, bound to a person"),
    Place(
        "time_entries",
        Keeps.NOTHING,
        "time spent and the memo its author typed",
    ),
    Place("usage_record", Keeps.NOTHING, _BILLING),
    Place(
        "user_report_messages",
        Keeps.LIMIT,
        "the messages of a report, written by its reporter and its handler",
    ),
    Place(
        "user_reports",
        Keeps.LIMIT,
        "a report a person or an agent files, and its closed-schema context",
    ),
    Place("users", Keeps.NOTHING, _AUTH),
    Place(
        "webhook_deliveries",
        Keeps.ERASED,
        "the snapshot sent to a receiver carries a note's or a task's title; deliveries "
        "about what went are deleted",
        f"{_READ_SET}::test_what_the_workspace_made_of_such_a_task_goes_with_it",
    ),
    Place("webhook_endpoints", Keeps.NOTHING, _SETTINGS),
    Place("workflow_defs", Keeps.NOTHING, _SETTINGS),
    Place("workflow_states", Keeps.NOTHING, _SETTINGS),
    Place("working_calendars", Keeps.NOTHING, _SETTINGS),
)


_ACTOR = "the id of who acted, an identity; no text"
_SAME_ROW = "an id beside text the row's own entry accounts for"


UNKEYED: tuple[Place, ...] = (
    Place("activity_log.actor_id", Keeps.NOTHING, _ACTOR),
    Place("activity_log.actor_subject_id", Keeps.NOTHING, _ACTOR),
    Place(
        "activity_log.entity_id",
        Keeps.ERASED,
        "names a note, part, task or comment; the rows naming what went lose their diff",
        "core/tests/test_note_erasure_derivatives.py::test_the_log_keeps_no_words_of_an_erased_note",
    ),
    Place("activity_log.worker_id", Keeps.NOTHING, _ACTOR),
    Place(
        "activity_log_erasure_pending.entity_id",
        Keeps.NOTHING,
        "an id one erasure declares, gone at its commit",
    ),
    Place("agent_machines.token_id", Keeps.NOTHING, _ACTOR),
    Place(
        "agent_runs.artifact_note_id",
        Keeps.NOTHING,
        "the id of the note a run wrote, a derived note the erasure deletes; the id stays",
    ),
    Place("agent_sessions.opened_by_token_id", Keeps.NOTHING, _ACTOR),
    Place("agent_workers.opened_by_token_id", Keeps.NOTHING, _ACTOR),
    Place("body_reference.chosen_by", Keeps.NOTHING, _ACTOR),
    Place(
        "body_reference.target_id",
        Keeps.NOTHING,
        "what a citation names; the citing words go with the citing part",
    ),
    Place("capability_tokens.resource_id", Keeps.NOTHING, "the id a capability is scoped to"),
    Place("capability_tokens.worker_id", Keeps.NOTHING, _ACTOR),
    Place("classification_feedback.node_id", Keeps.LIMIT, _SAME_ROW),
    Place(
        "classification_jobs.node_id",
        Keeps.ERASED,
        "the erasure deletes the jobs of the notes that went by this id",
        _LEAVES,
    ),
    Place("credit_ledger.created_by", Keeps.NOTHING, _ACTOR),
    Place("decision_requests.created_by_subject", Keeps.NOTHING, _ACTOR),
    Place("delegated_decision.result_id", Keeps.NOTHING, "the link a decision made, an id"),
    Place("delegated_decision.target_id", Keeps.NOTHING, "the proposal decided, an id"),
    Place("dispatch_requests.decided_by", Keeps.NOTHING, _ACTOR),
    Place("email_account_default_tags.org_id", Keeps.NOTHING, "the workspace"),
    Place("entity_revision.actor_id", Keeps.NOTHING, _ACTOR),
    Place("entity_revision.actor_subject_id", Keeps.NOTHING, _ACTOR),
    Place(
        "entity_revision.entity_id",
        Keeps.ERASED,
        "the revisions of what went are deleted by this id",
        _MATRIX,
    ),
    Place("entity_revision.worker_id", Keeps.NOTHING, _ACTOR),
    Place("event_outbox.actor_id", Keeps.NOTHING, _ACTOR),
    Place("event_outbox.node_id", Keeps.NOTHING, _SAME_ROW),
    Place(
        "generation_source.moved_part_id",
        Keeps.NOTHING,
        "the lineage the erasure reads: it must outlive the part it names",
    ),
    Place(
        "generation_source.part_id",
        Keeps.NOTHING,
        "the lineage the erasure reads: it must outlive the part it names",
    ),
    Place("invoice_counters.issuer_profile_id", Keeps.NOTHING, _INVOICING),
    Place("invoices.client_tag_id", Keeps.NOTHING, _INVOICING),
    Place("link_proposal.decided_by", Keeps.NOTHING, _ACTOR),
    Place("link_proposal_exposure.shown_to", Keeps.NOTHING, _ACTOR),
    Place("link_rejection.rejected_by", Keeps.NOTHING, _ACTOR),
    Place("memory_blobs.cluster_id", Keeps.NOTHING, "a cluster's id"),
    Place("memory_blobs.id", Keeps.NOTHING, "the blob's own id, half of its partitioned key"),
    Place("memory_blobs.project_id", Keeps.NOTHING, "the project of the blob"),
    Place(
        "note_part.merged_from_note_id",
        Keeps.NOTHING,
        "the note a merged part came from, shown to a reader; the lineage is in generation_source",
    ),
    Place(
        "note_part_trash.merged_from_note_id",
        Keeps.NOTHING,
        "the same, for a binned part",
    ),
    Place("note_part_trash.trashed_by", Keeps.NOTHING, _ACTOR),
    Place("oauth_authorization_requests.ingest_connector_id", Keeps.NOTHING, _AUTH),
    Place("payment_customer_links.client_tag_id", Keeps.NOTHING, _BILLING),
    Place(
        "precomputed_suggestions.node_id",
        Keeps.ERASED,
        "the erasure deletes the suggestions of the notes that went by this id",
        _LEAVES,
    ),
    Place("project_profile.workflow_id", Keeps.NOTHING, _SETTINGS),
    Place("refresh_tokens.family_id", Keeps.NOTHING, _AUTH),
    Place("revoked_tokens.revoked_by", Keeps.NOTHING, _ACTOR),
    Place("revoked_tokens.subject_id", Keeps.NOTHING, _AUTH),
    Place("search_clicks.hit_id", Keeps.LIMIT, _SAME_ROW),
    Place(
        "task_handoffs.artifact_note_id",
        Keeps.NOTHING,
        "the id of a handoff's artifact note, a derived note the erasure deletes",
    ),
    Place("task_leases.holder_token_id", Keeps.NOTHING, _ACTOR),
    Place("tasks.external_subscription_id", Keeps.NOTHING, "a calendar subscription's id"),
    Place("usage_record.created_by", Keeps.NOTHING, _ACTOR),
    Place(
        "webhook_deliveries.entity_id",
        Keeps.ERASED,
        "the deliveries about a note or task that went are deleted by this id",
        f"{_READ_SET}::test_what_the_workspace_made_of_such_a_task_goes_with_it",
    ),
    Place(
        "work_handoff_bases.note_revision_id",
        Keeps.NOTHING,
        "the revision a handoff was based on, an id",
    ),
)
