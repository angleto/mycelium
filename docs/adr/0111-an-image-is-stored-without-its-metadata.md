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
   blocks that carry pixels and colour are kept and everything else is
   dropped, which removes EXIF (with GPS, MakerNote and the embedded
   thumbnail), XMP, IPTC, comments, PNG text chunks and `eXIf`, WebP
   `EXIF`/`XMP` and their header flags, GIF comment and application
   extensions, JPEG MPF images and anything after the end of the image. The
   pixels are not decoded, so they are unchanged, and a clean file comes
   back byte for byte. What is kept is held to the form its specification
   gives it, because a label is not evidence of what follows it: a JFIF
   header is fourteen bytes and an Adobe one twelve, a JPEG table fills its
   segment, a PNG ancillary chunk has its own length and appears once, a GIF
   loop count is one sub-block, and a colour profile carries its signature
   and ends where its header says. What exceeds the form is cut; a chunk
   that is not what its name says is dropped, or the file is refused when it
   could not be drawn without it. Where readers resolve a kept piece
   differently, it stays where each of them reads it, or the file is refused:
   a GIF keeps, for each of its two labels, the last loop count before the
   first frame (Firefox and Pillow read no further) and the last after it
   (Chrome reads the last of the file), and a PNG keeps a transparency only
   when it is the only one, stands between the palette and the picture and
   has its length. A WebP keeps one picture, or one in each
   frame when its header says it is an animation: a second one is drawn by no
   decoder, and only its label says what it is. A PNG is held to the order its
   specification gives: one picture, the palette only of a picture that uses
   one, as many frames as the animation declares, and nothing that describes
   the picture after it. A JPEG has the scans its kind of picture has room
   for (one for each component, or, when it is progressive, one for each bit
   of a coefficient), and a table that no scan follows is dropped. A GIF frame
   covers some of the canvas and has one control before it.
3. When EXIF orientation is 2 to 8 the image is decoded, the orientation is
   applied to the pixels and the image is encoded again (JPEG with its own
   quantisation tables, WebP lossless when it was), and the result must pass
   the same container walk with nothing to drop, or the request fails as an
   internal error. The timing of an animation and the colour chunks of a PNG
   are carried over.
4. The ICC profile is kept: it is colour data, and dropping it shifts the
   colours of a wide-gamut photo.
5. HEIC/HEIF, AVIF, TIFF, JPEG XL, JPEG XR, JPEG 2000, camera raw files (those
   that open like a TIFF, and Olympus, Panasonic, Fujifilm, Minolta, Canon CRW
   and Sigma by a signature of their own), Photoshop files and OpenEXR are
   refused with `attachment.image_format_unsupported`. They carry the same
   metadata, there is no rewriter for them here, and storing them opaque
   would store the position.
6. An image whose container cannot be walked is refused
   (`attachment.image_unreadable`), never stored opaque: a truncated JPEG still
   has its EXIF at the start.
7. A canvas over `attachment_image_max_pixels` (50 million, read from the
   header before anything is decoded) is refused
   (`attachment.image_too_large`), and so is a rotated animation whose frames
   total more, each frame
   counted for at least 16,384 pixels, because a frame costs time whatever its
   size. A streamed image is held whole to be cleaned, so it is
   bounded by `attachment_max_bytes_ceiling`, not by the streaming cap. The
   pixel limit bounds memory and not work, so two more limits bound that: the
   scans of a JPEG may write in all 24 times the samples of the largest
   canvas (an ordinary progressive picture writes 14), and an image may be
   made of a million segments, chunks or sub-blocks.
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
- A picture format named neither here nor in point 1: a file is told by its
  first bytes, and one this record does not know is stored as it came.
- What the pixels show.
- Bytes hidden inside the picture data itself: after the last coded block of a
  JPEG scan or of a compressed stream, or inside a colour profile. No camera
  or editor writes metadata there, and finding it needs a full decode.
- Bytes in a table that is well formed and that the picture does not use: a
  JPEG quantisation or Huffman table no scan names or that another replaces
  before a scan, the common palette of a GIF whose frames all have their own.
- Bytes in a field that is kept and that no pixel uses: the palette entries
  no pixel names, up to 765 bytes in each GIF colour table (so in each frame
  that has its own) and in a PNG `PLTE`; the transparent index of a GIF
  graphic control whose transparency flag is off; reserved bits. Clearing
  the entries would need every pixel decoded, 3.6 s for a 49-megapixel
  palette PNG and 8.4 s for a GIF against milliseconds for the walk, would
  change 166 of this machine's 279 still palette GIFs and 286 of its 4,924
  palette PNGs, and would not be what Pillow draws: it paints the background
  entry, which no pixel need name, where a frame is disposed to background.
- A picture that decoders draw differently is refused rather than changed: a
  WebP whose header denies the transparency it holds; a PNG transparency
  that is not the only one, stands after the picture or before the palette,
  or is longer than the palette or of another length; a GIF loop count in a
  sub-block of another size than three bytes. None of this machine's 4,483
  PNGs with a transparency nor of its 294 GIFs is refused for it.
- The ICC profile's description, which can name a device model.
- Rows and objects stored before this record, except those the maintenance
  commands move. Cleaning them in place, and deciding what to do with a
  stored HEIC, is not part of this record.
- An animated PNG with an orientation, a default picture that is not a frame
  and a first frame smaller than the canvas is refused as unreadable: the
  decoder used to rotate it draws that frame over the default picture. An
  upright one is stored.
- A 16-bit-per-channel RGB PNG with an orientation is reduced to 8 bits when
  it is rotated (Pillow decodes it as 8-bit); an upright one is untouched.
- Past 50 million pixels nothing is stored; the limit is a deployment
  setting.

- An `ftyp` box longer than 4 KiB is refused, because a still-image brand
  could stand in the part that is not read. A phone's holds fewer than ten
  brands.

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

What readers resolve differently was measured on Chrome 159 and Firefox 153
(the pixels of a canvas and `ImageDecoder`'s repetition count), ImageMagick
7.1.1 with libpng 1.6.48, gif2webp and Pillow 12.2. A PNG `tRNS` longer than
the palette is applied by Chrome and Pillow and ignored by libpng; of two,
the browsers and libpng apply the first and Pillow the last; one after the
picture or before the palette is applied by Pillow alone; an empty one
followed by a good one, the second by all. A GIF loop count is the last of
the file for Chrome and gif2webp, the last before the first frame for Firefox
and Pillow, and Pillow reads only `NETSCAPE2.0`. A `gAMA` repeated or after
the picture is read first and in place by both browsers, which is what the
walk keeps. Of twenty-five such files, the sixteen stored are read by both
browsers as their sources were, and the nine others are refused.

Cost of files built to be slow, before and after the limits of point 7, on
the same machine under load, `make_storable` alone:

| file | before | after |
|---|---|---|
| JPEG 49 MP, orientation 6, 100 extra scans, 0.2 MB | 5.5 s | refused before any decode |
| JPEG, 94 MB of stuffed zeros in one scan | 18.2 s | 1.7 s |
| GIF, 94 MB of one-byte sub-blocks | 8.2 s | refused in 0.4 s |
| PNG, 94 MB of empty chunks | 6.3 s | refused in 1.9 s |
| PNG, orientation 6, 357 bytes, no picture of its own | never ended | refused before any decode |
| WebP, orientation 6, 4 MB of 1x1 frames | 220 s | refused before any decode |
