# ADR-0023 Email connector abstraction and idempotent sync

Status: accepted. Follows the abstraction pattern of ADR-0012
(LLM/Embedder) and the security model of ADR-0006. Amended 2026-12-25
(which server an account may reach, and how it is verified).

## Context

FR-7 requires Gmail (OAuth2 XOAUTH2), generic IMAP/SMTP, and later
Proton Bridge. The provider differs only at the network boundary
(authentication and transport); the domain logic (idempotent ingest,
threading, email-to-task, reply-in-thread) is provider-agnostic.
Credentials (OAuth refresh tokens, IMAP passwords) are opaque secrets:
ADR-0006 mandates an app-level envelope for non-indexed secrets, not
volume encryption alone.

## Decision

- A single `EmailConnector` Protocol with neutral DTOs
  (`FetchedMessage`, `OutgoingMessage`); a DB-driven factory selects
  the concrete connector by `email_accounts.provider`. Same shape as
  ADR-0012: Protocol + factory + neutral DTOs.
- The concrete `ImapSmtpConnector` covers generic IMAP/SMTP and Gmail
  (XOAUTH2 differs only in the SASL string). Proton Bridge is the same
  connector pointed at the local Bridge endpoint, on a deploy that declares
  itself local (see the amendment).
- The connector is injected into the sync/send service, so the
  external IMAP/SMTP boundary is a seam: tests use an in-memory
  connector implementing the Protocol. This is the same legitimate
  seam as the LLM provider, not mocking domain logic.
- Sync is idempotent: `email_messages` carries
  `(account_id, provider_message_id)` UNIQUE; re-ingesting a message
  is a no-op. Per-account fault isolation: one account's failure sets
  its status/last_error and never aborts the others.
- Opaque secrets are stored through a Fernet envelope
  (`mycelium_core.crypto`, key from `MYCELIUM_SECRET_KEY`, fail-closed). The
  DB column holds ciphertext; the API never echoes the secret.
- Reply stays in-thread via `In-Reply-To`/`References`. No
  server-side folder/label management in v1 (FR-7).

## Consequences

- Adding a provider = a new connector class + a factory branch; the
  domain, RLS, and tests are untouched.
- Secrets survive a stolen volume/snapshot and are not readable from a
  live DB connection without the app key (ADR-0006 threat model).
- The network connector is exercised in CI against servers on the loopback
  that speak real TLS; no test reaches a provider.

## Alternatives rejected

- Provider-specific code paths in the service layer: duplicates domain
  logic and breaks the co-equal REST/MCP adapters (ADR-0001).
- Storing credentials under volume encryption only: readable from a
  live connection; violates ADR-0006 for opaque secrets.
- Mocking the service in tests instead of injecting a connector:
  would stop testing the real ingest/threading logic.

## Amendment of 2026-12-25: which server an account may reach, and how it is verified

Two defects of the network connector (tasks 54e9805d and dff3c88c). TLS was
opened with the context the standard library picks when none is given, which
accepts any certificate, so whoever stood in between read the password. And the
host, which a person types, was connected to wherever it pointed, the server's
own network included.

1. **Every mail connection verifies the certificate and its name.** One
   function builds the context (`mail_transport.verified_tls_context`), used by
   IMAP, by SMTP and by the system mailer. `scripts/lint_mail_tls.py` refuses,
   in the blocking gate, a call that goes without it. No setting turns
   verification off.
2. **A server no public authority vouches for is named, not excused.** The
   account carries its certificate (`email_accounts.server_certificate`), and
   then trusts that one alone. A deploy does the same for its relay with
   `MYCELIUM_SMTP_CA_FILE`.
3. **An account reaches public addresses only.** The host is resolved once by
   `outbound_http.resolve_public`, the guard the webhooks use (ADR-0095), and
   the socket goes to an address that was judged; the name verified stays the
   host. Checking when the host is saved would not do: the name can answer
   differently later.
4. **The loopback is the deploy's to allow**, with `MYCELIUM_LOCAL_DEPLOY`, off
   by default, for a bridge on the person's own machine. It admits no other
   address that is not public.

The system mailer's relay is not held to points 3 and 4: whoever deploys names
it, and it may be on their own network.

Rejected: an option to skip verification for a bridge (it would be the same
defect, chosen from a form); trusting the certificate a server shows the first
time (whoever is in between at that moment is trusted for good).

## Amendment of 2026-12-26: a password goes only to the server it was given for

Any member may change an account, and its password, which nobody can read back,
stayed when the server changed: the next sync sent it to a server the member
had named (task 9481e817). The amendment above does not stop that, since a
public server with a certificate for its own name passes it.

1. **Another host, port or certificate needs the password in the same write**,
   or it is refused (`email.server_needs_password`). The rule is in the
   service, on the row it holds until the write; a field sent with the value it
   has changes nothing.
2. **An account connected with Google has Google's servers.** Its token is good
   for them alone, so no change of them is taken, with or without a password
   (`email.server_is_google`), and connecting an address the workspace already
   has an account for writes them over what was there.
3. **A refused request names the field, never the value sent.** The framework's
   own answer repeats it, and with a field missing it repeats the whole body.

Not covered: the route that changes the password alone sends it to the server
the account has at that moment, whoever named it.

Rejected: asking for a higher role (whoever may read the mailbox may not
therefore have its password, and an owner's password is no more an admin's);
clearing the password when the server changes (any member could cut an account
off).
