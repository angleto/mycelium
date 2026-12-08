# ADR-0108: A capability lives on the authority that minted it, and is spent where it is redeemed

Status: Accepted (2026-12-08; tasks 70138d5e and e80237da, project mycelium)
Relates to: the single-use and multi-use capability tokens (`mycelium_cap_`)
behind the `*_capability` MCP tools and the REST mint routes; amends the
minter check of migration 0015, and extends to every single-use route the
spend before the work that [ADR-0087](0087-an-upload-capability-streams-and-is-spent-before-the-bytes.md) decided for the streaming upload.

This record decides that a capability is honoured only while the authority
that minted it has been live without a break since the mint, read when the
capability is used, and that the database decides it in one function every
redemption goes through; and that a single-use capability is spent by the
redemption itself, before the work and in its transaction, by a statement
that raises when it spends nothing.

## Context

A capability is a delegation: a person, or an agent credential acting for
one, hands on one action on one resource for at most an hour. Migration
0015 recorded which agent token minted a grant, and the app-level route
gate asked `agent_tokens.minter_authority` whether that token still
authorised anything. The verification of 2026-12-06 (2.6.3) measured what
that left:

- an assistant deactivated: its own bearer refused with 401, the
  capabilities it had minted still writing. `minter_authority` read the
  token's revocation and expiry and nothing about the assistant or the
  person behind it, while `authenticate_agent_token` read both: two copies
  of one rule, disagreeing;
- an assistant deleted: its agent tokens cascade away and the grant's
  `minted_by_agent_token_id` is emptied (SET NULL), after which the grant
  read as one a person had made and not even the route gate applied;
- a person removed from the workspace, or made a guest: the redemption
  opened a session as `member` without asking whether they still were one.

And one question nobody had asked: whether an authority that lapses and
comes back brings back what was minted before the lapse.

Separately (task e80237da, found 2026-12-02 by reading): the buffered upload
routes and the text-block writes spent a single-use capability AFTER their
write, through `capability_tokens.consume`, and discarded the boolean it
returned. Two concurrent uploads with one token both authenticated, both
wrote, and the second's consume, after waiting on the first's row lock,
matched nothing and said so to nobody: one token, two uploads. Only the
streaming route (ADR-0087) and the text downloads checked the answer.

## Decision

1. **The rule.** A capability is usable iff it is unconsumed, unrevoked and
   unexpired, and both the person it is attributed to and, when an agent
   credential minted it, that credential have been live without a break
   since an instant at or before the mint. `capability_usable` (migration
   0067) states it; `authenticate_capability_token`, through which every
   redemption authenticates, calls it. There is no second copy: the Python
   `minter_authority` is gone, and the route gate takes the minter's scope
   from what authentication returns.
2. **Live, and since when.** `users`, `ai_assistants` and `memberships`
   carry `authority_since`, the instant since which that source has been
   live, NULL while it is not: a person or an assistant while `is_active`,
   a membership while its role is above `guest`, the floor a mint asks. A
   trigger before every insert and update derives it from the row and
   overwrites whatever a statement writes; a CHECK ties NULL to the flag.
   The instant restarts when the source comes back (reactivated, promoted
   from guest), when a membership or an assistant moves to another person
   or workspace, and when an assistant loses a scope key.
3. **One function decides whether an agent credential authorises
   anything.** `agent_token_authority_since`: unrevoked, unexpired, its
   person active, its assistant (if bound) active. The bearer's
   authentication asks it, and so does a capability for its minter.
4. **Reactivation does not bring old grants back.** The reactivated
   source's instant is later than every grant made before the lapse. A
   grant lives at most an hour, whoever reactivates cannot know which
   grants leaked while the source was off, and a new grant costs a tool
   call.
