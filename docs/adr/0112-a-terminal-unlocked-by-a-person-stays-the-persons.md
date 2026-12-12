# ADR-0112: A person's reserved act is signed with their passkey; no credential readable from a disk does one

Status: Proposed (2026-12-08; rewritten 2026-12-11 and 2026-12-12, task
6568cd4d). The form, a passkey on every act reserved to a person and on
every confirmation, with the timer no longer reserved, is Angelo's decision
in the task's comments of 2026-12-11 and 2026-12-12; this record stays
Proposed until he accepts the text.
Relates to: ADR-0084 (the person at the terminal), ADR-0066 and its
amendment (no MCP caller is the person; a model proposes, the person
confirms), ADR-0117 (stdio is a client of the server), ADR-0072 (the caller
classes), ADR-0083 (agent time), migrations 0077 (`person_confirmations`),
0086 (`passkeys`, `passkey_challenges`) and 0087 (`step_ups`).

Some acts are reserved to a person: administering credentials, members and
workspaces, deciding, resolving an escalation, setting a budget, correcting
time, writing a protected note, messaging an agent's session. A model is
refused them, or proposes them for the person to confirm (ADR-0066). The
second and third verifications of task 6568cd4d measured that "a person"
meant "a request carrying the person's session": the session a terminal is
unlocked with, stored in `~/.config/mycelium/terminal`, confirmed a model's
proposal, and then set a task's budget directly over REST. The web app's
session is no better placed: it is a bearer kept in the browser's
`localStorage`, a file in the browser's profile. On a machine where a model
runs as the person's user of the operating system, each is a string the
model reads and sends. This record decides what a reserved act needs
instead.

## Context

What a model running as the person's OS user reaches, measured on 2.6
(Linux 6.12, the Debian machine of the test database; the first four rows
at 8d8d3452, the last two at b44ec976):

| what | measured |
|---|---|
| the terminal's session | `~/.config/mycelium/terminal`, mode 0600, readable by every process of the user |
| `kernel.yama.ptrace_scope` | `0`: a process of the user may trace any other, the unlocked shell included |
| tmux | the server's socket is the user's: any process of the user can `send-keys` into an unlocked pane |
| a Claude Code agent's shell | no controlling terminal: the CLI acts with the agent token (ADR-0084) |
| the web app's session | `Authorization: Bearer` from `localStorage` (`web/src/api/client.ts`, `web/src/auth/session.ts`); no cookie and no CSRF token in the API |
| a terminal's session at `/auth/login` | marked by a `terminal` flag the client sends: the server cannot tell a terminal's session from the web's |

So no session the server issues, and no mark on one, separates the person
from a model that reads the person's files: the server cannot check what a
client declares, and an HttpOnly cookie would only move the string from
`localStorage` into the cookie store of the same profile. What a model on
the machine does not reach is a private key that never leaves an
authenticator, used only after the person verified themselves to it.

## Decision (proposed)

**An act reserved to a person runs only in a request their passkey signed
for, with user verification.** A session alone, the terminal's or the web
app's, does none; an agent credential is refused before it gets that far,
or proposes (ADR-0066). Reads stay on the session.

### Passkeys

A person registers them from the web app (Settings, Passkeys), more than
one, and revokes any. The server keeps, per passkey, the authenticator's
attested credential data (credential id and public key), the counter of the
last assertion accepted, a name, when it was registered and last used. The
first passkey is registered with the person's password as well as their
session, since there is none yet to sign with; a wrong password counts as a
failed login, with its lockout. Every later one is added in a request a
passkey the person holds approved, and so is revoking one.

The relying party is the deployment's web origin, `frontend_base_url`: its
host is the RP ID and its origin the only one an assertion is accepted
from, read from the configuration and never from the request's Host
header. The WebAuthn checks (origin, RP ID hash, the user-present and
user-verified flags, challenge, signature) are `fido2`'s (python-fido2
2.3); the counter, the single use, the expiry and the binding to the act
are this repository's (`services/passkeys.py`).

