# ADR-0105: A notification destination belongs to one identity, and is read when sent

Status: Proposed (2026-12-07). Amends ADR-0082 (it reverses that record's
"Resolve the destination at dispatch time" rejection). Relates to: ADR-0072
(caller classes), ADR-0026 (Telegram channel).

ADR-0082 made a preference the caller's own and derived its destination from
an identity the person proved. It left three ways for a notification to
reach someone else, all found on 2.6.3 (5ed61229) by the independent
verification of 2026-12-06 and by the correction that followed (Mycelium
task fcdd05c4).

## Context

| what | measured |
|---|---|
| `POST /notifications/push/subscribe` with the CLI's token, endpoint `http://169.254.169.254/latest/bare_cli` | 204, row stored on the person; the worker would POST every notification of the person there through `pywebpush` (`requests`: connects by name, follows redirects) |
| the same route, the person's own session, any URL | stored as is: no check of scheme, host, or address |
| a member registering an endpoint another member registered | the upsert on `(org_id, endpoint)` reassigned the row to the caller |
| a destination copied onto `notification_prefs.target` | after an unlink, a relink, or the chat moving to another person, every workspace whose preference nobody rewrote kept sending to the old chat (`disable_pref_on_unlink` cleared only the current workspace's row) |
| a notification queued for a member, member then removed | sent at its `fire_at`: dispatch re-checked the task, not the recipient |

A web push subscription can be produced by anybody: the VAPID public key is
public, so any browser can subscribe with it and obtain a valid endpoint on a
real push service, together with the keys that decrypt what is sent there.
An allowlist of push services therefore stops the SSRF but not the theft;
only "who may register" stops the theft.

## Decision

1. **A device is registered and removed only by the person, from the web
   app.** `POST /notifications/push/subscribe` and `/unsubscribe` are
   reserved to a person's session (no agent credential reaches them, the
   CLI's token included), and the service refuses any caller class but
   person (`agent.person_only`). The same holds for minting and removing a
   Telegram link (`telegram_link.create_link_code`, `unlink`): whoever
   redeems a code becomes the person's chat. The request names no person:
   a subscription is the caller's, extra keys are refused.
2. **A device belongs to one person, in every workspace.**
   `push_endpoint_owners` (migration 0064) keys an endpoint to one user; a
   foreign key from `push_subscriptions(endpoint, user_id)` makes the
   database refuse a second person's subscription in any workspace, which a
   query under one workspace's row-level security could not see. The service
   answers it with `notification.push_endpoint_taken` (409), and refuses
   the same within a workspace before reaching the database. The
   application may update a subscription's keys only, and a preference's
   switch only (column privileges): never whose a row is, nor where it
   points. The owner row goes with the endpoint's last subscription, in the
   statement that deletes it, whoever deletes it (an `AFTER DELETE` trigger
   on `push_subscriptions`): the worker pruning a dead endpoint runs as no
   particular person and could not see the row itself. The web app, on 409,
   drops the browser's subscription and makes a new one for the signed-in
   person.

   Whose device a row is and where it is sent are two columns. The owner
   key compares strings, so it is the endpoint in one spelling
   (`endpoint_key`, from `push_endpoints.canonical_endpoint`): the
   workspace's unique key and the foreign key to the owner are on it, and
   the database refuses any other spelling there
   (`ck_push_subscriptions_endpoint_key_canonical`, a regular expression
   pinned against the function on PostgreSQL itself). `endpoint` stays the
   URL the browser handed out, byte for byte, and is the one sent: a push
   service may compare its own URLs exactly, so the spelling that
   identifies a device is never the one that reaches it. Removal finds the
   row by key. In the key, scheme and host are lowercased, the https port
   written or empty is dropped, an empty query or fragment is dropped, and
   percent-encoding is decoded where the character may stand as itself and
   upper-cased elsewhere. Forms with no single reading are refused: a
   Unicode host (never IDNA-mapped onto a listed one), a character the
   client would percent-encode, a dot or empty path segment, a fragment
   with content. Beyond the spelling, only the shape each push service
   hands out has a key (`push_endpoints.PUSH_SERVICES`): FCM
   `/fcm/send/<token>` and `/wp/<token>`, keyed as one; Mozilla
   `/wpush/v1|v2/<token>`, base64url without padding; Apple `/<token>`; WNS
   `/w/?token=<value>`. Anything else is refused, because the service may
   route it to a device already keyed under its own name: Mozilla's router
   reads the token from the path alone and never the query, so a query
   appended to a Firefox endpoint reached the same device under a second
   key (third verification, 2026-12-08); it also maps `/wpush/<t>` onto
   `/wpush/v1/<t>` and re-pads the token with `=`.

   Registrations of one device are serialised on a transaction-scoped lock
   named by its key, so a second registration always finds the first
   committed; it then decides in one statement (an upsert whose update
   applies only to the caller's own row). The same browser registering from
   two tabs at once gets 204 twice. 409 is answered only when the owner's
   foreign key is the constraint that failed, or the row in this workspace
   is another member's; any other integrity failure is an internal fault.
3. **A device points only at a push service, and is contacted only at a
   public address.** The endpoint must be `https` on the default port,
   without credentials or fragment, on a host in
   `MYCELIUM_WEBPUSH_PUSH_SERVICE_HOSTS`
   (default: FCM, Mozilla autopush, Apple, `.notify.windows.com`; an entry
   naming no host of these services is refused at startup), refused
   otherwise at registration (`notification.push_subscription_invalid`)
   and pruned at send. The send leaves through the same transport as the
   outbound webhooks and remote MCP connections
   (`outbound_http.PublicOnlyTransport`): resolved once, every address
   global, connected to the checked address, no redirect, no proxy. The
   encryption and the VAPID signature stay with `pywebpush` and
   `py_vapid`. The resolve-and-classify step is one function,
   `outbound_http.resolve_public`, now also used by the webhook create
   check and the client metadata fetch, which each had their own copy.
4. **The destination is read when a notification is sent**, from what the
   recipient has proved at that moment (`notifications.proved_destination`):
   the account address, the linked chat (through
   `telegram_chat_of_member`, which answers only for a member of the
   session's workspace), the person's devices. `notification_prefs.target`
   is dropped. ADR-0082 rejected this as a larger change than its defect
   needed; the stale copy is that defect again.
5. **A notification reaches only a member.** Dispatch drops a queued
   notification whose recipient is no longer an active member of the
   workspace, whichever path queued it.

## Consequences

- An agent, a script holding the CLI's token, or a Telegram turn cannot add
  or remove a person's device or chat. A person who wants push on a new
  browser enables it there.
- A browser that a previous person subscribed is re-subscribed for the next
  person, which ends the previous person's subscription on that browser; the
  server prunes it at the next send (410).
- Existing rows: migration 0064 gives every row its key, without
  rewriting the URL, and deletes the rows whose URL has none (non-https
  among them, and any URL not in the shape of a known push service). Where two rows of a workspace share a key, the earliest
  registered is kept. Then, for a key held by two people, the rows of all
  but its first registrant are deleted. Rows on a known push service whose
  host was taken off the list are pruned at their next send. Before deploying, count production endpoints
  by host: a browser whose push service is not in the default list loses
  its subscription until the list is extended.
- A URL is sent as registered, so a refresh of the same device in another
  spelling updates its keys and leaves its URL as first written.
- A push service not in `push_endpoints.PUSH_SERVICES`, self-hosted or new,
  is reachable only by adding its endpoint shape there, in code, and only if
  it is on a public address: the key of a device is defined by the shape its
  service routes, which a host name in the configuration cannot say.

## Alternatives rejected

- **Allowlist without restricting who registers.** Stops the SSRF, not the
  theft: a subscription made with the public VAPID key in an attacker's
  browser is a valid FCM endpoint.
- **Keep the stored destination and fix the unlink to clear every
  workspace.** Every future path that changes an identity would have to
  remember every copy; reading at send time has no copy to forget.
- **An exclusion constraint (`btree_gist`) for one owner per endpoint.**
  Needs an extension the migrations do not create; the owner table needs
  nothing beyond a foreign key.
- **Delete a removed member's subscriptions and preferences at removal.**
  Covers one path; the check at dispatch covers every path that queues.

## What this does not cover

- A person's browser that is itself compromised, or a push service that
  misdelivers: outside this server.
- Who reads a preference or a subscription: unchanged, the person.
- A change of the account address: no route makes one today (measured:
  `PATCH /auth/me` and `PATCH /admin/users/{id}` carry no e-mail field). If
  one is added, it must prove the new address before it is written, because
  by point 4 it is the destination from the next send.
