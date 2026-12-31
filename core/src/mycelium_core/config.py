"""Application configuration.

All variables are prefixed ``MYCELIUM_`` (12-factor, see
docs/non-functional-requirements.md). No hardcoded secrets.
"""

from __future__ import annotations

from functools import lru_cache
from typing import Literal

from pydantic import Field, model_validator
from pydantic_settings import BaseSettings, SettingsConfigDict

from mycelium_core.oauth.deployment import validate_public_base_url, validate_trusted_proxies
from mycelium_core.oauth.redirects import validate_scheme_allowlist
from mycelium_core.push_endpoints import DEFAULT_PUSH_SERVICE_HOSTS, normalise_hosts


class Settings(BaseSettings):
    model_config = SettingsConfigDict(
        env_prefix="MYCELIUM_",
        env_file=".env",
        env_file_encoding="utf-8",
        extra="ignore",
    )

    # Database
    database_url: str = Field(
        default="postgresql+asyncpg://mycelium_app:mycelium_app@localhost:5432/mycelium",
        description="Async URL (asyncpg). Runtime role mycelium_app (RLS).",
    )
    database_url_sync: str = Field(
        default="postgresql+psycopg://mycelium:mycelium@localhost:5432/mycelium",
        description="Sync URL (psycopg) for Alembic. Owner role mycelium.",
    )

    # Async engine pooling. Explicit, NOT SQLAlchemy's implicit defaults
    # (pool_size 5 + max_overflow 10), so the footprint on a managed Postgres
    # instance shared with another project is a KNOWN number. See
    # ``mycelium_core.db.get_engine`` for the per-deployment arithmetic.
    #
    # The split matters more than the total. 15 concurrent connections per
    # process is what the implicit defaults already gave us, and it has held
    # in production; what was wrong was the SHAPE: only 5 were persistent, so
    # every burst above 5 paid brand-new TCP+TLS handshakes on the critical
    # path and then threw those connections away. Moving the same ceiling to
    # 10 + 5 makes ten of them persistent, which is the whole point.
    #
    # Do not shrink the total below the structural concurrency of the WORKER
    # process: it runs ~12 sweep loops (dispatch, reminders, webhooks, the
    # search/embedding backfills, ...) whose ticks overlap, and each opens its
    # own session. A ceiling under that turns normal operation into checkout
    # timeouts. The pools grow ON DEMAND, so the theoretical worst case
    # (every process at its ceiling simultaneously) is not the steady state.
    db_pool_size: int = 10
    db_max_overflow: int = 5
    # How long a checkout waits for a free pooled connection before giving up.
    # Short on purpose: piling requests up behind an exhausted pool converts a
    # capacity problem into a latency problem that outlives the burst.
    db_pool_timeout_seconds: float = 10.0
    # Age-based recycling, in seconds. -1 is SQLAlchemy's "never recycle" and
    # is the shipped default ON PURPOSE.
    #
    # A recycle window is evaluated per connection AT CHECKOUT, and a pool's
    # connections tend to be opened together (one burst fills it in one go),
    # so their ages are correlated. After an idle gap longer than the window,
    # the next burst of N concurrent checkouts finds N expired connections and
    # re-opens all N AT ONCE: synchronized, not staggered. Under sparse
    # traffic that is a connect storm on a schedule -- and it throws away
    # connections that were perfectly alive.
    #
    # What actually covers a socket killed while idle (a NAT/conntrack idle
    # timeout, a server-side disconnect) is ``pool_pre_ping``, which is always
    # on: it tests each connection as it is handed out and replaces only the
    # ones that are really dead, one checkout at a time. ``pool_use_lifo``
    # then concentrates reuse on a small hot set, so the cold tail is rarely
    # touched at all.
    #
    # Set this only against a server or pooler that enforces a hard connection
    # lifetime, and mind the semantics: SQLAlchemy gates on ``_recycle > -1``,
    # so 0 recycles on essentially every checkout -- it does not mean "off".
    db_pool_recycle_seconds: int = -1
    # Per-attempt cap on the connection handshake itself (asyncpg's own
    # ``timeout``, whose default is 60 s). Without it an unreachable DB would
    # let one request hang for attempts x 60 s. A handshake to a managed
    # Postgres in the same region is milliseconds, so 5 s leaves two to three
    # orders of magnitude of headroom; the product
    # ``db_connect_max_attempts * db_connect_timeout_seconds`` (15 s) is the
    # ceiling on how long a request can sit at the connect boundary before it
    # fails, plus the negligible backoff sum below.
    db_connect_timeout_seconds: float = 5.0
    # Bounded retry around connection CREATION (see ``db._connect_with_retry``).
    # SQLAlchemy retries nothing there: a socket reset during the handshake
    # propagates straight out as a 500 on a request that never ran a query.
    # This absorbs a SINGLE-EVENT failure (one dropped handshake, a server a
    # moment away from accepting again); it is not a circuit breaker and does
    # not survive a server that refuses connections, which exhausts every
    # attempt (worst case the 15 s above) and surfaces the driver error.
    # Attempts are total (1 = no retry) and the backoff is full-jitter
    # exponential off this base, so N coroutines that failed together do not
    # re-storm together.
    db_connect_max_attempts: int = 3
    db_connect_retry_base_seconds: float = 0.1

    # Redis
    redis_url: str = "redis://localhost:6379/0"

    # Auth / JWT. No default for the secret: it must be provided via
    # MYCELIUM_JWT_SECRET (fail-closed). In dev it comes from .env.
    # >=32 bytes: RFC 7518 requirement for HMAC-SHA256.
    jwt_secret: str = Field(min_length=32, description="JWT signing secret.")
    jwt_alg: str = "HS256"
    jwt_ttl_seconds: int = 3600
    # Refresh-token TTL (default 90d). Rotated on every /auth/refresh,
    # so a session that's actively used renews indefinitely; only an
    # idle gap beyond this kicks the user back to /login.
    refresh_token_ttl_seconds: int = 90 * 24 * 3600
    # A session unlocked from a terminal (docs/adr/0084) ends this long
    # after the unlock, however it is used: a copy of the CLI's file is worth
    # no more than what is left of it. Neither its refresh rows nor its
    # access tokens outlive it.
    terminal_session_max_seconds: int = 12 * 3600

    # App-level envelope for opaque secrets (OAuth tokens, IMAP
    # passwords; ADR-0006). Fernet key = urlsafe-b64 of 32 bytes (44
    # chars). No default: fail-closed, provided via MYCELIUM_SECRET_KEY.
    secret_key: str = Field(
        min_length=44,
        description="Fernet key for the opaque-secret envelope.",
    )

    # Dedicated pepper for the issuer-API-key keyed hash
    # (HMAC-SHA256(pepper, raw)); key-separated from ``secret_key`` so the two
    # blast radii are independent. No default: fail-closed, provided via
    # MYCELIUM_ISSUER_KEY_PEPPER. A DB-only dump is inert without it. Rotation
    # requires the dual-pepper window below plus a re-mint of every key (no raw
    # is stored); see docs/runbooks/issuer-key-pepper.md. Treat it as
    # long-lived secret-manager material.
    issuer_key_pepper: str = Field(
        min_length=32,
        description="Dedicated pepper for the issuer-API-key keyed hash.",
    )
    # Pepper-rotation window (task d3dd69c3): when set, ``authenticate`` also
    # probes the hash computed with the PREVIOUS pepper (second probe, only on
    # a current-pepper miss), so existing keys keep working while each one is
    # re-minted under the new pepper. Unset it once every key is re-minted.
    # A previous-pepper match emits a security event (rotation progress /
    # compromise telemetry). See docs/runbooks/issuer-key-pepper.md.
    issuer_key_pepper_previous: str | None = Field(
        default=None,
        min_length=32,
        description="Previous issuer-key pepper, valid during a rotation window.",
    )
    # A key silent for this many days that suddenly authenticates emits the
    # ``issuer_key.dormant_key_used`` security event (stolen-credential signal).
    issuer_key_dormant_days: int = 30
    # Trusted reverse-proxy hops (CIDR) in front of the backend, for the
    # issuer-key IP-allowlist SOURCE resolution (task d3dd69c3). The real
    # client is the rightmost X-Forwarded-For entry that is NOT one of these.
    # EMPTY (default) means the forwarding chain is not trusted, so a key that
    # HAS an allowlist fails CLOSED behind a proxy (the source is
    # unattributable) -- the allowlist is a security control only once this is
    # configured to the actual infra proxies AND the pod is reachable only via
    # them (NetworkPolicy). See docs/runbooks/issuer-key-pepper.md. Set as
    # JSON, e.g. MYCELIUM_ISSUER_KEY_TRUSTED_PROXIES='["10.0.0.0/8"]'.
    issuer_key_trusted_proxies: list[str] = Field(default_factory=list)
    # Rotation grace: how long the PREVIOUS issuer-key secret keeps
    # authenticating after a rotate(). Default 0 = hard rotation; a per-call
    # value is clamped to the ceiling (compromise -> grace 0 / revoke).
    issuer_key_rotation_grace_seconds: int = 0
    issuer_key_rotation_grace_max_seconds: int = 3600
    # Max (and default) issuer-key lifetime. No never-expiring key.
    issuer_key_max_lifetime_seconds: int = 365 * 24 * 3600
    # Inbound connector keys (docs/adr/0086): same lifetime and rotation
    # shape as issuer keys, set separately because the two are rotated by
    # different people for different reasons.
    ingest_key_max_lifetime_seconds: int = 365 * 24 * 3600
    ingest_key_rotation_grace_seconds: int = 0
    ingest_key_rotation_grace_max_seconds: int = 7 * 24 * 3600
    # Per-key rate limiter (shared Postgres fixed-window counter): the window and
    # the per-window budget per endpoint class. Irreversible/expensive verbs
    # (transmit, credit-note) get a strict budget; reads a looser one.
    issuer_key_rate_window_seconds: int = 60
    issuer_key_rate_limit_read: int = 300
    issuer_key_rate_limit_write: int = 60
    issuer_key_rate_limit_transmit: int = 30
    # Max drafts per POST /api/v1/invoices/batch (compose-only bulk). Bounds the
    # per-request work; the rate limit charges one "write" per element.
    issuer_batch_max_items: int = 200

    # Possession of a task by a worker (migration 0017). A fourth lease
    # in a codebase that already has three, and the bound it needs is
    # unlike theirs: those bound a machine's own in-flight call, this one
    # bounds how long an agent session may hold work before it is assumed
    # dead. The default is deliberately generous -- reclaiming a live
    # agent's task costs two workers colliding on it, while leaving a dead
    # agent's task held costs only the wait -- and it is a guess, because
    # nobody has measured how long a task takes on this workspace. It is
    # the first number to revisit once the sweep has run for a week and
    # ``release_reason='expired'`` can be counted against what the sweep
    # actually interrupted.
    # An agent credential must hold a task to move it (ADR-0063 left this
    # voluntary, which measured 2 holders across 25 tasks in a working
    # state on 2026-09-18). It is a switch and not a constant because it
    # can stop every agent session at once: turning it off is the
    # rollback that does not need a release.
    task_lease_required_for_agents: bool = True
    task_lease_ttl_seconds: int = 3600
    # What the context a take returns may cost, in tokens estimated from its
    # text (``services.task_context``). A guess with its bounds written down:
    # on 2026-12-19 the description of the task that asked for it was about
    # 2,900 tokens and its last send-back, where there is one, a comment of
    # the same order, so 8000 holds both with a handoff; and the clients that
    # cap a tool's answer do it well above. The monthly measurement named in
    # docs/adr/0126 is what should move it.
    task_context_budget_tokens: int = Field(default=8000, ge=500)
    # What the context a session starts with may cost, in the same tokens
    # (``services.startup_context``). Set by the narrowest reader: Claude Code
    # keeps the first 10,000 characters of what a SessionStart hook injects.
    # An estimated token is 2.87 bytes of JSON, and a character is at least
    # one byte, so 3000 tokens are at most 8,610 characters, which leaves room
    # for the text that carries the session's join key (about 700). A test
    # holds the two together. The other hosts' limits are not measured.
    startup_context_budget_tokens: int = Field(default=3000, ge=1500)
    # How long a live holder may go without writing on its task before the
    # lease is shown as idle (``TaskLease.idle_since``). Since migration 0098
    # a lease lives as long as its worker, so this replaces what the deadline
    # used to say about a worker that stopped working; it equals the TTL so
    # the sign appears when the lease would have lapsed before 0098.
    task_lease_idle_seconds: int = 3600
    # The clamp exists so a caller cannot ask for a lease that outlives
    # the sweep's usefulness, in either direction: one second would make
    # every acquire a race, and a week would make the backstop a
    # formality.
    task_lease_min_ttl_seconds: int = 60
    task_lease_max_ttl_seconds: int = 86400
    # How often the reclaim sweep looks, and how many it takes per pass.
    # Frequent and small: a pass that reclaims hundreds is a symptom, not
    # a workload.
    task_lease_sweep_interval_seconds: int = 60
    task_lease_sweep_batch: int = 200
    # How often the worker looks for decisions past a deadline and sessions
    # waiting for their person (``decision_deadlines``, task 1aa26d26). The
    # shortest wait it serves is a minute (a blocked session, or the host's
    # idle signal); every 20 s tells the person within 80 s of the prompt.
    decision_deadline_sweep_interval_seconds: int = 20
    # How long a working session (``agent_workers``) may go unseen, holding
    # nothing, before the sweep closes it. A session that is killed never
    # calls ``worker_close``, and before this the panel counted every one
    # of them as working forever (157 open on 2026-11-17, one alive).
    # Several times the default lease TTL, so a session between two tasks
    # is not closed under itself; a guess, like the TTL, and the cost of
    # guessing short is small: a quiet session that comes back is refused
    # once and opens a new worker, having held nothing to lose.
    agent_worker_idle_close_seconds: int = 6 * 3600

    # A session nothing has been heard from (docs/adr/0078) and with no open
    # worker. Long on purpose: a session waiting for its person sends
    # nothing, and the machine's own reconcile is what closes the dead ones
    # the next time anything runs there. This bound is for the machine that
    # never comes back, and three days covers a long weekend away from a
    # session left waiting.
    agent_session_idle_close_seconds: int = 3 * 24 * 3600

    # Two-phase transmit (ADR-0046). The dispatch wall time is bounded
    # explicitly (httpx's 30 s timeout is PER PHASE -- connect/write/read --
    # so it does not bound the total); the lease must comfortably exceed
    # that bound so an expired lease provably implies no in-flight dispatch.
    # After expiry a crashed/unsettled dispatch becomes retryable (the retry
    # re-sends the SAME NomeFile; SdI dedupes by file name).
    sdi_dispatch_timeout_seconds: int = 120
    sdi_dispatch_lease_seconds: int = 300

    # Signed outbound webhooks: invoice state changes (task 2c23e955,
    # ADR-0047) and workspace task and note events (ADR-0090). One switch for
    # both, because they share the outbox and the drain. Fail-closed: OFF by
    # default, so an unconfigured deploy never emits or delivers. Enabling
    # requires a worker restart (the delivery loop is registered at startup);
    # events during a disabled window are dropped, not back-filled. The signing
    # secret and the destination URL are Fernet-enveloped by ``secret_key``
    # (no new secret). See docs/runbooks + ADR-0047.
    webhooks_enabled: bool = False
    # Per-POST httpx timeout (scalar, all phases); the delivery is also wrapped
    # in an outer asyncio.timeout so an unresponsive receiver cannot hold the
    # worker. The lease MUST exceed both, so a crashed in-flight POST is
    # reclaimed only once it provably cannot still be running.
    webhook_delivery_timeout_seconds: int = 10
    webhook_delivery_lease_seconds: int = 120
    webhook_max_attempts: int = 12
    webhook_backoff_base_seconds: int = 30
    webhook_backoff_cap_seconds: int = 3600
    webhook_poll_interval_seconds: int = 15
    # Retention: a delivered/dead delivery row is purged after this (its
    # payload_snapshot carries cessionario data; the invoice itself is the
    # durable fiscal record).
    webhook_delivery_retention_days: int = 90
    # Retention of what the assistant and the email responder wrote and was
    # deleted: a rejected draft's text, a reply and a conversation of a chat
    # no longer bound (docs/adr/0106). Valid content has no time limit.
    deleted_output_retention_days: int = 90
    # The releases of a person's methods (task b2b4f38b): how long one that
    # was active is kept after another took its place, how long one nobody
    # activated, the bytes a person may lay down in a day, once each is
    # stored, and how long the credential of a machine lives. The database
    # holds a floor under the first two (``method_releases_expire``). The
    # day's bytes are 21 releases like the largest measured on 25 December
    # 2026 (3.9 MB), all of files never stored before; 14 were made that day,
    # sharing most of theirs.
    method_release_retention_days: int = 90
    method_release_unused_days: int = 30
    method_release_daily_bytes: int = 64 * 1024 * 1024
    method_machine_ttl_days: int = 90
    # Public kit bootstrap metadata returned by ``agent_setup(host)`` (task 974510c4).
    kit_release_repo: str = "angleto/homebrew-mycelium"
    kit_artifact_url: str | None = None
    kit_artifact_sha256: str | None = None
    kit_adapters_artifact_url: str | None = None
    kit_adapters_artifact_sha256: str | None = None
    # Server-side schema-4 methods context budget and duplicate detection (task 7d00549c).
    methods_startup_ceiling_chars: int = 16000
    methods_event_ceiling_chars: int = 24000
    methods_max_selector_combinations: int = 1024
    methods_server_startup_text: str = ""

    # Inbound payment connectors: provider events -> FatturaPA (ADR-0051).
    # Fail-closed like the outbound side: OFF by default, so an unconfigured
    # deploy neither accepts a provider webhook nor runs the processing loop.
    # Enabling requires a worker restart (the loop is registered at startup).
    # No new secret: the signing-secret envelope is keyed by ``secret_key`` and
    # the optional ingress API key is peppered with ``issuer_key_pepper``.
    # ON by default, unlike its outbound sibling ``webhooks_enabled``. The
    # fail-closed guarantee this subsystem needs does not live here: a connector
    # is created ``enabled = false``, it cannot exist without the provider's own
    # signing secret, and what it may do is decided per issuer profile by
    # ``invoice_mode`` / ``credit_note_mode``. A fleet-wide switch on top of
    # those adds no safety -- nothing can be emitted without a connector row
    # somebody deliberately created and armed -- while costing a worker restart
    # to flip and making a correctly-configured connector silently inert.
    # Turning it OFF remains the kill switch: the ingress 404s and the worker
    # loop is not registered.
    payment_connectors_enabled: bool = True
    # Origin the connector's public webhook URL is advertised under, so the
    # operator can copy it straight into the provider's dashboard. Falls back to
    # frontend_base_url (SPA and API share a host in the OSS deploy); production
    # overrides it with the API origin.
    payment_connector_base_url: str = ""
    # Replay window on the signed timestamp bound into the MAC. 300 s is
    # Stripe's own default and is applied symmetrically (a far-future timestamp
    # is refused too, or a captured request would replay forever).
    payment_connector_tolerance_seconds: int = 300
    # Hard cap on an accepted body. The MAC is computed over the raw bytes, so
    # this bounds the work an unauthenticated caller can force before the
    # signature is even checked.
    payment_connector_max_body_bytes: int = 1_048_576
    payment_connector_poll_interval_seconds: int = 10

    # --- routing of inbound connectors (docs/adr/0107) ---
    # How often the worker decides the queued notes of connectors that route
    # by content: the wait between a delivery and its move.
    ingest_routing_poll_interval_seconds: int = 30
    # Items decided per pass, across workspaces. Each costs one vector query
    # over the workspace's indexed notes; the rest wait for the next pass.
    ingest_routing_batch: int = 20

    # --- pull connectors (docs/adr/0097) ---
    # How often the worker looks for a pull connector that is due or that a
    # person asked to sync now: the wait a "Sync now" can have.
    source_sync_poll_interval_seconds: int = 20
    # The lease a sync run holds on its connector, renewed after each
    # recording. Longer than one recording can take (a 512 MiB audio download
    # is the long pole), so a live run never loses it between renewals.
    source_sync_lease_seconds: int = 900
    # Recordings written per run. The rest wait for the next run: a backlog
    # of a year of recordings does not hold one run, one connection and one
    # lease for hours.
    source_sync_max_items_per_run: int = 25
    # How far before the cursor a run reads again, because a source's listing
    # is not a change feed: a recording can appear late (a device that syncs
    # the next day) under an older start time.
    source_sync_overlap_days: int = 3
    # How long a recording still missing a section (transcript, summary) is
    # read again. A guess (design note 89986f80, open point 6): long enough
    # for a person to transcribe by hand when the plan's minutes ran out.
    source_sync_recheck_days: int = 7
    # Deadline of one call to a source (a tool call, a download chunk).
    source_sync_call_timeout_seconds: float = 60.0
    # MUST exceed sdi_dispatch_timeout_seconds + sdi_dispatch_lease_seconds:
    # an event whose lease expires is re-claimed, and re-claiming one whose SdI
    # dispatch could still be in flight is exactly the double-filing this
    # subsystem exists to avoid.
    payment_connector_lease_seconds: int = 600
    payment_connector_max_attempts: int = 10
    payment_connector_backoff_base_seconds: int = 15
    payment_connector_backoff_cap_seconds: int = 3600
    payment_connector_batch: int = 20
    # How long a rotated signing secret / ingress key keeps working, so a
    # rotation never drops a redelivery of an event signed with the old one.
    #: Refusals per connector per window before the ingress stops appending to
    #: the delivery ledger. The refusal itself never changes shape -- the caller
    #: still gets a 401 and learns nothing about a limit. Counts REFUSALS only, so a
    #: correctly signed burst is never throttled -- whoever can sign is the
    #: provider. Generous against real traffic (a busy merchant's webhook feed
    #: is a few events per second at most) and still a hard bound on what an
    #: unauthenticated caller who learned the URL can make us write.
    payment_connector_refusal_budget: int = 120
    payment_connector_refusal_window_seconds: int = 60
    payment_connector_secret_grace_hours: int = 24
    # Retention for terminal event rows. Long by default: these are the
    # provenance of fiscal documents, and the invoice outlives any sweep.
    # ``needs_attention`` and ``dead`` rows are never swept.
    payment_connector_event_retention_days: int = 730

    # Max size of a single note/task attachment. Stored as BYTEA in the
    # DB (no object store; co-tenant deploy), so the cap is deliberately
    # conservative. This is the DEFAULT when a workspace has not set its
    # own (admin-tunable) override in the settings bag; enforced
    # server-side in the attachments service before the bytes are
    # persisted. Override via MYCELIUM_ATTACHMENT_MAX_BYTES.
    attachment_max_bytes: int = 10 * 1024 * 1024
    # Hard ceiling for the per-workspace, admin-tunable buffered cap
    # above. The buffered path reads the WHOLE file into memory before it
    # is persisted, so the admin knob must not be unbounded (an oversize
    # value would OOM the worker). Ops sets the absolute max here; an
    # admin then tunes the live cap within [1, this] from the settings
    # page. Override via MYCELIUM_ATTACHMENT_MAX_BYTES_CEILING.
    attachment_max_bytes_ceiling: int = 100 * 1024 * 1024
    # Larger cap for the STREAMING upload path (the backend pipes the body
    # to S3 in chunks, never buffering the whole file nor exposing S3):
    # medical files (DICOM/MRI) can be hundreds of MB. Enforced
    # incrementally so an oversize body is aborted mid-stream. Override via
    # MYCELIUM_ATTACHMENT_STREAM_MAX_BYTES.
    attachment_stream_max_bytes: int = 512 * 1024 * 1024

    # What one person may store in the workspace that handles reports, per
    # rolling day: the text of their reports and messages and the files they
    # attach (docs/adr/0130). The cost a report imposes on that workspace is
    # its bytes, so the limit is stated in bytes and each item is charged its
    # own size; a count of reports would charge a one-line report and a
    # screenshot the same. 20 MiB is two full-size screenshots a day and
    # thousands of text reports. Override via MYCELIUM_USER_REPORT_BYTES_PER_DAY.
    user_report_bytes_per_day: int = 20 * 1024 * 1024
    # The same bound for a paired installation, over everything its people
    # file through it in a rolling day (docs/adr/0130 decision 21): text
    # only, since files do not travel on the signed channel. 50 MiB is some
    # five thousand full-length reports a day from one installation, far
    # above any use, and bounds what one compromised installation can make
    # this database store. Override via MYCELIUM_REPORT_SOURCE_BYTES_PER_DAY.
    report_source_bytes_per_day: int = 50 * 1024 * 1024

    # Cap on the stored byte size of a note part / note body /
    # task.description (task 4ac39ecf). Every writer is under it:
    # the incremental helpers check the body they would PRODUCE, the
    # whole-body writers (create/update of a part, a note or a task
    # description) check the body they are handed, and the patch applier
    # checks its result. One predicate,
    # ``text_patch.assert_body_within_cap``, so they cannot disagree.
    # Override via MYCELIUM_NOTE_BODY_MAX_BYTES.
    #
    # This comment used to say the whole-body writers were deliberately
    # NOT gated ("they replace, not extend"). They were not gated, and it
    # was not deliberate: four surfaces wrote an over-cap body and
    # succeeded, including the first chunk of ``append_note_part``, the
    # tool that exists to stay under this very ceiling.
    #
    # Two writers stay exempt, by name and for a reason:
    # ``notes.transcribe`` writes the result of work already done and
    # already billed, so refusing there wastes it instead of preventing
    # it; and ``_collapse_parts_to_body`` restores a pre-parts snapshot,
    # where a refusal would make a legitimate revision unrecoverable.
    note_body_max_bytes: int = 1 * 1024 * 1024

    # Above this many CHARACTERS in a body sent as a tool ARGUMENT, the
    # agent surface adds a non-fatal hint naming the token-free path.
    # Characters and not bytes, because what it bounds is a model's
    # output, which is billed in tokens and counted in characters.
    #
    # The number is not invented: it is the chunk size ``append_note_part``
    # already recommends. Below one chunk, streaming buys nothing
    # structural; from there up the body is in the class that path was
    # built for.
    #
    # A hint and never a refusal, for three reasons that are properties of
    # the surface and not preferences. It cannot save the call it fires
    # on: the argument bytes were emitted as output before the server saw
    # them. For content generated in context, the economical path still
    # has to write those same bytes to a file first, so refusing charges
    # twice. And a per-argument threshold is walked around at identical
    # token cost by splitting the body into chunks.
    # Override via MYCELIUM_TOOL_ARG_BODY_HINT_CHARS.
    tool_arg_body_hint_chars: int = 32 * 1024

    # Anti-runaway ceilings on the write events an autonomous AGENT actor
    # may emit (ADR-0036). Generous enough not to throttle a legitimate
    # agent, low enough to stop a runaway loop. Humans and system batch
    # jobs are not capped here: the latter are governed by the autonomous
    # budget, which counts credits rather than events.
    #
    # Here rather than as constants in the service because a ceiling that
    # can only be changed by editing code is one nobody tunes; and here
    # rather than per-executor because that override was unreachable by
    # construction and would have capped the wrong actor (task e0738a4f).
    # Zero disables a window.
    agent_event_quota_per_min: int = 120
    agent_event_quota_per_day: int = 20_000

    # Cap on a POSTed unified-diff patch body (services/text_patch.py).
    # A full-replace diff carries both the old and the new body, so it can
    # legitimately exceed note_body_max_bytes; ~2x + headroom. The applier
    # ALSO caps the resulting body at note_body_max_bytes, so this only
    # bounds the transport size of the diff itself. Override via
    # MYCELIUM_NOTE_PATCH_MAX_BYTES.
    note_patch_max_bytes: int = 2 * 1024 * 1024 + 64 * 1024

    # Pluggable attachment storage backend (mirrors the LLM/embedder
    # seam). "pg" (default) keeps today's behaviour exactly: bytes live
    # in the attachments.data BYTEA column, atomic with the row, no
    # external dependency. "s3" offloads the bytes to an S3-compatible
    # object store (Scaleway Object Storage) and keeps only metadata +
    # a storage_key in the DB. Selected via MYCELIUM_ATTACHMENT_STORE.
    attachment_store: Literal["pg", "s3"] = "pg"
    # S3 (Scaleway is S3-compatible) target. Only consulted/required when
    # attachment_store == "s3" (a model validator fails closed below so a
    # half-configured prod is rejected at startup; "pg" needs none).
    attachment_s3_endpoint_url: str = ""
    attachment_s3_region: str = ""
    attachment_s3_bucket: str = ""
    attachment_s3_access_key_id: str = ""
    attachment_s3_secret_access_key: str = ""
    # Optional key namespace inside the bucket (e.g. "mycelium/attachments").
    attachment_s3_prefix: str = ""

    # Public self-service signup. Default True so OSS self-hosters and
    # the existing test-suite are unaffected; set MYCELIUM_ALLOW_SIGNUP=false
    # for a single-user prod (the admin is provisioned out-of-band by
    # `python -m mycelium_core.bootstrap_admin`, which calls the service
    # layer, not the gated HTTP endpoint). An open signup is bounded per
    # origin by ``auth_throttle_account_per_origin``.
    allow_signup: bool = True

    # System (transactional) mailer transport (W1b; ADR-0024). Pluggable
    # like attachment_store: empty host (default) = the LogMailer, so
    # OSS self-host + dev + the whole test-suite are unaffected (the
    # verification/reset link is in the body and is logged). Setting
    # MYCELIUM_SMTP_HOST (+ MYCELIUM_SMTP_FROM) switches to the real SmtpMailer
    # (stdlib smtplib over STARTTLS for Scaleway TEM, port 587). The
    # username/password are secret (k8s mycelium-smtp Secret) and may be
    # legitimately empty for an unauthenticated relay, so they are NOT
    # required; only host+from gate the SMTP transport (validated
    # fail-closed below, same spirit as attachment_store='s3').
    smtp_host: str = ""
    smtp_port: int = 587
    smtp_username: str = ""
    smtp_password: str = ""
    smtp_from: str = ""
    smtp_starttls: bool = True
    # A PEM file with the authority of a relay whose certificate no public
    # authority signed. Named, it is the only one trusted for the relay. Empty:
    # the system's authorities. Nothing here turns verification off.
    smtp_ca_file: str = ""
    # Socket timeout of every SMTP operation (connect, STARTTLS, login, send).
    # Without one smtplib waits on the kernel: on 15 December 2026 a connect
    # from the production worker to a relay port dropped on egress took 136 s
    # to fail, inside a database transaction (task ed06b8ef). A reachable
    # relay answered the connect in under 0.1 s.
    smtp_timeout_seconds: float = 20.0

    # Declares that this deploy runs on the machine of the person who uses it.
    # A person's mail account may then name a server on the loopback (Proton
    # Bridge); private and link-local addresses stay refused, as everywhere.
    # Off by default: on a shared server the loopback is the server's own.
    local_deploy: bool = False

    # Auth hardening (W1b, ported from bitvision_phoenix; ADR-0024).
    require_email_verification: bool = False
    email_verification_ttl_seconds: int = 86400
    password_reset_ttl_minutes: int = 30
    # TOTP MFA.
    mfa_issuer: str = "Mycelium"
    require_mfa_for_admin: bool = False
    # Failed logins per claimed identity (task 199d282a, docs/adr/0128,
    # ``services/auth_throttle``). Counted per address typed, whether or not
    # an account has it, and per trusted device apart. The first
    # ``free_failures`` cost nothing; each one after sets a wait before the
    # next attempt of base x 2^(failures - free), at most ``delay_max``; at
    # ``failure_limit`` an unrecognised client is refused until the address
    # signs in from a trusted device or its password is reset. NIST SP
    # 800-63B 5.2.2 bounds consecutive failures on an account at 100; the
    # schedule reaches 100 in about a day of an attacker's patience, and the
    # count is forgotten ``failure_memory`` after the last failure.
    auth_login_free_failures: int = Field(default=5, gt=0)
    auth_login_delay_base_seconds: int = Field(default=30, gt=0)
    auth_login_delay_max_seconds: int = Field(default=900, gt=0)
    auth_login_failure_limit: int = Field(default=100, gt=0)
    auth_login_failure_memory_seconds: int = Field(default=30 * 24 * 3600, gt=0)
    # Origin throttle on the unauthenticated /auth routes (task 00e6eb46,
    # ``services/auth_throttle``). One fixed window, a budget per route class
    # and per network origin. Each budget counts requests, admitted because
    # every request of a class costs the same: one account row (account),
    # one outbound mail (mail), one password hash check (password), one
    # token lookup (token). Sized for a household or office behind one
    # address: a person signs up once, asks for a mail a handful of times,
    # logs in a few times an hour; an agent fleet on one address refreshes
    # far below the token budget at a 12 h access TTL.
    auth_throttle_window_seconds: int = Field(default=3600, gt=0)
    auth_throttle_account_per_origin: int = Field(default=10, gt=0)
    auth_throttle_mail_per_origin: int = Field(default=20, gt=0)
    auth_throttle_password_per_origin: int = Field(default=60, gt=0)
    auth_throttle_token_per_origin: int = Field(default=300, gt=0)
    # The report intake of another installation (docs/adr/0130 decision 21).
    # Pairing is a person typing one code: 20 an hour per origin is far above
    # it, and a guess at a 40-bit code needs some 10^12 tries. Signed calls
    # are an installation polling its feed every few minutes and filing as
    # people write: 1200 an hour is far above it, and each is refused after
    # one header read when its signature fails. Every wrong pairing code
    # counts against one budget across all origins; past it every pending
    # code is voided, so a code meets at most that many guesses an hour.
    auth_throttle_report_pair_per_origin: int = Field(default=20, gt=0)
    auth_throttle_report_signed_per_origin: int = Field(default=1200, gt=0)
    report_pairing_failures_per_hour: int = Field(default=30, gt=0)
    # Auth mails one address may be asked for per window (a signup's
    # verification and its resend, password reset), known or not. Past it the
    # request is refused, which tells the owner that no mail is coming.
    auth_throttle_mail_per_recipient: int = Field(default=5, gt=0)
    # Base URL the verification/reset links point at (the SPA).
    frontend_base_url: str = "http://localhost:5173"
    # The externally visible origin of this deployment as an OAuth issuer
    # and MCP resource ("https://mycelium.example"). Empty means "derive it
    # from the request": X-Forwarded-Proto / X-Forwarded-Host, then Host.
    # Set it where the proxy chain does not forward those faithfully, since
    # every URL the OAuth metadata, the consent redirect and the MCP 401
    # challenge publish is built from it (``mycelium_core.public_origin``).
    public_base_url: str = ""

    # OAuth client strategies (ADR-0069, ``mycelium_core.oauth``). Each way of
    # identifying an MCP host can be switched off on its own; a strategy that
    # is off is absent from the discovery document AND refuses its client ids.
    # The AI-assistant UUID + secret pair (the original connector flow).
    oauth_assistant_secret_clients_enabled: bool = True
    # Public clients registered in ``oauth_clients``, by hand or dynamically.
    oauth_registered_clients_enabled: bool = True
    # The open RFC 7591 endpoint that writes them. Off leaves hand-registered
    # clients working and removes ``registration_endpoint`` from the metadata.
    oauth_dynamic_registration_enabled: bool = True
    # Client ID Metadata Documents: an https URL as client id, fetched with the
    # defences in ``mycelium_core.oauth.cimd``. The only strategy that makes
    # outbound requests, which is the reason to be able to turn it off.
    oauth_client_metadata_documents_enabled: bool = True
    # Dynamic registration and client metadata documents run only when
    # MYCELIUM_PUBLIC_BASE_URL and MYCELIUM_ISSUER_KEY_TRUSTED_PROXIES are both
    # set, in any environment (``mycelium_core.oauth.production``). This is the
    # one way to run them without: for a dev stack or a test suite with no
    # proxy chain, where callers' origins cannot be attributed and the issuer
    # follows the request's Host. Honoured only when MYCELIUM_ENV is dev, test
    # or local; ignored, with an error at startup, anywhere else.
    oauth_unattributed_origins_ok: bool = False
    # Private-use redirect URI schemes for native apps (RFC 8252 §7.1), e.g.
    # '["cursor","vscode"]'. Empty by default: allowing a scheme trusts
    # whichever app claims it on the device. javascript/data/file/about/blob/
    # vbscript/http/https are refused here at startup.
    oauth_private_use_redirect_schemes: list[str] = Field(default_factory=list)

    # CORS. Comma-separated allowed origins for the browser SPA when it
    # is served from a different origin than the API (production splits
    # mycelium.xeno.garden → SPA and api.mycelium.xeno.garden → API). Empty disables
    # the middleware (same-origin dev/proxy needs no CORS).
    cors_origins: str = "http://localhost:5173"

    # Google OAuth 2.0 (Gmail + Google Calendar; epic #125 P1). All
    # empty by default so OSS self-hosters / dev / the test-suite are
    # unaffected; ``google_configured`` is True iff all three are set
    # and the router refuses to start an OAuth flow otherwise (same
    # fail-closed spirit as smtp_configured). The redirect URI must
    # match the one registered in the Google Cloud console exactly; it
    # points at our public callback (``/oauth/google/callback``).
    google_client_id: str = ""
    google_client_secret: str = ""
    google_redirect_uri: str = ""
    # Tick interval for the periodic Google Calendar sync worker (epic
    # #125 P1). Modest by default (do not hammer Google's API);
    # per-subscription and exception-isolated, like the dispatch loop.
    google_calendar_sync_interval_seconds: int = 300

    # Tick interval + per-account fetch cap for the periodic email
    # connector sync worker (docs/adr/0023, FR-7). NOT gated on
    # ``google_configured``: a workspace may hold only IMAP/Proton
    # accounts; Gmail accounts fail per-account when OAuth is absent.
    # Modest by default (do not hammer the IMAP/Gmail endpoints);
    # per-account exception-isolated. MYCELIUM_EMAIL_SYNC_INTERVAL_SECONDS /
    # MYCELIUM_EMAIL_SYNC_FETCH_LIMIT.
    email_sync_interval_seconds: int = 300
    email_sync_fetch_limit: int = 50

    # Autonomous email responder (WS-4). When enabled, the periodic worker
    # drafts a reply for each new non-bulk message on an account that has
    # opted in (per-account ``auto_draft_replies``). The draft is WITHHELD:
    # it is stored on an ``email_responder_jobs`` row in state ``drafted``
    # and only SENT when a human approves it (the responder NEVER auto-sends
    # -- email is outward-facing/irreversible). Each draft is one metered LLM
    # call through the per-org provider seam (``resolve_llm``), debited in
    # credits like the rest of the fleet; in a workspace with no provider
    # the job ends ``failed`` with the reason and no draft. OFF by default:
    # with no caller enabled no job is ever enqueued and behaviour is
    # unchanged.
    # MYCELIUM_EMAIL_RESPONDER_ENABLED / MYCELIUM_EMAIL_RESPONDER_LOOP_INTERVAL_SECONDS.
    email_responder_enabled: bool = False
    email_responder_loop_interval_seconds: int = 60

    # Closed-loop dispatch worker (docs/adr/0025 P5). The periodic tick
    # interval, in seconds. Modest by default (do not hammer the
    # scheduler); per-workspace and exception-isolated. Configurable via
    # MYCELIUM_DISPATCH_LOOP_INTERVAL_SECONDS like the other worker knobs.
    dispatch_loop_interval_seconds: int = 60

    # How old a stored plan may be and still stand in for a fresh one when
    # the dispatch tick finds every input unchanged (scheduler
    # ``_reuse_summary``). The clock is the one input the plan's digest
    # leaves out, so this is the most a reused plan's dates can lag. An
    # hour: the tick then rewrites an unchanged workspace's plan once an
    # hour instead of every minute, and the dates a person reads from it
    # are at most an hour behind; asking for a recompute is always fresh.
    schedule_reuse_max_age_seconds: int = 3600

    # Garden auto-maturity (docs/adr/0032): the worker auto-promotes
    # growing notes to ``mature`` when they clear the high-confidence tier
    # (central AND curated). Reversible (label-only, audited + a feedback
    # event). Per-workspace opt-out is a later knob; this global flag
    # disables it outright. MYCELIUM_GARDEN_AUTO_MATURE_ENABLED=false to turn off.
    garden_auto_mature_enabled: bool = True

    # Garden seasonal-rule worker loop (docs/adr/0029 P1 + tasks 44b4c212 /
    # d8664631). The single periodic sweep that runs the maturity
    # transitions (seed->growing->dormant) AND materialises the
    # garden-health (ADR-0035) + graph/betweenness (d8664631) snapshots.
    # OFF by default: the maturity sweep mutates note maturity on real
    # data, so a deployment activates it deliberately. Set
    # MYCELIUM_GARDEN_LOOP_ENABLED=true to schedule it. Auto-promotion
    # growing->mature stays independently gated by
    # ``garden_auto_mature_enabled`` above.
    garden_loop_enabled: bool = False

    # Autonomous classify-on-ingest inside the garden sweep (task b8c60940 /
    # WS-D2, ADR-0032 P4). When set, each garden tick stamps not-yet-seen
    # notes with the structural Leiden community the graph snapshot already
    # computed for them + an auto_classified_at marker, so new nodes are
    # classified proactively instead of waiting for a human to open the
    # classify panel. Read-only (no tag/link/maturity auto-apply). OFF by
    # default and gated by ``garden_loop_enabled`` (rides the same sweep).
    # MYCELIUM_GARDEN_AUTOCLASSIFY_ENABLED=true.
    garden_autoclassify_enabled: bool = False

    # On-CREATE classification queue (task b8c60940 / WS-D2, ADR-0042 D5).
    # When set, create_note / create_task enqueue a classification_job in the
    # create's own transaction; the garden sweep drains it (classify_node +
    # cache the suggestions in precomputed_suggestions). This is the proactive
    # "classify new nodes at birth" path, distinct from the periodic
    # autoclassify sweep above. Read-only proposals; NEVER gates the node. OFF
    # by default; the drain rides the garden loop. For TASKS the enqueue also
    # requires ``garden_unified_task_graph_enabled`` (classify_node accepts a
    # task only then). MYCELIUM_GARDEN_AUTOCLASSIFY_ON_CREATION_ENABLED=true.
    garden_autoclassify_on_creation_enabled: bool = False

    # Online-learning prior decay inside the garden sweep (task 49d24048,
    # ADR-0037 "Time decay"). When set, each garden tick applies the nightly
    # geometric decay + consolidation to the per-user classification priors,
    # so stale preferences fade and neutral rows are pruned. ON by default
    # (it is part of the loop's correctness, like ``garden_auto_mature``) but
    # still gated by ``garden_loop_enabled`` -- it only runs when the sweep
    # runs. MYCELIUM_GARDEN_LEARNING_DECAY_ENABLED=false to disable.
    garden_learning_decay_enabled: bool = True

    # Tasks as first-class graph nodes + complete auto-classify (ADR-0042,
    # task b8c60940 / WS-D2). When set, ``garden_classify`` accepts TASK ids
    # (the engine is notes-only today) and the tag co-occurrence corpus spans
    # notes AND tasks; the unified graph (task cluster/link) is layered on
    # behind this same flag as ADR-0042 D1 lands. OFF by default so the
    # notes-only behaviour and the existing mindmap / clusters stay
    # byte-identical until a workspace opts in.
    # MYCELIUM_GARDEN_UNIFIED_TASK_GRAPH_ENABLED=true.
    garden_unified_task_graph_enabled: bool = False

    # Daily prior snapshot inside the garden sweep (task ea2156df, ADR-0037
    # "Snapshots and rollback"). When set, each garden tick checkpoints each
    # user's learned priors into classification_personal_prior_snapshot
    # (daily-idempotent), so POST /garden/learning/rollback is decay-aware
    # point-in-time and the drift bar chart has a baseline. Runs after the
    # decay step. ON by default (part of the loop's reversibility story) but
    # still gated by ``garden_loop_enabled``.
    # MYCELIUM_GARDEN_LEARNING_SNAPSHOT_ENABLED=false to disable.
    garden_learning_snapshot_enabled: bool = True

    # Co-activity edge materialisation inside the garden sweep (task
    # f0a15247, ADR-0031 w_coact). When set, each garden tick aggregates
    # the activity log into pairwise co-activity session counts
    # (note_coactivity), the third soft-OR source of the unified note edge
    # weight. Runs before the graph snapshot so the materialised centrality
    # reflects the fresh co-activity edges. ON by default (it is part of
    # the edge-weight's correctness) but still gated by
    # ``garden_loop_enabled`` -- it only runs when the sweep runs.
    # MYCELIUM_GARDEN_COACTIVITY_ENABLED=false to disable.
    garden_coactivity_enabled: bool = True

    # Search-informed edge-usage aggregation (Fase 2, task 561c6aca).
    # When set, each garden tick folds the windowed retrieval traces
    # into note_edge_usage pair counters, the FOURTH soft-OR source of
    # the unified note edge weight (and the link_direct candidate's
    # substrate). Same posture as co-activity above: runs before the
    # graph snapshot, ON by default, still gated by
    # ``garden_loop_enabled``.
    # MYCELIUM_GARDEN_EDGE_USAGE_ENABLED=false to disable.
    garden_edge_usage_enabled: bool = True

    # Distillation fidelity verify pass (task a44e72a4). When set,
    # ``decomposition.distill_note`` runs a SECOND metered LLM pass that keeps
    # only the claims of the draft distillation explicitly supported by the
    # source, dropping anything inferred/generalised/invented, before
    # persisting the humus. The grounding instruction in the distil prompt is
    # always on (free); this is the stronger, cost-doubling second opinion, so
    # it is opt-in (OFF by default, like the other risky/costly garden flags)
    # and is the recommended companion to autonomous distillation (4b786034).
    # MYCELIUM_DISTILL_VERIFY_PASS_ENABLED=true.
    distill_verify_pass_enabled: bool = False

    # Autonomous knowledge-graph extraction (ADR-0071). Part of the garden
    # loop, so it also needs ``garden_loop_enabled``, and it pauses with the
    # rest of the loop on the workspace's kill-switch and daily credit cap.
    # What it writes is always born ``review_state='proposed'`` and waits in
    # the kg review inbox for a person; there is no setting that changes
    # that (the former ``garden_review_gate_enabled`` was retired with
    # ADR-0071 because it could). MYCELIUM_KG_AUTONOMOUS_EXTRACT_ENABLED=true.
    kg_autonomous_extract_enabled: bool = False
    # Tokens one pass may spend, input and output together, estimated per
    # note from its own size (services.kg.estimate_read_tokens). Bounds a
    # burst; the money bound is the daily credit cap. 20k is a few dozen
    # ordinary notes, chosen so the first backfill spreads over several
    # passes instead of landing on one bill. A note whose estimate alone
    # exceeds it is set aside as too_large.
    kg_extract_tokens_per_pass: int = Field(default=20_000, ge=1_000)
    # A note is read only once nothing in it changed for this long, so a
    # note being written is paid for once, not once per pause in typing.
    kg_extract_settle_minutes: int = Field(default=15, ge=0)
    # A read that failed (model error, unparseable answer) is retried by
    # later passes until it has failed this many times for the same text.
    kg_extract_max_attempts: int = Field(default=3, ge=1)

    # Reminders + notification-dispatch worker. One periodic tick scans
    # due reminders into pending Notifications (idempotent by
    # dedupe_key) and then dispatches all pending notifications through
    # the configured sender per channel pref. Per-workspace and
    # exception-isolated like the dispatch loop. Configurable via
    # MYCELIUM_REMINDERS_LOOP_INTERVAL_SECONDS. 60s is the floor for
    # minute-precision reminders on appointment tasks.
    reminders_loop_interval_seconds: int = 60

    # Task-search embedding backfill worker. Re-embeds task blobs whose
    # initial write timed out (model_id='none'); race-protected via the
    # pointer ``content_hash``. Per-workspace + exception-isolated like
    # the other loops. 60s is a low-cost default: the population is
    # bounded (only timed-out writes) and the worker quickly drains.
    task_search_backfill_interval_seconds: int = 60

    # Note-search pointer backfill worker. Indexes note parts that
    # pre-date the per-part index deploy (migration 0040) and never went
    # through the listener path, so old notes become searchable without a
    # manual edit. Keyword-only re-embedding is handled generically by the
    # embedding-migration worker, so this loop only needs the pointer
    # sweep. Same low-cost cadence as the task-search backfill.
    note_search_backfill_interval_seconds: int = 60

    # Default LOCAL embedder model (the rank-0 fallback, ``embedding``
    # column). bge-m3 emits ``embed_dims.EMBED_DIM`` natively.
    embed_model: str = "BAAI/bge-m3"
    # Does ``embed_model`` document Matryoshka (MRL) training? Only an MRL
    # checkpoint may be truncated to the fleet dim: its leading dimensions
    # are trained to stand alone, so the cut is the procedure the model was
    # built for. Truncating any other model still produces a vector of the
    # right shape and silently worse retrieval, which is the failure this
    # flag exists to refuse. Default false: the default model is natively
    # at the fleet dim and never truncated, so nothing is claimed on its
    # behalf, and a WIDER model refuses to load until someone who checked
    # the model card says so. Not inferable from the checkpoint: MRL is a
    # property of how it was trained, not of what it emits.
    embed_model_is_mrl: bool = False
    # Sequence window the LOCAL embedder is allowed to use, in tokens.
    # bge-m3 ships 8192; attention memory is quadratic in this number, so a
    # single long note part could allocate multiple GB and OOMKill the whole
    # worker process (it did, 2026-07-24, taking reminders/dispatch down with
    # it). 2048 keeps a whole note part in the window in the common case
    # while bounding the worst case; longer texts are truncated, exactly as
    # they already were past 8192. 0 = leave the model's own default.
    embedder_max_seq_tokens: int = 2048
    # Per-encode token budget = (longest text in the group) x (group size).
    # Bounds PEAK memory regardless of input shape: a fixed batch count does
    # not, because 32 titles and 32 note parts are two orders of magnitude
    # apart in activations. 16384 = 8 texts at the full 2048-token window,
    # or many more short ones.
    embedder_batch_token_budget: int = 16384
    # Embedding backfill worker (sweep-rate per workspace). Re-embeds
    # blobs whose vector is missing/stale (e.g. after a dim rebuild or a
    # per-org model swap). Per-workspace + exception-isolated, modest
    # default so a large workspace drains without saturating the API.
    embedding_migration_interval_seconds: int = 60

    # Hosted LLM providers behind the same ``LLMProvider`` seam (task
    # 8afda4e7). These keys are the "on our key" credentials: an org with
    # a hosted provider but NO own key bills on ``CostBasis.our_key``
    # (provider_cost x RateCard.markup); an org that stores its OWN key
    # (Fernet-encrypted, per-org, migration 0026) bills on ``byok``. Empty
    # keys are fine -- resolve_provider falls back to the local seam.
    openai_api_key: str = ""
    openai_base_url: str = "https://api.openai.com/v1"
    anthropic_api_key: str = ""
    anthropic_base_url: str = "https://api.anthropic.com"
    anthropic_version: str = "2023-06-01"
    # Scaleway Generative APIs (EU/fr-par, OpenAI-compatible) on OUR key
    # (basis our_key). The resolver reuses ``OpenAILLM`` with this base_url
    # (or a per-org override stored on ``org_llm_provider.base_url``). An
    # org with its own Scaleway IAM secret key bills on ``byok`` (task
    # d2c60a83). Empty key => resolve_provider falls back to local.
    scaleway_api_key: str = ""
    scaleway_base_url: str = "https://api.scaleway.ai/v1"

    # Cross-encoder reranker (task 27579d6a). Opt-in second-stage
    # scorer that re-orders the top-K from RRF using a cross-encoder
    # model (sees query+doc joined). Off by default because the local
    # model is ~1GB resident and adds latency to interactive search;
    # production toggles it on selectively. The per-call ``rerank=true``
    # body flag also enables it for a single search regardless of the
    # env default. The model id is the sentence-transformers
    # ``CrossEncoder`` identifier; the default targets
    # ``bge-reranker-v2-m3`` which is multilingual and pairs naturally
    # with bge-m3 dense embeddings.
    reranker_enabled: bool = False
    reranker_model: str = "BAAI/bge-reranker-v2-m3"
    # Gate thresholds: skip the reranker on queries too short to
    # discriminate (one-word queries leave the cross-encoder little to
    # work with) or on candidate sets too small to be worth the cost.
    reranker_min_query_tokens: int = 3
    reranker_min_candidates: int = 5
    # How long a search may spend in the cross-encoder, queue wait included.
    # This replaced a fixed count of pairs (`reranker_top_k=50`) on
    # 2026-10-22, because the cost of a pair is not a property of the
    # pipeline. Measured: `bge-reranker-v2-m3` takes 7.8s at 10 pairs on a
    # laptop (2026-09-13) and 16.7s on the production node (2026-09-14, task
    # 03cdf674, arm64, 4 CPU), 1.67s a pair in a batch of 10 and 2.42s in a
    # batch of 50, so the old default cost 121s there. The stage now scores in
    # RRF order while the provider's measured estimate of the next batch fits
    # in this budget, so the depth follows the hardware, the model and the
    # document length by itself.
    #
    # One second because that is about what a search box can add before it
    # feels broken, next to a first stage that answers well under a second.
    # On the production node it buys nothing (not even two pairs), and the
    # stage says so with `skipped_budget` instead of pretending; the same
    # setting starts buying a rerank on hardware that can afford one.
    reranker_budget_ms: int = Field(default=1000, ge=0)
    # The most a single call may ask for with `rerank_budget_ms`. An agent can
    # wait longer than a person, but not forever: the MCP tool call has to
    # come back, and a forward pass in flight cannot be interrupted.
    reranker_budget_max_ms: int = Field(default=30000, ge=0)
    # Depth cap for reproducible measurement ONLY: the bench pins it so that
    # a run scores the same pairs on any machine (with a budget large enough
    # never to bind). Production leaves it None and lets the budget decide.
    reranker_max_pairs: int | None = Field(default=None, ge=1)

    # Fase 0 of the search-informed graph (task 561c6aca): append-only
    # trace of the returned top-m per search (``retrieval_trace``
    # table), the raw signal the offline aggregation turns into
    # ``note_edge_usage`` counters. Cost is one INSERT per non-probe
    # search; flip off to shed even that on read-heavy deployments.
    # Probe traffic (the eval harness) is never traced regardless.
    retrieval_trace_enabled: bool = True

    # Fase 4 of the search-informed graph (task 561c6aca): a gated,
    # DARK-by-default graph-proximity source in the main retrieval. After
    # the first-pass fusion, it seeds the bounded neighbourhood walk (Fase
    # 1) from the top-j fused hits and late-fuses graph-reachable notes as
    # an extra RRF branch -- surfacing a note that no lexical/dense branch
    # found but that the graph links to a hit. Default OFF: this is the
    # publishable A/B lever (recall_at_k graph on vs off). An explicit
    # ``graph=`` arg to ``memory.retrieve`` overrides it per-call.
    graph_stage_enabled: bool = False
    # ``seeds`` = how many top fused hits expand (kept small; the walk is
    # size-independent but each seed is one bounded traversal).
    graph_stage_seeds: int = 3
    graph_stage_node_budget: int = 16
    # Gate thresholds (mirror the reranker gate): skip on queries too short
    # to have real structure and on candidate sets too small to seed from.
    graph_min_query_tokens: int = 3
    graph_min_candidates: int = 5

    # Fuel-path retention (ADR-0048, task 68052297). Historically the ONLY
    # ``retrieval_trace`` pruning lived inside the edge-usage fold, which
    # rides the default-off garden sweep -- so a stock deployment wrote
    # traces forever and never deleted one. Pruning is HYGIENE, not
    # metabolism: the dedicated ``fuel_retention`` worker job runs
    # unconditionally (like ``revisions_retention``), and it deletes only
    # rows the fold could never use again (the service floors the trace
    # window at ``EDGE_USAGE_WINDOW_DAYS``, so retention can be raised but
    # never undercut the aggregation window). ``search_clicks`` rides the
    # same job on its own, longer window (it feeds the recall sensor and a
    # future active-learning loop). ``activity_log`` is deliberately NOT
    # retained-away: it is the append-only audit spine (decision recorded
    # in ADR-0048).
    retrieval_trace_retention_days: int = 90
    search_click_retention_days: int = 365
    # The register of the memories served and used (ADR-0135) ties memories to
    # working sessions, and so to people: personal data, kept for as long as
    # something reads it. Half a year holds the measures of use by week and a
    # replay of the tasks of the last two quarters. The same job deletes what
    # is older.
    memory_exposure_retention_days: int = Field(default=180, ge=1)
    fuel_retention_interval_seconds: int = 86400
    # ADR-0073: how often the worker compares every body with its
    # written-reference projection and re-projects what differs. Correctness
    # maintenance with no model call, so it runs in every deployment, not
    # inside the opt-in garden loop. Hourly: the commit-time flush keeps the
    # projection current, and this only catches a path that does not mark.
    body_reference_repair_interval_seconds: int = 3600
    # Bodies re-projected per workspace per tick, so a first run on a large
    # workspace (the backfill) spreads over several ticks.
    body_reference_repair_batch: int = 2000
    # ADR-0073 decision 6: written references as their own evidence source
    # in the graph weights (and so in PageRank, proximity and the graph
    # retrieval branch). Off until the retrieval evaluation has run with and
    # without them; backlinks do not depend on it.
    graph_written_references_enabled: bool = False
    # ADR-0073 decision 7: the built-in link proposers the garden loop runs
    # (so only where the loop runs). Each submits proposals a person decides;
    # the unlinked-mention one stays on only if, after its first 50
    # decisions, the lower bound of its precision interval clears the floor
    # the person sets then (garden_link_proposer_precision).
    link_proposer_link_add_enabled: bool = True
    link_proposer_unlinked_mention_enabled: bool = True

    # Recovery-history retention worker (entity_revision). The sweep
    # has two parts: a coarsening pass that keeps 1 revision/day past
    # ``revisions_retain_full_days`` and 1 revision/week past
    # ``revisions_coarse_to_weekly_days``, and a hard-delete of
    # soft-deleted task/note rows older than
    # ``revisions_hard_delete_after_days`` (the cascade trigger then
    # purges their revisions). Cadence is daily by default because
    # the time-bucket thresholds are coarse; can be sped up in tests.
    revisions_retention_interval_seconds: int = 86_400
    revisions_retain_full_days: int = 30
    revisions_coarse_to_weekly_days: int = 365
    revisions_hard_delete_after_days: int = 90

    # Telegram bot integration (epic #125 P2). Empty defaults so OSS
    # self-host + tests are unaffected: the link router refuses to mint
    # codes when the bot is not configured, the webhook 404s on an empty
    # secret, and the Telegram NotificationSender records a failure
    # instead of trying to reach api.telegram.org. The HTTP client
    # Protocol allows a fake-in-test injection (same seam pattern as the
    # email connector / LLM provider). The bot token + webhook secret
    # are deploy secrets (env / k8s Secret); the bot username is public
    # (built into the t.me deep-link). The webhook base URL falls back
    # to frontend_base_url when not set, since the SPA + API typically
    # share a host in the OSS deploy; production override points at the
    # API origin.
    telegram_bot_token: str = ""
    telegram_bot_username: str = ""
    telegram_webhook_secret: str = ""
    telegram_webhook_base_url: str = ""
    # Network timeout for Telegram Bot API calls (seconds). Short on
    # purpose: the webhook handler must reply quickly or Telegram retries.
    telegram_http_timeout_seconds: float = 10.0

    # Web Push (VAPID, RFC 8292). The public key is handed to the SPA (it
    # subscribes the browser's push manager with it); the private key signs
    # each push and is a secret; subject is a mailto:/https: contact the
    # push service may use. All three set => webpush dispatch is active;
    # unset => the channel fails closed per item (like an unconfigured bot)
    # and the SPA hides the subscribe affordance.
    vapid_public_key: str = ""
    vapid_private_key: str = ""
    vapid_subject: str = ""
    # The push services a browser subscription may point at, JSON list. An
    # entry is a host matched exactly or ``.suffix`` for every host under it,
    # and must name hosts of a service in ``push_endpoints.PUSH_SERVICES``
    # (which knows the shape of its endpoints); anything else, IP literals
    # included, is refused at startup. A subscription naming any other
    # host is refused at registration and pruned at send
    # (``mycelium_core.push_endpoints``).
    webpush_push_service_hosts: list[str] = Field(
        default_factory=lambda: list(DEFAULT_PUSH_SERVICE_HOSTS)
    )
    # Timeout of one push-service request, connection included: a service
    # answers in well under a second, and a stuck one must not hold the pass.
    webpush_timeout_seconds: float = 10.0

    # Conversational assistant (ADR-0026). When enabled, a free-text
    # Telegram message is handled by an in-process LLM agent that uses
    # Mycelium's tools (read/scoped-write on notes/tasks) and replies. Off by
    # default: OSS / dev / CI keep the safe "free-text -> hint" behavior
    # unless a model is configured. Spend follows the workspace's own model
    # provider, metered on its cost basis; ``assistant_credit_budget`` caps per-turn
    # spend (<= 0 means no cap) and ``assistant_max_steps`` bounds the
    # tool/think loop regardless of the script.
    assistant_enabled: bool = False
    assistant_max_steps: int = 8
    assistant_credit_budget: float = 0.0
    # Worker poll interval for the assistant job queue (ADR-0026 P3).
    assistant_loop_interval_seconds: int = 5

    # SdI electronic-invoice transmission (ADR-0011, FR-9). Default
    # "manual_export": Mycelium builds downloadable XML and the tenant submits
    # it (no SdI transit; AdE conservation not covered). "sdicoop":
    # transmit through Mycelium's single accredited channel -- the tenant's
    # identity is the whole FatturaPA payload, Mycelium's appears only in
    # IdTrasmittente and in the file name (requires a per-issuer SdiMandate,
    # whose scope is transmission; see ADR-0053 for why nothing of Mycelium's
    # goes in the document body). The intermediary identity + the mutual-TLS SOAP
    # transport below are required only when "sdicoop" is selected
    # (validated fail-closed, same spirit as smtp/s3). vat_number is the
    # accredited channel holder's P.IVA; cert/key/ca are PEM file paths
    # (deploy secrets).
    sdi_channel: Literal["manual_export", "sdicoop"] = "manual_export"
    sdi_intermediary_id_paese: str = "IT"
    # The SdICoop RiceviFile endpoint. ``sdi_endpoint_url`` is the legacy single
    # value (still honoured as a fallback). The two env-specific URLs below let
    # the active one be picked AT RUNTIME from the DB (system_settings.
    # sdi_environment) instead of an env-var redeploy: only the test<->prod URL
    # differs (the channel cert/key + trust bundle + intermediary are shared).
    sdi_endpoint_url: str = ""
    sdi_endpoint_url_test: str = ""
    sdi_endpoint_url_prod: str = ""
    sdi_client_cert: str = ""
    sdi_client_key: str = ""
    sdi_ca_bundle: str = ""
    # EsitoCommittente outbound (ADR-0011 v1.1): the NotificaEsitoCommittente
    # we generate as buyer carries an XMLDSig enveloped signature. The
    # signing key / cert are PEM bytes loaded from the deploy secret store;
    # tests inject ephemeral self-signed material at runtime. Empty (the
    # default) means "no EC outbound is wired"; the service raises on call.
    sdi_ec_signing_key_pem: str = ""
    sdi_ec_signing_cert_pem: str = ""

    # App
    env: str = "dev"
    log_level: str = "INFO"

    @model_validator(mode="after")
    def _validate_attachment_store(self) -> Settings:
        """Fail closed: if the S3 backend is selected, every credential /
        target must be present. A half-configured prod is rejected at
        startup rather than failing on the first upload (same spirit as
        the no-default jwt_secret / secret_key fields)."""
        if self.attachment_store == "s3":
            missing = [
                name
                for name, value in (
                    ("MYCELIUM_ATTACHMENT_S3_ENDPOINT_URL", self.attachment_s3_endpoint_url),
                    ("MYCELIUM_ATTACHMENT_S3_REGION", self.attachment_s3_region),
                    ("MYCELIUM_ATTACHMENT_S3_BUCKET", self.attachment_s3_bucket),
                    ("MYCELIUM_ATTACHMENT_S3_ACCESS_KEY_ID", self.attachment_s3_access_key_id),
                    (
                        "MYCELIUM_ATTACHMENT_S3_SECRET_ACCESS_KEY",
                        self.attachment_s3_secret_access_key,
                    ),
                )
                if not value
            ]
            if missing:
                raise ValueError("attachment_store='s3' requires: " + ", ".join(sorted(missing)))
        return self

    @model_validator(mode="after")
    def _validate_oauth_redirect_schemes(self) -> Settings:
        """Refuse to start with a private-use redirect allowlist that names a
        scheme no configuration may enable (``oauth.redirects``), and store it
        normalised, so the policy and the configuration cannot disagree."""
        self.oauth_private_use_redirect_schemes = sorted(
            validate_scheme_allowlist(self.oauth_private_use_redirect_schemes)
        )
        return self

    @model_validator(mode="after")
    def _validate_push_service_hosts(self) -> Settings:
        """Refuse to start with a push service entry that could name anything
        but a push service's host, and store the list normalised."""
        self.webpush_push_service_hosts = normalise_hosts(self.webpush_push_service_hosts)
        return self

    @model_validator(mode="after")
    def _validate_oauth_deployment(self) -> Settings:
        """Refuse a public base URL that is not an origin and a proxy list
        that does not parse or trusts a whole address family, and store both
        normalised (``oauth.deployment``). Empty stays valid: it is the "off"
        that ``oauth.production`` already handles."""
        self.public_base_url = validate_public_base_url(self.public_base_url)
        self.issuer_key_trusted_proxies = validate_trusted_proxies(self.issuer_key_trusted_proxies)
        return self

    @model_validator(mode="after")
    def _validate_login_failures(self) -> Settings:
        """The schedule must be able to run: a wait longer than the memory
        of the failures that set it would be forgotten mid-wait, and a limit
        below the free failures would refuse before any wait."""
        if self.auth_login_delay_max_seconds >= self.auth_login_failure_memory_seconds:
            raise ValueError(
                "auth_login_delay_max_seconds must be shorter than "
                "auth_login_failure_memory_seconds"
            )
        if self.auth_login_failure_limit <= self.auth_login_free_failures:
            raise ValueError("auth_login_failure_limit must exceed auth_login_free_failures")
        return self

    @model_validator(mode="after")
    def _validate_smtp(self) -> Settings:
        """Fail closed: configuring SMTP means configuring it fully. An
        empty MYCELIUM_SMTP_HOST is the safe dev/OSS default (LogMailer, no
        requirements). A non-empty host means the real SmtpMailer, which
        needs an envelope/From identity, so MYCELIUM_SMTP_FROM is required;
        a half-configured prod is rejected at startup rather than
        emitting mail with no From. Username/password may be empty (an
        unauthenticated relay is valid), so they are not required here.
        A username without STARTTLS is refused: the password would cross
        the network in clear, to a relay nothing has verified."""
        if self.smtp_host and not self.smtp_from:
            raise ValueError(
                "MYCELIUM_SMTP_HOST is set but MYCELIUM_SMTP_FROM is required to enable SMTP"
            )
        if self.smtp_host and self.smtp_username and not self.smtp_starttls:
            raise ValueError(
                "MYCELIUM_SMTP_USERNAME is set with MYCELIUM_SMTP_STARTTLS=false: "
                "the password would be sent in clear"
            )
        return self

    @model_validator(mode="after")
    def _validate_sdi(self) -> Settings:
        """Fail closed: selecting the SdICoop channel means configuring the
        mutual-TLS transport. The CA bundle is optional (the system trust store
        is acceptable for SdI's cert).

        The trasmittente's fiscal code is NOT checked here any more: it lives in
        ``system_settings`` so an operator can correct it without a redeploy,
        which means a boot-time presence check would refuse to start a
        deployment that is configured perfectly well in the database. Presence
        is enforced where the value is used instead -- in ``invoice.transmit``,
        upstream of the number, the NomeFile and the frozen XML, so a missing
        one costs nothing durable."""
        if self.sdi_channel == "sdicoop":
            missing = [
                name
                for name, value in (
                    ("MYCELIUM_SDI_CLIENT_CERT", self.sdi_client_cert),
                    ("MYCELIUM_SDI_CLIENT_KEY", self.sdi_client_key),
                )
                if not value
            ]
            # At least one endpoint must be configured; the active one is chosen
            # at runtime (system_settings.sdi_environment) between the legacy
            # single URL and the env-specific test/prod URLs.
            if not (
                self.sdi_endpoint_url or self.sdi_endpoint_url_test or self.sdi_endpoint_url_prod
            ):
                missing.append("MYCELIUM_SDI_ENDPOINT_URL (or _TEST/_PROD)")
            if missing:
                raise ValueError("sdi_channel='sdicoop' requires: " + ", ".join(sorted(missing)))
        return self

    @property
    def google_configured(self) -> bool:
        """Google OAuth is active iff client_id, client_secret and
        redirect_uri are all set. Same fail-closed spirit as
        smtp_configured: the OAuth router rejects flows when False."""
        return bool(
            self.google_client_id and self.google_client_secret and self.google_redirect_uri
        )

    @property
    def telegram_configured(self) -> bool:
        """Telegram bot is active iff bot token, bot username and the
        webhook secret are all set. Same fail-closed spirit as
        smtp_configured / google_configured: the router refuses to mint
        link codes and the webhook 404s when False. The username is
        required because the deep-link URL (``https://t.me/<bot>?start=
        <code>``) cannot be built without it."""
        return bool(
            self.telegram_bot_token and self.telegram_bot_username and self.telegram_webhook_secret
        )

    @property
    def telegram_send_configured(self) -> bool:
        """Telegram *outbound send* needs only the bot token: ``sendMessage``
        builds its URL from the token alone (see ``HttpxTelegramApi``). Unlike
        ``telegram_configured`` -- which additionally requires the username
        (for deep links) and the webhook secret (for inbound verification) --
        this gates the notification dispatch path, so a deploy that has the
        token but not the webhook half can still deliver reminders. The worker
        is exactly that case: it sends but never serves the webhook, so wiring
        only ``MYCELIUM_TELEGRAM_BOT_TOKEN`` into it is sufficient and correct."""
        return bool(self.telegram_bot_token)

    @property
    def telegram_webhook_url_base(self) -> str:
        """Resolved public base URL the bot webhook is exposed at: the
        explicit override when set, otherwise the SPA's base URL (the
        co-host default in OSS deploys). Empty when neither is set."""
        return self.telegram_webhook_base_url or self.frontend_base_url

    @property
    def smtp_configured(self) -> bool:
        """SMTP transport is active iff host and From are both set
        (the validator above guarantees from is present when host is)."""
        return bool(self.smtp_host and self.smtp_from)

    @property
    def vapid_configured(self) -> bool:
        """Web Push dispatch is active iff the VAPID keypair and subject are
        all set. Same fail-closed spirit as smtp/telegram: unconfigured, the
        webpush sender records a per-item failure and the SPA does not offer
        the browser-subscribe button."""
        return bool(self.vapid_public_key and self.vapid_private_key and self.vapid_subject)

    @property
    def sdicoop_active(self) -> bool:
        """True iff invoices are transmitted through Mycelium's accredited
        SdICoop channel (Mycelium as intermediary). False = manual export."""
        return self.sdi_channel == "sdicoop"

    @property
    def cors_origin_list(self) -> list[str]:
        return [o.strip() for o in self.cors_origins.split(",") if o.strip()]


@lru_cache(maxsize=1)
def get_settings() -> Settings:
    """Settings as a cached singleton."""
    return Settings()
