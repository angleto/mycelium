# ADR-0087: An upload capability streams on a streaming store, and is spent before the bytes

Status: Accepted (2026-12-02; Angelo chose this over exporting a personal
access token, task 31b52ece, project mycelium)
Amended by: [ADR-0108](0108-a-capability-lives-on-its-minters-authority-and-is-spent-where-redeemed.md),
which spends every single-use capability this way, in the redemption
dependency (`capability_tokens.spend` replaces `claim_before_work`).
Relates to: the single-use capability tokens behind
`upload_attachment_capability` and `download_attachment_capability`, and the
streaming upload route `POST /attachments/stream`.

This record decides that the single-use `attachment:write` capability an
agent mints opens the streaming upload route as well as the buffered one,
which route an agent is handed follows the deployment's store, and that on
the streaming route the token is spent before the body is read, without
waiting on a concurrent use.

## Context

Archiving voice recordings on notes (2026-12-02): an hour of audio is past
the buffered attachment cap of 10 MiB, which is about 35 minutes at 40 kbps.
Production runs the s3 store, so `POST /attachments/stream` existed and took
up to 512 MiB without buffering. It accepted only a bearer, so an agent
needed a long-lived personal access token in its environment to use it.
`upload_attachment_capability` always returned a multipart curl to the
buffered route, and reported the config default cap rather than the
workspace's effective one.

## Decision

1. `POST /attachments/stream` accepts a bearer or a single-use
   `attachment:write` capability. The capability must name the parent the
   query names (`note_id` xor `task_id`); a query naming neither or both
   matches no capability.
2. One function in the attachment service, `streaming_store()`, says whether
   the store streams. The streaming service refuses without it, and
   `upload_attachment_capability` reads it to hand out a raw-body curl
   (`--upload-file`, which curl does not read into memory) to the streaming
   route, or the multipart curl to the buffered one. `max_bytes` is the
   limit of the route handed out: the streaming cap, or the workspace's
   effective buffered cap.
3. On the streaming route the token is claimed before the body is read, in
   the request's transaction (`claim_before_work`). The claim skips a row
   another transaction holds, so a concurrent second use is refused at once.
   A failed upload rolls the claim back and leaves the token usable until it
   expires.

## Consequences

- An agent uploads up to the streaming cap with nothing but its session.
- A capability now authorises, on a streaming store, one upload of up to the
  streaming cap rather than the buffered one.
- A second use arriving while the first is still running is refused even if
  the first later fails; the caller retries with the same token.
- The streaming path decides the stored type with the same function as the
  buffered one, sniffing the first 8 KiB of the stream, and refuses
  everything that would make the row unwritable (control characters in the
  name, a malformed or over-long type) before a byte reaches the store. A
  failure after the bytes are stored deletes the object.
- The generated curl passes `--globoff`: curl expands `[]` and `{}` in an
  upload path after the shell has quoted it (measured with curl 8.14:
  `a{b,c}.mp3` uploaded `ab.mp3` and `ac.mp3`).

What this does not protect against, and where it stops holding:

- A stolen token, used before its owner within its lifetime (at most one
  hour), uploads one file of up to the streaming cap to the one note or task
  it names. Nothing here detects that the bytes came from someone else.
- A person demoted or removed after minting keeps what they minted until it
  expires: redemption runs as a member and does not re-read the membership.
  This holds for every capability route, not only this one.
- The streaming cap is a deployment setting; a workspace's own buffered cap
  does not lower it.
- An upload claims its token for as long as it runs, so a revoke during the
  upload finds the token spent and reports that; from the claim on, the
  upload belongs to whoever claimed it. Revocation and expiry are re-checked
  at the claim itself, so a revoke between authentication and claim holds.
- A failure of the commit, which happens after the service returns, leaves
  an object without a row. Only the failures before it are cleaned up.
- A streaming upload holds a database connection for as long as it runs,
  for a bearer as for a capability, and there is no deadline on reading the
  body. About as many slow uploads as the pool has connections stall a
  process. Bounding them is not part of this record.
- Whether an uploaded file can run as a page of the app is decided by the
  download route and the SPA, not here: ADR-0088.

## Alternatives rejected

- **Export a personal access token for the agent.** It works today with no
  code, and leaves a credential that does not expire in the agent's
  environment, which is what the capability tokens exist to avoid.
- **Make the multipart route write to the object store.** The multipart
  parser spools the body to a temporary file past a threshold, so the file
  would be written to the server's disk, which the streaming route exists
  not to do.
- **Spend the token after the stream, as the buffered routes do.** Measured:
  two concurrent uses of one token both streamed. The token is single-use
  only if it is spent before the work.
- **Claim with `consume`, which waits.** Measured: the second use waited
  1.5 s, the whole length of the first upload in the test, holding a
  connection, before being refused. A replayed token could park connections
  for the length of slow uploads.

**Amendment 2026-12-04 (task fb522a0b).** The context above says the
streaming route "took up to 512 MiB without buffering". In production it
took 12 MB: the edge nginx applied its server-wide `client_max_body_size 12m`
to `/api/attachments/stream` as to every other route, and answered an HTML
413 before the backend read a byte (measured with a 17 MB recording). It
also spooled the body to a temporary file in the frontend pod before
proxying it (observed on a 1 MB upload). The route now has its own exact location in
`docker/nginx.conf`, with no body cap (the backend's streaming cap is the
only one) and request buffering off. One edge remains outside this record:
an upload declared over the streaming cap with `Content-Length` usually
receives nginx's 502 instead of the backend's `ATTACHMENT_TOO_LARGE`,
because the backend closes the connection while nginx is still sending
(task e4b1371b).

**Amendment 2026-12-08 (task 18ed24d1, [ADR-0111](0111-an-image-is-stored-without-its-metadata.md)).**
A streamed body whose first bytes are an image is no longer streamed: it is
read whole, up to `attachment_max_bytes_ceiling`, cleaned of its metadata and
written as one part. Everything else streams as this record describes.
