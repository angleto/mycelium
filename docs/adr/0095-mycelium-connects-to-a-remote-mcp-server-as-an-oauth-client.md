# ADR-0095: Mycelium connects to a remote MCP server as an OAuth client, for one person

Status: Accepted (2026-12-04; Angelo approved the design in note 89986f80,
task c72f3c6d, project mycelium). This is layer 1 of that design; the source
adapters (Plaud first) and the pull synchronisation are later records.
Relates to: ADR-0006 (Fernet envelope for stored secrets), ADR-0069 (the
other direction: Mycelium as an authorization server, and the safe fetch of
client metadata documents), ADR-0086 (inbound connectors, which the pull
synchronisation will extend).

This record decides how Mycelium holds one person's authorization at a remote
MCP server: it discovers the server's authorization server the way the MCP
authorization specification prescribes, registers itself dynamically,
sends the person to consent with PKCE, keeps the tokens encrypted on a row
only that person can see, refreshes them single-flight in a transaction of
their own, and revokes them when the person disconnects.

## Context

Plaud exposes a person's recordings (audio, transcript, summary) only through
its MCP server; there is no personal REST API. Zapier cannot be the trigger,
because its Plaud trigger fires only after a transcription, and never for a
recording without one (design note 89986f80, measure 1). Mycelium therefore
has to call the MCP server itself, on the person's behalf, at intervals, and
that needs a grant it holds between calls. Nothing in Mycelium was an OAuth
client of a server it had not been configured for in advance: the Google
integration has a client id and secret in the deployment's settings.

Measured on Plaud on 2026-12-04: the discovery documents are public, dynamic
registration accepts Mycelium's https redirect for a public and for a
confidential client, a confidential client's secret expires after 30 days,
`/authorize` refuses a redirect that was not registered, access tokens last an
hour, and every refresh rotates the refresh token.

## Decision

1. **Table `mcp_connections`** (migration 0051), one row per connection,
   owned by one person. Row-level security binds a row to its workspace and
   to its owner (`app.current_user`), FORCE included: a teammate, the
   workspace owner too, is told it does not exist. The token, the client
   secret and the pending PKCE verifier are Fernet envelopes; the nonce that
   makes the consent callback single-use is stored as its SHA-256. Status is
   a native enum: `pending`, `active`, `reconsent_required`, `revoked`.
2. **Discovery** in the specification's order (the `resource_metadata` of the
   server's 401, then the path-based and root well-known protected-resource
   documents, then the authorization server metadata at the RFC 8414 and
   OpenID locations), with the URL lists from the MCP SDK
   (`mcp.client.auth.utils`, mcp 1.27). The resource document must name a
   resource on the server's own origin, and the authorization server's
   `issuer` must be the one the resource named. A server that asks for no
   authorization, or whose authorization server offers no PKCE S256 or no
   dynamic registration, is refused with what is missing.
3. **Registration** at the authorization server's `registration_endpoint`,
   with `{public origin}/api/oauth/mcp/callback` as the only redirect. A
   public client (`token_endpoint_auth_method: none`) whenever it is offered;
   otherwise `client_secret_basic`, then `client_secret_post`, with the
   secret stored encrypted beside its expiry. A registration is reused for a
   new consent while its redirect and issuer are unchanged and its secret
   has more than a day left.
4. **Consent** with PKCE S256 and the RFC 8707 `resource`. The verifier stays
   on the server; the `state` is a signed ten-minute token
   (`mycelium_core.signed_state`, now shared with the Google flow) naming the
   workspace, the person, the connection and a nonce. The public callback
   re-checks the person's membership, consumes the nonce before anything else
   and exchanges the code. A person may have five consents open at once;
   expired ones that never connected are dropped.
5. **Tokens**: `access_token()` takes the row `FOR UPDATE`, hands out the
   access token while it has more than a minute left, and otherwise
   refreshes, storing the rotated refresh token, all in a transaction of its
   own. `invalid_grant`, `invalid_client` or `unauthorized_client`, a missing
   refresh token or an expired client secret turn the connection
   `reconsent_required`, with the reason in `last_error`, and later calls do
   not contact the server. A 5xx or a network failure changes nothing.
