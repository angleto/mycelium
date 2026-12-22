# ADR-0108: A capability lives on the authority that minted it, and is spent where it is redeemed

Status: Accepted (2026-12-08; tasks 70138d5e and e80237da, project mycelium)
Relates to: the single-use and multi-use capability tokens (`mycelium_cap_`)
behind the `*_capability` MCP tools and the REST mint routes; amends the
minter check of migration 0015, and extends to every single-use route the
spend before the work that [ADR-0087](0087-an-upload-capability-streams-and-is-spent-before-the-bytes.md) decided for the streaming upload.

This record decides that a capability is honoured only while the authority
that minted it has been live without a break since the mint, read when the
capability is minted and when it is used, and that the database decides it
in one function every mint and every redemption goes through; and that a single-use capability is spent by the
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
   0117) states it; `authenticate_capability_token`, through which every
   redemption authenticates, calls it. There is no second copy: the Python
   `minter_authority` is gone, and the route gate takes the minter's scope
   from what authentication returns.
2. **Live, and since when.** `users`, `ai_assistants`, `memberships` and
   `agent_tokens` carry `authority_since`, the instant since which that
   source has been live, NULL while it is not: a person or an assistant
   while `is_active`, a membership while its role is above `guest`, the
   floor a mint asks, an agent token while it is not revoked. A trigger
   before every insert and update derives it from the row and overwrites
   whatever a statement writes; a CHECK ties NULL to the flag. The instant
   restarts when the source comes back (reactivated, promoted from guest,
   unrevoked, an expiry pushed out after it had passed), when a membership,
   an assistant or a token moves to another person or workspace, when an
   assistant loses a scope key, and when a token's scope, assistant or
   tenancy changes. The migration starts every live source at its own
   instant, not at `created_at`: no row records whether a source lapsed
   before it, so every grant minted before the migration is refused after
   it (the reasoning of decision 4, applied to the history no trigger saw).
3. **One function decides whether an agent credential authorises
   anything.** `agent_token_authority_since`: unrevoked, unexpired, its
   person active, its assistant (if bound) active, and since when all of
   that has held. The bearer's authentication asks it, and so does a
   capability for its minter.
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
   be emptied, the fact cannot. A CHECK says an id implies the flag. The
   migration fills the flag from the id; a grant whose minter was deleted
   before it reads as a person's and is refused as every grant minted
   before the migration is (decision 2).
7. **The mint needs the authority live, in its own transaction.** A
   trigger before every insert into `capability_tokens` refuses a row for
   which `capability_usable` does not hold, after taking FOR SHARE on the
   rows it reads: the person, the membership, the minter's assistant and
   its token. The bearer's authentication, in an earlier transaction, is
   not enough: a grant could be written while its assistant was off, and a
   reactivation dated by the start of its transaction would then precede
   it, so the grant outlived the inactivity it was minted in (verification
   of 2026-12-08). The locks make a change of that authority still in
   flight finish first: the mint judges what it committed. The refusal is
   401 `auth.token_invalid`, the answer the minting credential gets at its
   next authentication.
8. **The database says who minted and when.** The same trigger writes
   `created_at`, `minted_by_agent` and the minting token's id from the
   actor the session published (on REST and MCP, the presenting agent
   token), overwriting the statement: they are the terms the rule
   compares, and the statement must not choose them. The application used
   to resolve the minter itself, with a lookup under row-level security
   that could not see an account-wide credential acting outside its home
   workspace, nor one deleted after its bearer authenticated: both grants
   were written as the person's and outlived the assistant (verification
   of 2026-12-08). A session whose actor subject is no agent token (a
   credential deleted since it authenticated, or a capability being
   redeemed) is refused: a dead minter is not a person, and a capability
   delegates one action, never the power to delegate. A minter the
   statement names is kept only where it narrows the grant. A trigger
   before every update keeps what a grant is (person, workspace, action,
   resource, hash, mint instant, minter) and lets what it undergoes only
   narrow it: an expiry brought forward, a spend, a revocation, none of
   them undone; a write to anything else is ignored, as a direct write to
   `authority_since` is. The minter's id may only be emptied, by its
   token's deletion. The worker the grant writes as
   ([ADR-0115](0115-every-write-by-a-model-names-its-worker.md)) is part of
   what it is, and does not change either.
