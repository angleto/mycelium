# ADR-0111: An image is stored without its metadata, and the stores accept nothing else

Status: Proposed (2026-12-08, task 18ed24d1, project mycelium, branch 2.6).
Relates to: [ADR-0087](0087-an-upload-capability-streams-and-is-spent-before-the-bytes.md)
(the streaming upload, which this changes for images),
[ADR-0088](0088-the-server-alone-decides-what-an-attachment-may-render-as.md)
(what an attachment may render as, decided from the stored type this now
derives from the content of an image).

This record decides that every image reaches storage without its metadata,
that the place this happens is a type the stores and the image columns
require rather than a step each caller remembers, and which image formats
are refused because they cannot be cleaned.

## Context

A photo taken with a phone carries EXIF, and EXIF carries the position where
it was taken, the device, the time, often a thumbnail with its own copy of
the same. On 2026-12-06 nothing in `core`, `api` or `mcp` touched it: an
attachment was stored as uploaded and served to every member of the
workspace, and the avatar and the issuer logo the same way. Reportlab embeds
a JPEG's bytes as they are, so a logo's EXIF also went into every invoice PDF
sent to a client.

The bytes of an image reach storage through these routes, all measured on
8d8d3452:

| route | writer |
|---|---|
| `POST /tasks/{id}/attachments`, `POST /notes/{id}/attachments` (a person, or an agent with an `attachment:write` capability) | `services.attachments.add_attachment` |
| MCP `upload_attachment` (base64) | `add_attachment` |
| Telegram voice notes | `add_attachment` |
| `POST /attachments/stream` (bearer or capability) and the connector sync of recordings | `services.attachments.stream_attachment` |
| `POST /auth/me/avatar` | `services.users.set_user_avatar` |
| `POST /issuer-profiles/{id}/logo` | `services.invoice.set_issuer_logo` |
| `migrate_attachments`, `rekey_attachments` (maintenance) | `AttachmentStore.put` with bytes already stored |

There is no server-side thumbnail or other derivative, and no inbound email
or import path that stores an attachment. Before this record the bytes were
read before storage only by the optional libmagic sniff and, for avatars and
logos, by reportlab's decode check.

## Decision

1. `mycelium_core.storable` is the only place that mints `StorableBytes`
   (a `bytes` subclass) and `StorableStream`. `AttachmentStore.put` and
   `stream_put` take those types, and the three columns that hold image
   bytes (`attachments.data`, `users.avatar_data`,
   `issuer_profiles.logo_data`) are a `StorableBinary` that refuses
   anything else at flush time. The type checker refuses plain bytes at the
   call site; the stores and the column refuse them at run time.
2. What the bytes are is read from their first bytes, never from the name
   or the declared type. JPEG, PNG (APNG included), WebP (animated included)
   and GIF are rewritten at the container level: the segments, chunks or
   blocks that carry pixels and colour are copied verbatim and everything
   else is dropped, which removes EXIF (with GPS, MakerNote and the embedded
   thumbnail), XMP, IPTC, comments, PNG text chunks and `eXIf`, WebP
   `EXIF`/`XMP` and their header flags, GIF comment and application
   extensions, JPEG MPF images and anything after the end of the image. The
   pixels are not decoded, so they are unchanged, and a clean file comes
   back byte for byte.
3. When EXIF orientation is 2 to 8 the image is decoded, the orientation is
   applied to the pixels and the image is encoded again (JPEG with its own
   quantisation tables, WebP lossless when it was), and the result must pass
   the same container walk with nothing to drop, or the request fails as an
   internal error.
4. The ICC profile is kept: it is colour data, and dropping it shifts the
   colours of a wide-gamut photo.
5. HEIC/HEIF, AVIF, TIFF (camera raw formats included), JPEG XL and JPEG 2000
   are refused with `attachment.image_format_unsupported`. They carry the same
   metadata, there is no rewriter for them here, and storing them opaque
   would store the position.
