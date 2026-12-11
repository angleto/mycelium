# ADR-0112: A confirmation is signed with the person's passkey; no credential readable from a disk confirms

Status: Proposed (2026-12-08, rewritten 2026-12-11, task 6568cd4d). The
form, a second factor, is Angelo's decision in the task's comment of
2026-12-11; this record stays Proposed until he accepts the text.
Relates to: ADR-0084 (the person at the terminal), ADR-0066 and its
amendment (no MCP caller is the person; a model proposes, the person
confirms), ADR-0117 (stdio is a client of the server), ADR-0072 (the caller
classes), migrations 0077 (`person_confirmations`) and 0086 (`passkeys`,
`passkey_challenges`).

A model proposes an act reserved to a person, and the person confirms it
(ADR-0066). The second verification of task 6568cd4d measured that the
confirmation was a request any holder of the person's session could send:
the session a terminal is unlocked with, stored in
`~/.config/mycelium/terminal`, confirmed a model's own proposal. The web
app's session is no better placed: it is a bearer kept in the browser's
`localStorage`, which is a file in the browser's profile. On a machine where
the model runs as the person's OS user, each of these is a string the model
can read and send. This record decides what a confirmation needs instead.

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

So no session the server issues today, and no mark on one, separates the
person from a model that reads the person's files: the server cannot check
what a client declares, and an HttpOnly cookie would only move the string
from `localStorage` into the browser's cookie store, in the same profile.
What a model on the machine does not reach is a private key that never
leaves an authenticator, used only after the person verified themselves to
it.

## Decision (proposed)

**A confirmation carries a WebAuthn assertion of the person's passkey, with
user verification; nothing else confirms.** Not the terminal's session, not
the web app's bearer, not an agent token, not a password.

- **Passkeys.** A person registers them from the web app (Settings,
  Passkeys), more than one, and revokes any (`DELETE /passkeys/{id}`, which
  deletes the row). The server keeps, per passkey, the authenticator's
  attested credential data (credential id and public key), the counter of
  the last assertion accepted, a name, when it was registered and when it
  was last used. Registering asks for the person's password as well as
  their session, so a session read from a disk does not register a key its
  reader holds; a wrong password counts as a failed login, with the same
  lockout.
- **The challenge.** `POST /confirmations/challenge` issues one for a
  proposal: a random nonce, stored, used once, valid for
  `passkey_challenge_ttl_seconds` (300). What the authenticator signs is
  `sha256("mycelium.confirmation.v1\0" ‖ nonce ‖ confirmation id ‖ person
  id ‖ shown)`, where `shown` is the digest of what the confirmation's page
  shows: the act, its arguments' digest, and every argument in the
  person's words with the objects it names by their titles
  (`person_confirmations.shown`). The server computes it again when the
  assertion comes back, from what it holds then: an assertion confirms
  neither another proposal nor the same one if its page would now read
  differently (an object renamed, say).
- **The verification.** `POST /confirmations/confirm` refuses without an
  assertion: `confirmation.passkey_none` (403) when the person has no
  passkey, saying to register one in Settings, Passkeys;
  `confirmation.passkey_missing` (403) when they have one and none was
  sent. With one, the server spends the challenge in a transaction of its
  own (a refused attempt spends it too), then checks the signature, the
  origin, the RP ID hash, the user-present and user-verified flags, and the
  counter, which must move past the last one accepted unless the
  authenticator keeps none (0 each time). Only then come the checks of
  ADR-0066: the arguments' digest and the state of the objects.
- **The relying party** is the deployment's web origin,
  `frontend_base_url`: its host is the RP ID and its origin the only one an
  assertion is accepted from. Read from the configuration, never from the
  request's Host header.
- **The library** is `fido2` (Yubico's python-fido2, 2.3): its
  `Fido2Server` parses CBOR and COSE and checks origin, RP ID, flags,
  challenge and signature; the counter, the single use, the expiry and the
  binding are this repository's. The alternative measured, `webauthn`
  (py_webauthn 3.0.1), checks the counter itself but requires
  `cryptography>=49` and `pyOpenSSL`, a major bump of a dependency every
  service loads; `fido2` runs on the `cryptography` 48 already locked. In
  the web app, `navigator.credentials` (`web/src/lib/webauthn.ts`).

## The other acts reserved to a person, from the terminal

This task does not change them. What the person does from an unlocked
terminal with its session, as measured at 8d8d3452 and not measured again
for this rewrite: the person's timer (`timer start`, `stop`, `pause`,
`resume`, `entry edit`, `entry rm`), `task decide`, `revoke-decision`,
`resolve`, `budget`, `workflow threshold`. They still run on the session
alone, so a model that reads `~/.config/mycelium/terminal`, traces the
unlocked shell or types into its pane does them as the person. ADR-0084's
checks (a controlling terminal, the session id stored at unlock, the parent
shell) keep a model that is not pretending on the agent token; against one
that is, what holds is the machine's: `kernel.yama.ptrace_scope` at 1 or
more, and an agent sandbox that denies reads of `~/.config/mycelium/` and
connections to the tmux socket. Whether these acts too ask for a passkey is
left open here.

## Limits

- **A person who loses every passkey does not confirm.** There is no
  recovery: no fallback to the password, to TOTP or to a mail, since each
  of those is a channel a model on the machine reaches, or would make the
  passkey optional. Registering a new passkey needs only the session and
  the password, so a person who still has a session registers one and goes
  on; a recovery path that does not reopen the hole is not designed here.
- **A model that drives the person's browser** while the person unlocks the
  authenticator for something else could have it sign a challenge of its
  choosing. User verification makes each signature a gesture of the person,
  and the platform shows the site asking; it does not show which proposal.
- **Synced passkeys** keep no counter (0 each time): for them a copied key
  is not caught by the counter, only by the challenge being single use.
- **Attestation** is not asked (`none`): any authenticator the browser
  offers is accepted, a software one included, provided it is registered
  with the password.

## Alternatives rejected

- **A web session in an HttpOnly cookie, with CSRF.** It moves the string
  from `localStorage` to the cookie store of the same profile, which the
  model reads as the same OS user; and the server would still tell that
  cookie from a terminal's only by something the client sends.
- **Keeping the terminal the person's and relying on the OS** (the first
  text of this record). It leaves the confirmation to whoever reads the
  session file, which is what the verification did.
- **A one-time code by mail or TOTP.** The mailbox and the TOTP secret are
  often readable on the same machine, and the code is typed into a page a
  model can drive; a passkey's private key is not readable at all.