9. **Refused as invalid.** A grant whose authority lapsed does not
   authenticate: 401 `capability_token.invalid`, the answer its minter's
   own bearer gets, where a revoked minter used to be refused by the route
   gate with 403.
10. **Spent by the redemption, before the work, in its transaction.** The
   dependency that authenticates a single-use capability spends it
   (`capability_tokens.spend`) in the session the route then works in, so
   the spend and the effect commit together or not at all: an error
   halfway (a stale version, a diff that does not apply, a failure after
   the row is written) rolls the spend back and the retry finds the token
   valid. No route spends anything, so no route can forget to, or ignore
   that it failed.
11. **A spend that spends nothing raises.** `spend` returns nothing; it
   raises `capability_token.invalid`. The database decides: one UPDATE
   conditioned on `capability_usable` of the row, RETURNING the row it
   spent. A row another transaction holds is skipped rather than waited on,
   as ADR-0087 decided for the stream: a concurrent second use is refused
   at once, even if the first later fails.

## Consequences

- Deactivating, deleting or narrowing an assistant, revoking or expiring
  its token, deactivating a person, removing them from the workspace or
  making them a guest takes down every grant they made, on the next use;
  undoing any of these, by any write, brings none of them back.
- No grant is written while its authority is off. A mint concurrent with a
  change to that authority waits for the change to commit.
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
- **Check at the mint without the locks**: the check alone already refuses
  a mint while the authority is off in every committed view, but a mint
  racing a deactivation still in flight would be judged on the version
  about to be replaced, and hand out a grant dead on arrival. With the
  locks the answer the mint gives is the one the authority will have.
- **Check the boolean in each route and roll back**: one call site per route, each
  a place to forget it again, and the write would still run before the
  spend was known to fail.
- **A context manager around the work**: it keeps the work inside the
  routes, and it is still a thing a route has to remember to use; spending
  in the dependency leaves the route nothing to remember.

## Limits

- An agent credential's authority is read at the mint and at the use. A use
  already in its transaction when the authority lapses completes: a
  streamed upload claimed before a deactivation lands after it.
- Every instant the decision reads is the wall clock (`clock_timestamp()`),
  not the start of the transaction: a source restarts at the write that
  restarts it, and an expiry, of a grant or of its minter's token, is passed
  when the clock passes it. Dated by the start of the transaction, a
  reactivation or a narrowing that began before a mint and wrote after it
  was dated before the grant, and the grant outlived it; and a spend or a
  mint whose transaction began before an expiry and ran after it was
  accepted (both found by the capability theory and its check,
  2026-12-21). A grant is dated at the start of its own
  transaction, so a mint whose transaction started before a restart and that
  runs after it is dated before the restart, and is refused by its own
  check: a long transaction can be refused a mint it would have been granted
  in a fresh one. Refused, never admitted.
- The mint holds FOR SHARE on its person, membership, assistant and token
  until its transaction commits: an update of those rows (a deactivation, a
  role change, the token's `last_used_at`, written at most once a minute)
  waits for the transaction that minted, which on MCP is the tool call's.
- The triggers decide who minted a grant, when, and that it only narrows
  afterwards; they do not decide what a mint grants. Whoever runs SQL as
  the application's role can still mint, for a live authority, a capability
  no route would have minted, or publish another actor in its session
  before minting, so this holds against every path of the server and not
  against such a caller.
- Every grant minted before migration 0117 is refused after it, whoever
  minted it: a grant in flight at the deploy (at most an hour old) has to be
  minted again.
- A second use refused while the first is in flight is not retried by the
  server: if the first fails, the caller retries with the same token.