### What is reserved

Two declarations, each checked by a test that derives its set rather than
listing it:

- **Routes.** Every route of the REST map that is `HUMAN_ONLY` and writes
  (`route_scopes.step_up_reserved`), except the ones in
  `route_scopes.STEP_UP_EXEMPT`, each with its reason: logging out,
  refusing a pending login, grant or proposal, the confirmation and
  approval routes (they carry their own signature), rendering a PDF (a
  read sent as POST), and registering the first passkey. The test sends
  every one of them with the terminal's session alone and requires each to
  be held.
- **Acts decided in a service**, on routes an agent may also call, through
  one function, `caller.require_person_act`: resolving an escalation,
  directly or by the move that ends a waiting task's work; a task's budget
  and escalation threshold; deciding and revoking a decision; taking a
  person off as a task's verifier; correcting or deleting a time entry;
  messaging an agent's session and asking it to close, and marking
  sessions seen; editing or resolving an instruction a person gave an
  assistant; writing a protected note or one of its parts; editing a
  workflow. A model is refused each, as before; a person does each only in
  an approved request. A test finds every caller of the function, and of
  the step-up's own check, in the code and requires each to name the test
  that attacks it, at the service where the route gate would hide it.
- **A close that skips the agent's check.** A model closes work only as
  its checker (ADR-0072, amended by ADR-0102). A person's close is the
  other way in, the person's decision, and it skips that check. When the
  task names no person as its verifier, that decision is reserved: with
  the terminal's session alone a model on the person's machine closed its
  own work unchecked (fourth verification of task 6568cd4d). A person who
  named themselves the verifier asked to do the check, and closes with
  their session as before. The system closes on the rules a person set,
  and is not asked.
- **An act on a task an escalation keeps waiting.** While an escalation
  waits, a model may not take the task out of the person's hands: move it,
  delete, archive or restore it, open a new round, change its project, take
  it or extend a possession of it (ADR-0104, `escalations.assert_not_waiting`
  and the triggers beside it). Each of those acts is then the person's
  decision, and their session alone does not do it: it runs only in an
  approved request (fourth verification of task 6568cd4d, F2, decided by
  Angelo). Editing the task's other fields, its description included, is
  not one of them, for a person as for a model.

The timer is no longer reserved. Starting, stopping, pausing and resuming
are an agent's too, on its own worker's timer (ADR-0083): for an agent,
pausing ends the worker's entry and resuming starts the next one from it,
so its time stays a set of whole intervals that the elapsed union reads.

### Holding an act, and approving it

A request that does a reserved act without an approval is not run. The
server keeps the act (`step_ups`, migration 0087): the method, the path
with its query, the headers that decide where and as what it runs
(`X-Workspace-Id`, `X-Admin-Mode`, `X-Workspace-Role`), the content type,
the digest of the body as received (a form is spelled one way whatever its
boundary) and the digest of all of it. It answers 403 `step_up.required`
with the row's id, `approve_url` (`{frontend_base_url}/step-up/{id}`, valid
for `step_up_ttl_seconds`, 600) and the WebAuthn options.

The body itself is not kept as received. The row keeps what the page
shows: the whole body, with every credential in it taken out (a field
whose name ends in secret, token, password, key and the like loses its
value, and any other string loses what has the shape of a credential, by
the rules of `mycelium_core.redact`). No secret is returned (ADR-0023),
and the page is a read any holder of the session does; the client sends
the body again, and the signature covers its digest. A body the page
cannot show whole, over the cap (a note body's, `note_body_max_bytes`,
plus 64 KiB of envelope) or not text, is refused with `step_up.unshown`
and never held: what the person does not see is not offered to sign. The
row loses the body when its act is spent, and the worker deletes rows a
day past their expiry.

