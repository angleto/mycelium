# ADR-0137: An access token ends with its session, and a password reset ends them all

Status: Proposed (2026-12-26; task 8fe7ee83). Relates to
[ADR-0084](0084-the-person-at-the-terminal.md), the session with a deadline, and
[ADR-0128](0128-a-failed-login-slows-the-unrecognised-client.md), the password login.

This record decides when a person's access token stops being accepted, which sessions a
password reset closes, and what it leaves open.

## Context

A login gives two tokens: an access token, signed and good for an hour, and a refresh token,
good for 90 days from its last use, which is spent for the next pair. The refresh tokens of one
login are a family, and a family is what the server calls a session.

Measured on 445d4774:

- a password reset left every session open: the refresh token given before it renewed (200) and
  the access token was accepted (200). Whoever had copied a session kept it for as long as they
  used it, and a reset is what a person does to put somebody out;
- an access token outlived its session in the other two ends as well. Logout revoked the token it
  was called with and closed the family, and a refresh token used twice closed the family too;
  any other access token of that session was accepted until its hour was over.

## Decision

1. **An access token names the refresh token given with it** (`rid`), and is accepted while that
   row is not revoked. Closing a session revokes every row of its family, the spent ones too, so
   one rule covers logout, theft and reset. It is decided in one function,
   `require_open_session`, for every route that takes a person's bearer.
2. **A password reset closes every session of the account**, the one it was asked from included.
   Account and families are held in that order. A renewal in flight either finishes first and is
   closed, or finds itself closed; a login that read the old password reads it again while it
   holds the account, and opens nothing.
3. **A token that names no refresh token is refused** with the same 401 as an expired one. Those
   are the ones given before this change, at most an hour old.
4. **A client renews the session on a refusal that is about the token**, and sends the request
   again once: the server had turned the token down before doing anything. It reads that from the
   code of the answer (`auth.token_invalid`, `auth.token_revoked`, `auth.token_no_sub`), and the
   page and the terminal have the same codes, held to the server's by a test. Every other 401 is
   about what the request says and is not sent again: the page renewed on any, but for a list of
   routes, and a wrong code to turn the second factor off went twice, two attempts for one
   (measured on 30c94085, task 94ff5299). A 401 with no code is not the server's, which gives
   each its own (so did 2.6.19), but a proxy's: the page then goes by the token's date, and the
   terminal has already renewed by it before sending. A session is forgotten only when the server
   refuses the renewal, with a code; a restart, a 429 or a proxy's page leaves it. An unlocked
   terminal whose session has ended says so and to unlock again.
5. **The credentials of agents and the connected apps stay.** They are the person's work, running
   where nobody is watching, and closing them would stop it. A mail to the address confirms the
   change, says that they stay, and where to see and remove them.

## Consequences

- No statement more for a request: the check of the revoked tokens and this one are one query,
  two look-ups by primary key.
- What a person has open on other devices asks them to sign in after a reset.
- A stream already running when the session closes ends at its next request, not before.
- Whoever had got in may have made an agent credential, and a reset does not remove it. The mail
  is the only thing that says so.

## Rejected

- **An instant on the account, before which no token is good.** It needs a column, covers a reset
  and not the other two ends, and an access token carries its time in whole seconds: one given in
  the second of the reset is refused or accepted wrongly, and two servers do not share a clock.
- **The family in the token, and a query for an open row of it.** For a family of 2,000 rotations
  among 100,000 rows PostgreSQL read the whole table to say it was closed: 22 ms for each request.
- **A shorter life for the access token.** It narrows the time and closes nothing.
- **A list of the routes whose 401 is not about the token.** The page had one, of four routes, and
  the two of the second factor were not in it: every new route has to be remembered.