6. **Disconnect** revokes the refresh token, then the access token, at the
   revocation endpoint (RFC 7009) when the authorization server advertises
   one, records `revocation_failed` if it did not answer 200, and wipes
   every secret either way. A revoked row holds no secret (a CHECK says so).
   Once disconnected, the person can delete the row, so it does not stay
   dead. Deleting is refused while a live pull connector reads through the
   connection (docs/adr/0097): that connector would be left reading from
   nothing, with no way to point it elsewhere. The person revokes it first;
   the revoked connector keeps its row and the foreign key clears its
   reference. The notes it wrote stay.
7. **Every outbound request** goes through
   `mycelium_core.outbound_http.PublicOnlyTransport`: https only, the name
   resolved once and refused if any address is not global, the connection
   made to the checked address with the name as `Host` and TLS SNI. The
   check is the one the client metadata documents already used
   (`is_global_address`, moved out of `oauth.cimd` into that module). No
   redirects, no proxy from the environment, a 10 s deadline per request,
   64 KiB per response.
8. **Surfaces**: REST routes for a person (`/mcp-connections`: list, create,
   get, a new consent, disconnect, delete) and the public callback
   `/oauth/mcp/callback`, metered per network origin in the process. The
   management routes are people-only, like the inbound connectors'. There is
   no MCP tool: connecting needs a browser at the remote's consent page, and
   the routes are recorded among the unbound routes of the parity test.
   Settings -> Connections lists the person's external sources and connects,
   disconnects or deletes them.

## Consequences

- A source adapter gets a working bearer for a connection with one call, and
  never sees a refresh token.
- A refresh commits even when the caller's work then fails. Rolling it back
  with the caller would lose the only copy of a rotated refresh token, and
  the next refresh would present a spent one, which a rotating server treats
  as theft.
- The discovery and the code exchange run inside the request's transaction:
  starting a connection holds a database connection for at most the sum of
  the request deadlines.
- A confidential registration lasts as long as its secret. A new
  registration is a new client id, and the old client's refresh token is
  useless with it, so an expired secret means a new consent, not a silent
  re-registration.
- The person is told one thing when a remote cannot be used
  (`mcp_connection.server_unreachable`); the reason, which can name an
  address, goes to the log.

What this does not protect against, and where it stops holding:

- A stolen database without `MYCELIUM_SECRET_KEY` yields no token; a
  compromised application process holds the key and every token with it.
- An authorization server that ignores the revocation keeps honouring the
  tokens it issued until they expire. Mycelium forgets them either way and
  records that the remote did not confirm.
- How long a refresh token lives is the remote's decision and is not known in
  advance (Plaud's is not documented): any refresh can turn a connection
  `reconsent_required`.
- A person can point the server at any public host, as they could from their
  own browser; the address check keeps it off private, loopback, link-local
  and metadata addresses, nothing more.
- The callback meter is per process: the deployment allows replicas times
  the per-origin bound.
- The outbound webhooks (ADR-0047) send through the same transport since
  task cb9174a9 (amendment to ADR-0047); `outbound_http` is the only address
  check in the code base.

## Alternatives rejected

- **Keep the verifier in the state.** No table write before consent, but the
  state crosses the remote and the browser, and a verifier that travels with
  the code is no verifier.
- **A confidential client always.** It is the default when the metadata names
  no method, and Plaud's secret expires in 30 days: a public client with PKCE
  has nothing to expire and nothing to steal at rest.
- **Refresh in the caller's transaction.** Simpler to call, and it loses the
  rotated refresh token whenever the caller fails after the refresh.
- **An optimistic version check instead of the row lock.** Two callers would
  both send the refresh before either could lose the race on the version, and
  the second request alone revokes the grant at a rotating server.
- **The MCP SDK's `OAuthClientProvider`.** It runs the whole flow inside one
  client session, with a redirect handler and a callback handler awaiting the
  code in the same process; here the start and the callback are two HTTP
  requests, possibly on two replicas, and the state has to live in the
  database.
- **A second address check for this feature.** The client metadata documents
  had one that pins the connection to the checked address; moving it to a
  shared module was cheaper than keeping two that could drift.