What the passkey signs is `sha256("mycelium.step-up.v1\0" ‖ nonce ‖ row id
‖ person id ‖ act digest)`, computed again from the row when the signature
comes back (`POST /step-up/{id}/approve`). The approval page shows the act
from the same row, so what the person approves is what runs. The request
that then names the row in `X-Mycelium-Step-Up` and carries the same act
spends it, in a transaction of its own, and runs; the same request again,
another body, another workspace or another person's row is held anew.

Two ways to one row:

- **In the web app** the person clicked the act: the app asks the
  authenticator at once, approves and sends the request again.
- **From a terminal**, or a remote machine over SSH, or anything else that
  cannot reach a passkey: the CLI prints the link and waits; the person
  opens it on any device where they are signed in, reads the act and
  approves it; the CLI sends the request again.

A confirmation of a model's proposal (ADR-0066) is the same signature over
a different object: `POST /confirmations/challenge` and `/confirm` bind the
nonce to the proposal, the person and the digest of what the confirmation's
page shows (`person_confirmations.shown`), and the act the proposal names
then runs as an approved request, without a second signature.

A person may have at most `step_up.LIVE_MAX` (20) acts waiting: a model
looping on a refusal writes no more rows than that.

### stdio

The stdio MCP server is a client of the server with an agent token
(ADR-0117), so a model on stdio proposes and never holds an act. It refuses
to start with a database credential in its environment, or in a `.env` of
the directory it was started in, which the model it serves reads.

## Limits

- **A person who loses every passkey does no reserved act and confirms
  nothing.** There is no recovery: the password, TOTP and mail are channels
  a model on the machine reaches. The password registers a first passkey
  only for a person who has none, which is not the case of someone who
  lost theirs; a recovery path that does not reopen the hole is not
  designed here.
- **The person's own click and a model's request look the same** until the
  person reads the act. A model that asks for an act and sends the person
  the link is asking for it in the open; the page shows the act, the
  workspace and the body, but a path's ids as ids.
- **Every reserved write is a touch of the authenticator.** Saving a
  protected note or messaging a session asks for one each time. Delegating
  a class of acts to an agent, approved once, is task 8a35f199; approving
  several waiting acts with one touch is task c1c6251f.
- **A credential is shown as `[redacted]`**, so the person approves a key
  they typed without reading it back; a field named like a credential that
  is not one is hidden too.
- **A body over a note's cap plus 64 KiB, or not text,** is refused, not
  held: such an act cannot be done from a session that needs the
  approval page.
- **A route that streams its body** is not kept unless it is a reserved
  route; a service that reserves an act on such a route answers
  `step_up.undeclared` instead of holding it. None does today.
- **A model that drives the person's browser** while the person unlocks the
  authenticator for something else could have it sign an act of its
  choosing. User verification makes each signature a gesture of the person;
  the platform shows the site asking, not the act.
- **Synced passkeys** keep no counter (0 each time): for them a copied key
  is caught only by the challenge being single use.
- **Attestation** is not asked (`none`): any authenticator the browser
  offers is accepted, a software one included.

## Alternatives rejected

- **A passkey on the confirmation only** (this record's text of
  2026-12-11). The third verification set a budget over REST with the
  terminal's session: a holder of the session skips the proposal.
- **A web session in an HttpOnly cookie, with CSRF.** It moves the string
  from `localStorage` to the cookie store of the same profile, which the
  model reads as the same OS user.
- **Keeping the terminal the person's and relying on the OS** (the first
  text of this record), or treating the terminal as mediated. Both leave
  the web app's bearer, which is as readable.
- **A one-time code by mail or TOTP.** The mailbox and the TOTP secret are
  often readable on the same machine, and a code is not bound to the act.
- **Signing a step-up for a time window** rather than for one act. Within
  the window a session alone does every reserved act again; the delegation
  of task 8a35f199 is the narrow form of that, to a named agent and a named
  class of acts.