6. An image whose container cannot be walked is refused
   (`attachment.image_unreadable`), never stored opaque: a truncated JPEG still
   has its EXIF at the start.
7. A canvas over `attachment_image_max_pixels` (50 million, read from the
   header before anything is decoded) is refused
   (`attachment.image_too_large`), and so is a rotated animation whose frames
   total more. A streamed image is held whole to be cleaned, so it is
   bounded by `attachment_max_bytes_ceiling`, not by the streaming cap.
8. The stored type of an image is the type of its content, and the size
   recorded is the size of what was stored.
9. The maintenance commands write through `storable` like an upload: a
   legacy image they move is cleaned and its row's size and type follow; one
   that would be refused today stays where it is and is reported.

## Consequences

- A JPEG named `notes.txt` is cleaned and stored as `image/jpeg`.
- A second upload of the same picture stores the same bytes as the first.
  There is no deduplication by content hash in the system to keep
  consistent; the API's idempotency keys hash the request, not the stored
  bytes.
- Pillow becomes a direct dependency of `mycelium-core`, pinned to the
  release this was measured against (it was already installed through
  reportlab).
- A rotated JPEG loses a generation of quality; an upright one loses none.

What this does not protect against, and where it stops holding:

- Metadata of formats that are not images: GPS in a video, an author in a PDF
  or an Office document, a photo embedded in a PDF or a ZIP. An ICO whose
  entries are PNGs with text chunks and an SVG's `<metadata>` are stored as
  they came.
- What the pixels show.
- The ICC profile's description, which can name a device model.
- Rows and objects stored before this record, except those the maintenance
  commands move. Cleaning them in place, and deciding what to do with a
  stored HEIC, is not part of this record.
- A 16-bit-per-channel RGB PNG with an orientation is reduced to 8 bits when
  it is rotated (Pillow decodes it as 8-bit); an upright one is untouched.
- Past 50 million pixels nothing is stored; the limit is a deployment
  setting.

## Alternatives rejected

- **Decode and re-encode every image.** One code path, and the encoder's
  output is all that remains, but every upload of a JPEG loses a generation
  of quality, the bytes change on every pass so a re-upload never matches,
  and a 12-megapixel upright photo costs a decode and an encode instead of a
  copy (measured below).
- **A function every caller must call.** The defect this replaces was
  exactly a step nobody called; a type the sink requires cannot be
  forgotten by the next caller.
- **Store HEIC and the other formats opaque.** Phones produce HEIC, so it is
  the format most likely to carry a position.
- **Convert HEIC to JPEG.** It needs a HEIF decoder (`pillow-heif`, which
  ships libheif and, for encoding, x265), a dependency and a licence review
  that are a decision of their own.
- **An option to keep the metadata.** No case for it exists yet.

## Measurements

Latency of `make_storable`, Pillow 12.2.0, one core of the development
machine, median of five runs (three for 48 MP):

| image | path | in | stored | median |
|---|---|---|---|---|
| JPEG 12 MP, upright | container walk | 7.23 MB | 7.23 MB | 8 ms |
| JPEG 12 MP, orientation 6 | decode, rotate, encode | 7.23 MB | 7.23 MB | 299 ms |
| JPEG 48 MP, orientation 6 | decode, rotate, encode | 29.4 MB | 29.4 MB | 1.31 s |
| PNG 8 MP, upright | container walk | 12.4 MB | 12.4 MB | 5 ms |
| PNG 8 MP, orientation 6 | decode, rotate, encode | 12.4 MB | 21.0 MB | 3.59 s |

The images are noise blended with a two-tone picture, the worst case for
both encoders; the rotated PNG grows because Pillow's default compression
differs from the level the input was written with. Every input carried GPS,
a MakerNote and a thumbnail with GPS of its own, read by ImageMagick
`identify` (`exif:GPSLatitude=45/1,4/1,1234/100`); every output read by the
same tool had no EXIF property at all and its dimensions transposed where
the input was rotated. Decoding and rotating every upload, the rejected
alternative, would have cost the upright rows the rotated rows' figure.
