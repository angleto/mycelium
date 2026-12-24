# ADR-0111: An uploaded file is stored as it came

Status: Accepted (2026-12-23, Angelo, task 925939e8, project mycelium,
branch 2.6). It replaces the proposal this number first held, never released:
storing an image without its metadata (task 18ed24d1), which the owner had
declined on 2026-12-10 and rejected again on 2026-12-23.
Relates to: [ADR-0087](0087-an-upload-capability-streams-and-is-spent-before-the-bytes.md)
(the streaming upload) and
[ADR-0088](0088-the-server-alone-decides-what-an-attachment-may-render-as.md)
(what an attachment may render as).

This record decides that Mycelium keeps the bytes a person uploads exactly
as they came, metadata included, and records why the rewriting of images
that was built for 2.6 was taken out before a release.

## Context

A photo taken with a phone carries EXIF: where it was taken, when, with what,
often a thumbnail. Mycelium stores an attachment, an avatar and an issuer's
logo as uploaded and serves them to the members of the workspace, metadata
included.

The proposal removed the metadata of every image before it was stored and
refused the images it could not clean, HEIC among them. The owner declined it
on 2026-12-10: they want the metadata kept, and upload an image without them
when they do not. The decision was recorded on the task and the work went on
regardless, up to the 2.6 line, though not into a release; on 2026-12-23 the
owner said it again. An uploaded file is the person's, and the hub does not
change it.

What the attempt measured supports the decision. Eight checks in a row each
found images it changed, refused or stored as files nothing opens, or a cost
without a bound: at the last one, a 4 MB JPEG made for the purpose took 34 s
of processor time, and a WebP every reader opened was stored as one none did.

## Decision

1. The bytes of an uploaded file are stored, copied between stores, given a
   new key and served as they came. Nothing strips metadata from them, turns,
   re-encodes or otherwise rewrites them.
2. A file is not refused for the metadata it carries. The limits that exist
   are of size, and of type where a type is needed (an avatar, a logo).
3. The type an attachment is stored under still comes from its name, the
   declared type and its first bytes, and what it may render as is ADR-0088's.

`api/tests/test_uploads_are_stored_as_they_came.py` holds the first two, by
session and by upload capability, into the database and into the object
store; the tests of `migrate_attachments` and `rekey_attachments` hold them
for the copies.

## Consequences

- What a person downloads is what they uploaded: its digest is the same.
- A photo keeps its position and the other metadata it had, and whoever may
  download it can read them. A JPEG logo is embedded in the invoice PDFs as
  it is, metadata included; a PNG's pixels are, without its metadata. This is
  accepted: a person who does not want them there removes them before the
  upload.

## Alternatives rejected

- **Removing the metadata of images on upload**, the proposal above: it
  changes a file that is the person's, and refuses files they can open.
- **Keeping the code behind a setting**: a second behaviour to keep correct
  for something nobody asked for.