5. **Narrowing an assistant's scope takes down every grant made before**,
   including one whose key survives. Telling which grants a narrowing
   touches would mean re-deriving, per grant, the scope its action needs,
   a second copy of the route map; the conservative reading costs a new
   mint. The route gate still confines every agent-minted grant to its
   minter's current scope, which is what a key ADDED changes nothing
   about.
6. **A deleted minter is a dead minter.** `capability_tokens.minted_by_agent`
   records that an agent credential minted the grant; the id beside it can
   be emptied, the fact cannot. A CHECK says an id implies the flag.
7. **Refused as invalid.** A grant whose authority lapsed does not
   authenticate: 401 `capability_token.invalid`, the answer its minter's
   own bearer gets, where a revoked minter used to be refused by the route
   gate with 403.
8. **Spent by the redemption, before the work, in its transaction.** The
   dependency that authenticates a single-use capability spends it
   (`capability_tokens.spend`) in the session the route then works in, so
   the spend and the effect commit together or not at all: an error
   halfway (a stale version, a diff that does not apply, a failure after
   the row is written) rolls the spend back and the retry finds the token
   valid. No route spends anything, so no route can forget to, or ignore
   that it failed.
9. **A spend that spends nothing raises.** `spend` returns nothing; it
   raises `capability_token.invalid`. The database decides: one UPDATE
   conditioned on `capability_usable` of the row, RETURNING the row it
   spent. A row another transaction holds is skipped rather than waited on,
   as ADR-0087 decided for the stream: a concurrent second use is refused
   at once, even if the first later fails.

## Consequences

- Deactivating, deleting or narrowing an assistant, revoking or expiring
  its token, deactivating a person, removing them from the workspace or
  making them a guest takes down every grant they made, on the next use.
- Every kind of capability follows the rule, because there is one
  authenticator; a kind with its own would not.
- An unrelated edit (a label, a key added, a promotion, a person's profile)
  keeps the grants: the trigger keeps the instant unless liveness changed.
- Of several concurrent uses of one single-use token, exactly one does
  anything; the others are refused before they read or write.
- Every single-use route now spends before the work, as the streaming
  upload already did, so a buffered upload's second use is refused while
  the first is in flight rather than after it.

## Alternatives rejected

- **Revoke the grants when the authority lapses** (a trigger stamping
  `revoked_at`): it decides at the lapse, not at the use, so a lapse that
  no event marks (an agent token's expiry) needs the read-time check anyway,
  and the two would be two implementations of one rule.
- **Check liveness now, and nothing about since when**: reactivation would
  revive every grant made before the deactivation.
- **Keep the check in the route gate**: the gate runs beside the redemption
  dependency, not inside it, and the 2.6.3 defect was exactly a gate and an
  authenticator answering one question differently.
- **ON DELETE CASCADE from the agent token to its grants**: the grant would
  vanish from the record; the flag keeps it and refuses it.
- **Check the boolean in each route and roll back**: one call site per route, each
  a place to forget it again, and the write would still run before the
  spend was known to fail.
- **A context manager around the work**: it keeps the work inside the
  routes, and it is still a thing a route has to remember to use; spending
  in the dependency leaves the route nothing to remember.

## Limits

- An agent credential's authority is read at the use. A use already in its
  transaction when the authority lapses completes: a streamed upload
  claimed before a deactivation lands after it.
- Instants are the database's `now()`, the start of each transaction. A mint
  in a transaction that started before a reactivation and committed after
  it would be dated before the reactivation; the mint itself needs the
  authority live, so the window is a transaction that both mints and
  overlaps a deactivate-reactivate pair.
- The application's role may still rewrite the identity columns of
  `agent_tokens` (its person, its assistant): `agent_token_authority_since`
  dates the token by its `created_at`, not by such a rewrite. No surface does
  it.
- Whoever runs SQL as the application's role can mint a capability, or
  clear `consumed_at`, so nothing here holds against such a caller; it
  holds against every path of the server.
- A second use refused while the first is in flight is not retried by the
  server: if the first fails, the caller retries with the same token.
