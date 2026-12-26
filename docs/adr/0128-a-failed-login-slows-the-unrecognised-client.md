# ADR-0128: A failed login slows the unrecognised client, never locks the account

Status: Accepted (2026-12-18, by Angelo in session; proposed the same day; task 199d282a, project mycelium, branch
login-delay, on top of task 00e6eb46's per-origin throttle). Replaces the
account lockout ported with the W1b auth hardening, which no record decided;
relates to [ADR-0024](0024-workspace-user-facing-tenant-name.md), under which
that port happened.

This record decides how failed password logins against one address are
bounded, how the owner of the address keeps getting in while somebody else
fails against it, and what an unknown address answers.

## Context

Public signup opened on 2026-12-18, and with it the login form became worth
attacking. Task 00e6eb46 bounded every open `/auth` route per network origin;
that bound sees one origin at a time, so a source spread over many origins
still reaches one address as often as it likes. Beside it stood the W1b
account lockout, measured in `services/auth.py` at 2.6 a0994649:

- five failures locked the account for 900 s, and the right password was then
  refused with 423 `auth.account_locked`: anyone who knew an address could keep
  its owner out with five requests every fifteen minutes, from any origin;
- `/auth/refresh` refused with the same 423, so the lock also ended the
  owner's sessions already open;
- the lock existed only for addresses with an account: the sixth attempt on a
  known address answered 423 and on an unknown one 401, which told an attacker
  which addresses were registered;
- `/auth/login-mfa` charged a wrong second factor nothing: with the password,
  codes could be tried bounded only by the origin budget.

NIST SP 800-63B 5.2.2 requires consecutive failed attempts on an account to be
limited to at most 100, and lists waits, challenges and trusted devices as the
ways to do it without letting the limit be turned against the subscriber.

## Decision

1. **Every password attempt is charged before the password is checked, to the
   address typed.** The charge is admitted atomically under a row lock, so a
   burst of parallel attempts cannot pass together; a login that issues a
   session clears it. The bucket is the address as typed, whether an account
   has it or not, and an unknown address spends the same hash comparison as a
   known one: both answer the same sequence.
2. **The schedule slows, it does not lock.** The first 5 attempts are free;
   each later one sets a wait of 30 s x 2^(n - 5) before the next, at most
   900 s, answered with 429 `auth.login_delayed` and the seconds left. At 100
   the unrecognised client is refused with 429 `auth.login_needs_known_device`
   until the address signs in from a trusted device or its password is reset.
   The count is forgotten 30 days after its last charge.
3. **A trusted device is charged apart.** Whatever opens a session on a client
   (a password login, a signup, the link mailed to the address) hands it a
   device token (`device_trust`: the account, a nonce, an HMAC under a key
   derived from `jwt_secret`). A client that presents a token of the account
   the address belongs to is charged to its own bucket on the same schedule,
   so an attacker filling the address's count slows every unrecognised client
   and none of the owner's devices. The token grants nothing without the
   password; a token of another account, or one that does not verify, is no
   token. A device that reaches the limit on its own count is charged to the
   address from then on, like a client without a token, until a session or a
   new password gives it its own count back.
4. **A wrong second factor is a failure.** The attempt is charged before the
   password, and only a session clears it, so `/auth/login` with the right
   password on an account with a second factor clears nothing either.
5. **An open session is not touched.** Failures on the address are somebody
   else's attempts; refresh no longer looks at them.
6. **A password reset clears the address and the account's devices**, which is
   the owner's way back once the limit is reached. A device's bucket is named
   with the password in force, so the new password starts it afresh.
7. **A code to turn the second factor off is an attempt like a login's.** It is
   charged to the same count, before the code is looked at, by the device
   presented or else by the address; the refusal for the wait compares nothing.
   Unlike a login, a right code clears nothing.

The web form and the CLI keep the token they receive, one per address (per
server and address for the CLI, in its state directory, readable by the user
alone), and send it with the next login to that address and with a code that
turns its second factor off.

## Consequences

- Nobody else's failures slow a device that signed in before: there the owner
  waits only for their own, at most 15 minutes. The one exception: a device
  with 100 failures of its own, while somebody else has filled the address,
  is refused until the password is reset. On a new device during an
  attack they wait like the attacker, at most 15 minutes per attempt, and past
  the limit reset the password.
- The reset depends on a mail, and the mails to one address are bounded too
  (task 00e6eb46): whoever names the address can spend that budget, and a
  person past the limit on a new device then waits up to an hour for a link.
- An attacker spread over many origins gets about a hundred guesses a day
  against one address (the schedule reaches 100 in about 23 hours), then none
  from an unrecognised client.
- `users.failed_login_count`, `users.locked_until`, `LockedError` and the 423
  answer are gone (migration 0107). Locks in force at the migration are lost,
  on purpose.
- The state lives in `auth_login_failures`, keyed by SHA-256 digests: no
  address is stored in clear, and a row lives at most 30 days past its last
  charge.
- Rotating `jwt_secret` voids every device token at once; those clients fall
  back to the address's schedule until their next login.

## Amended 2026-12-19

Points 3 and 6 as first written could leave the owner out, as the verifier
measured at 8fa24afb. The reset cleared the address and not the devices, and a
device at its own limit was refused while the same login without its token was
admitted. A session opened by signing up or by the mailed link gave no token,
so that client's first password login was a stranger's. The text above is the
corrected decision.

## Amended 2026-12-26

Point 7 is new (task 94ff5299). `/mfa/disable` asks for a code so that whoever
holds somebody else's session cannot lower the account's security, and it
counted no wrong one: thirty in a row were compared on 0761f71f, each with the
ten backup codes and their slow hash, about two seconds of processor a request,
while the login refused the sixth attempt.

The count is the login's and not one of its own, so that neither route gives
new guesses to who has spent the other's. The consequence is accepted: codes
tried with a stolen session slow the unrecognised clients of that address, as
failed logins do, and the owner still signs in from a known device or after the
wait. The device is presented here too, because without it whoever names an
address could keep its owner from turning the second factor off.

A right code clears nothing because a session is enough to set up a second
factor of one's own: turning it on and off would have given five more guesses
at the password each time. `/mfa/activate` is not charged: its caller has just
been given the secret, and there is nothing to guess.

## Alternatives rejected

- **Keep the lock, shorten it.** Any lock keyed on an address is a denial an
  attacker aims at a person by naming them; a shorter one only costs the
  attacker more requests.
- **A wait on the address alone, without trusted devices.** The attacker
  renews the wait with one request each time it ends, so the owner is as shut
  out as under a lock.
- **Waiting server-side before answering (tarpit).** It slows a sequential
  attacker only; a parallel one waits in parallel, and each wait holds a
  worker and a connection.
- **A challenge (CAPTCHA or proof of work) past the free attempts.** It works
  on the web and costs the CLI and every agent client a solver; it buys
  nothing the trusted device does not already give the owner, and it still
  lets a paying attacker through.
- **Charging the attempt after the password check.** A burst of parallel
  attempts all pass before the first failure is written; measured by
  `test_a_parallel_burst_gets_no_more_than_the_free_attempts`.
