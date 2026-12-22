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
   back byte for byte.

   The stored file must look as the upload did, to each reader that draws
   it: Chrome, Firefox and Pillow are the readers measured. Every structure
   the walk keeps, drops, moves or rewrites is listed below in the
   inventory, crossed with each variation of position, count, length, form
   and encoding that a reader may treat apart, and each cell was drawn by the
   three as uploaded and as stored. A structure is **kept** in place byte for
   byte; **dropped** only where every reader ignores it; **moved or
   rewritten** only where every reader draws the result as it drew the
   original (a JFIF loses its thumbnail and keeps its fourteen bytes, a PNG
   palette loses the entries its depth cannot name, a WebP profile after the
   bitstream moves before it); and the file is **refused** where the walk
   would have to resolve a structure the readers read apart, or cannot keep
   it equivalently (a colour profile is kept only when its parts join into
   exactly one profile; a GIF loop block only as one `03 01` sub-block; a GIF
   control only as four bytes, one to a frame; a PNG colour chunk only on
   its side of the palette, once, of its length; a WebP only in the shape
   libwebp accepts).

   Readers that disagree about a structure the walk keeps byte for byte in
   place are not a reason to refuse: each of them reads the stored file as
   it read the upload, which is the property. Ten kept cells are of this
   kind (a `gAMA` after the palette of a palette PNG, which Chrome
   applies and Firefox ignores; a loop count after the first GIF frame,
   which Chrome alone reads; a `bKGD` before the palette, on which Chrome
   fails), besides the colour chunks Pillow ignores because it applies no
   colour management. Refusing every disagreement instead is not something
   a walk can do: whether a PNG pixel names an entry past the palette, which
   readers draw differently, is known only by decoding every pixel.
3. The orientation is applied only where every reader applies it. The
   browsers read it from an EXIF block alone: a still JPEG whose first APP1
   segment is an `Exif\0\0` block, or a still PNG with one `eXIf` before its
   picture, whose first directory holds orientation entries that are each
   one SHORT value and agree; never from a WebP, never from XMP. Pillow reads
   it from more places than a rule written here would list: the JPEG Exif
   block with the rest of every later one appended, a PNG `eXIf` or a text
   chunk keyed `exif` or `Raw profile type exif`, a WebP `EXIF` chunk, and,
   where that block holds no orientation entry it can load,
   `tiff:Orientation` anywhere in an XMP packet (a JPEG APP1, a PNG text
   chunk, a WebP `XMP` chunk). It applies an entry of any type whose value
   equals 2 to 8, and it fails on blocks it cannot read. So the walk does
   not model Pillow: it asks Pillow, on a file made of only the pieces of
   the upload Pillow reads an orientation from
   (`storable._pillow_orientation`). The answer stands for a Pillow with
   its defaults, which is what opens a stored file elsewhere; so the walk
   fails, as an internal error, in a process where Pillow is configured
   otherwise. WeasyPrint, which the PDF export imports, sets
   `LOAD_TRUNCATED_IMAGES` for the whole process, under which Pillow reads
   a zTXt past its limit as empty and draws a cut picture; the export sets
   it back, and leaves out of a PDF an image it cannot read whole.

   Where the browsers and Pillow apply the same orientation, other than 1,
   the picture is decoded, the orientation applied to the pixels, and
   encoded again (JPEG with its own quantisation tables, PNG with its colour
   chunks and profile in their places), and the result must pass the same
   container walk with nothing to drop, or the request fails as an internal
   error. Where every reader draws the picture upright (an entry of a type
   no reader applies, a value outside 1 to 8, an orientation only in the
   second directory), its carriers go with the rest of the metadata and
   nothing turns. Everything else is refused, because the readers would draw
   the stored file apart: a LONG, SSHORT, SBYTE, RATIONAL, FLOAT or DOUBLE
   entry, or one of two values (Pillow alone applies it); two entries that
   differ (Chrome the first, Firefox and Pillow the last); an Exif block
   behind an APP1 that is not one (Firefox reads only the first APP1), a
   label `Exif\0\xff` (Chrome alone), a directory that runs on into the next
   Exif APP1 or a label written twice (Pillow alone); an `eXIf` after the
   picture, labelled or repeated with another value (Pillow alone); an
   animated PNG (Firefox draws it upright, Chrome and Pillow turn it); any
   WebP Pillow turns (Chrome and Firefox never turn one); an orientation in
   XMP or in a PNG text chunk only (Pillow alone); and a carrier Pillow fails
   on, since stored without it Pillow would draw a file it could not open:
   an EXIF block that is not a TIFF structure in a PNG or a WebP, or in a
   JPEG whose JFIF gives a density, hexadecimal it cannot read, a `zTXt`
   keyed `exif`. The same holds for anything else the walk drops and Pillow
   fails on: a JFIF or an Adobe segment too short for its fields, a `zTXt`
   of another method or one inflating past 1 MB.

   Until the seventh round the walk turned every orientation it could read:
   a LONG entry, an animated PNG, a WebP. Each of those files looked turned
   in the reader that applied the orientation and upright in the others, and
   the stored file looked turned in all of them, so it changed what the
   others showed; an Exif block after an XMP APP1 was turned for Firefox,
   which had shown it upright. Until the eighth, it read Pillow's
   orientation by a rule of its own that knew the EXIF block and three
   entry types: an orientation in XMP, in a PNG text chunk, in a directory
   running into the next segment, or in a RATIONAL or FLOAT entry was
   dropped while Pillow turned the upload, and a block Pillow fails on was
   dropped while Pillow could not open the upload, so Pillow drew those
   files otherwise once stored. The task's own words, "so the image does not
   rotate", are kept by refusing what the readers rotate apart. The
   measurements are the `*-exif-*`, `*-xmp-*`, `png-eXIf-*`, `png-text-*`
   and `png-acTL-turned*` cells of the inventory.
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
   (`attachment.image_too_large`). Only a still is ever decoded, so the
   canvas is what a decode costs. A streamed image is held whole to be
   cleaned, so it is bounded by `attachment_max_bytes_ceiling`, not by the
   streaming cap. The pixel limit bounds memory and not work, so two more
   limits bound that: the scans of a JPEG may write in all 24 times the
   samples of the largest canvas (an ordinary progressive picture writes
   14), and an image may be made of a million segments, chunks or
   sub-blocks.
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
  that has its own) and in a PNG `PLTE`, and their alphas, up to 255 bytes
  in a PNG `tRNS`; the transparent index of a GIF graphic control whose
  transparency flag is off; reserved bits. Clearing the entries would need
  every pixel decoded, 3.6 s for a 49-megapixel palette PNG and 8.4 s for a
  GIF against milliseconds for the walk, would change 166 of this machine's
  279 still palette GIFs and 286 of its 4,924 palette PNGs, and would not be
  what Pillow draws: it paints the background entry, which no pixel need
  name, where a frame is disposed to background.
- Bytes in a field that is kept whatever its value. A reader may read it to
  draw the picture (its colours, its size on paper, its timing) and no rule
  says which values are honest, so rewriting it would change how some
  reader draws and it is kept byte for byte (point 2). Found by flipping,
  one at a time, each byte of each piece the walk keeps byte for byte, in
  the first cell of the inventory that keeps it
  (`test_storable_inventory.py` holds this list to that measurement), the
  room they leave is, in each file:
  - PNG: `cHRM` 32 bytes, `mDCV` 24, `pHYs` 9, `cLLI` 8, `bKGD` up to 6,
    `gAMA` 4, `cICP` 4, `sBIT` up to 4, `sRGB` 1, the name of an `iCCP`
    profile up to 79; in an animation the play count of `acTL` (4 bytes),
    and in each frame the sequence number of its `fcTL` and of each of its
    `fdAT` (4 bytes each) and its delay (4).
  - JPEG: a JFIF's version, unit and density (7 bytes), and an Adobe
    segment's version and flags (6 bytes) and its transform (1).
  - GIF: the screen's background index and pixel aspect ratio (2 bytes), a
    loop count (2), and in each frame's control its delay (2) and the flags
    no reader reads.
  - WebP: the three reserved bytes of `VP8X`, the background colour and the
    loop count of `ANIM` (6 bytes), and in each frame its duration (3 bytes)
    and the flags no reader reads.
- A picture whose readers draw differently a structure the walk would
  have to change is refused rather than changed (point 2), and so is an
  orientation they apply differently, or a carrier Pillow fails on
  (point 3): those files are not stored, though a browser shows them. On
  this machine's pictures the eighth round refuses none that the seventh
  stored (below).
- What the walk spends to ask Pillow (point 3). Pillow is handed the
  upload's text chunks and inflates each up to 1 MB, 64 MB in all, before
  it fails on them; and it copies, for each entry of an EXIF block's first
  directory, what the entry points at, so an EXIF block whose entries point
  at more bytes in all than the block holds (or than 64 KiB, if more) is
  refused before Pillow reads it. In a block a camera or an editor writes
  the values do not overlap, and none of this machine's pictures is
  refused by it (below).
- Readers other than the three measured. Safari and the viewers of the
  operating systems were not drawn; one that reads an orientation where
  none of the three does would draw a stored file otherwise.
- The ICC profile's description, which can name a device model.
- Rows and objects stored before this record, except those the maintenance
  commands move. Cleaning them in place, and deciding what to do with a
  stored HEIC, is not part of this record.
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

What readers resolve differently is the inventory at the end of this
record. Before it, six rounds each fixed the cases a check had found, and
each next check found their neighbours. On the inventory the sixth round
stored 78 cells otherwise than the upload, in at least one reader: the
cases of the sixth round's check (a GIF loop block of other sub-blocks, a
GIF control of five or three bytes, a PNG colour chunk on the other side
of the palette, an Exif block after an XMP one or labelled `Exif\0\xff`)
and cases no check had named, among them a JFIF dropped with its thumbnail
(without one, libjpeg reads three components named R, G and B as RGB: a red
of 201,60,40 became 100,94,200 in all three readers), a PNG `eXIf` with a
broken checksum that the walk turned and no reader applies, and WebP files
libwebp refuses that the walk repaired.

On this machine's pictures, 102,208 distinct files (63,444 JPEG, 37,579
PNG, 761 GIF, 424 WebP), the seventh round refuses 5 that the sixth stored:
2 JPEGs whose colour profile is shorter than the data its segments join,
and 3 PNGs with a broken checksum, test files of two PNG decoders' suites
of corrupt images. It stores none that the sixth refused, and of the files
both store none comes back the same in one and changed in the other.

On the same machine on 2026-12-23, 102,183 distinct files (every JPEG, PNG,
GIF and WebP readable outside `/proc`, `/sys`, `/dev`, `/run`, `/tmp` and
Docker's layers, told by their first bytes), the eighth round's walk and the
seventh's (d88f350b) refuse the same 61 and store the other 102,122 with
the same bytes and the same orientation. Asking Pillow refuses no picture
of this machine: the cells that it refuses are built.

Cost of files built to be slow, before and after the limits of point 7, on
the same machine under load, `make_storable` alone:

| file | before | after |
|---|---|---|
| JPEG 49 MP, orientation 6, 100 extra scans, 0.2 MB | 5.5 s | refused before any decode |
| JPEG, 94 MB of stuffed zeros in one scan | 18.2 s | 1.7 s |
| GIF, 94 MB of one-byte sub-blocks | 8.2 s | refused in 0.4 s |
| PNG, 94 MB of empty chunks | 6.3 s | refused in 1.9 s |
| PNG, orientation 6, 357 bytes, no picture of its own | never ended | refused before any decode |
| WebP, orientation 6, 4 MB of 1x1 frames | 220 s | refused: a WebP's orientation is refused (point 3) |

## Inventory

Every structure the walks of `mycelium_core.storable` keep, drop, move or
rewrite, crossed with the variations a reader may treat apart: its
position, its count, its length, its form and, for an orientation, its
encoding. Each cell is a file built by `core/tests/test_storable_inventory.py`
(the cell's name is its case there), drawn as uploaded and as stored by
Chrome 159.0.8154.112 and Firefox 153.9.0esr, headless, through an `<img>`
on a canvas and through `ImageDecoder`, and by Pillow 12.2.0 with
`ImageOps.exif_transpose`; `scripts/measure_image_readers.py` draws them and
writes this table. In no cell does a reader draw the stored file otherwise
than the upload; the script fails when one does.

What each reader column says about the upload: **applies** or **ignores**
the structure (against the same file without it; Pillow applies no colour
management, so it ignores every colour chunk and profile), **applies N** an
orientation or **none**, **rep N** the repetitions a browser plays and
**loop N** the count Pillow reads, **draws** the file (and **draws a** or
**draws b** where the readers draw it apart), or **fails** to open it. The
decision is what the walk does: **keep** the file byte for byte, **drop**
or **rewrite** a piece, **move** one, **rotate** the picture, or **refuse**
the file. `test_the_walk_decides_as_the_inventory_records` holds the walk to
the decision of every row, and `test_the_inventory_lists_every_cell_once`
holds the table to the cells.

<!-- inventory-counts:begin -->
Of the 441 cells, 68 are kept as they came, 140 lose a piece, 57 are
rewritten, moved or rotated, and 176 are refused.
<!-- inventory-counts:end -->
Seen on ca90e9ec, the sixth round: in 78 of the cells then built a reader
drew the stored file otherwise. Seen on d88f350b, the seventh round, 2026-12-23
(`measure_image_readers.py --storable` with that revision's walk): in 44
of the 441 Pillow drew the stored file otherwise and no browser did, an
orientation only Pillow reads (in XMP, in a PNG text chunk, in an SBYTE,
FLOAT, RATIONAL or DOUBLE entry, in a directory running on, under a label
written twice) or a carrier Pillow fails on; and it refused 3 files every
reader draws upright once stored, an orientation of two LONG values
(`*-long-count-2`).

Cells that cannot be built, and why:

- An EXIF or ICC chunk inside a WebP frame: a frame holds only its picture,
  and anything else in it is an unknown chunk (`webp-anim-frame-unknown-inside`).
- A PNG palette pixel past the palette made equal for every reader: it is
  found only by decoding every pixel (`png-PLTE-index-past-palette` is kept,
  and the readers draw it apart).

<!-- inventory:begin -->
| Cell | Structure | Variation | Chrome | Firefox | Pillow | Decision |
|---|---|---|---|---|---|---|
| `png-gAMA-pal-before-plte` | PNG gAMA | palette, before PLTE | applies | applies | ignores | keep |
| `png-gAMA-pal-after-plte` | PNG gAMA | palette, after PLTE | applies | ignores | ignores | keep |
| `png-gAMA-pal-after-idat` | PNG gAMA | palette, after IDAT | ignores | ignores | ignores | drop gAMA |
| `png-gAMA-pal-twice` | PNG gAMA | palette, twice before PLTE | applies | applies | ignores | drop gAMA |
| `png-gAMA-pal-across-plte` | PNG gAMA | palette, before and after PLTE | applies | applies | ignores | drop gAMA |
| `png-gAMA-pal-wrong-length` | PNG gAMA | palette, wrong length | ignores | ignores | ignores | refuse |
| `png-gAMA-rgb` | PNG gAMA | RGB | applies | applies | ignores | keep |
| `png-gAMA-rgb-after-suggested` | PNG gAMA | RGB, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-gAMA-rgba-after-suggested` | PNG gAMA | RGBA, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-gAMA-rgb-before-suggested` | PNG gAMA | RGB, before a suggested PLTE | applies | applies | ignores | drop PLTE |
| `png-gAMA-rgb-after-idat` | PNG gAMA | RGB, after IDAT | ignores | ignores | ignores | drop gAMA |
| `png-gAMA-rgb-twice` | PNG gAMA | RGB, twice | applies | applies | ignores | drop gAMA |
| `png-gAMA-rgb-bad-crc` | PNG gAMA | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-gAMA-pal-turned-before-plte` | PNG gAMA | palette, orientation 6, before PLTE | applies | applies | ignores | rotate to 8x16 |
| `png-gAMA-pal-turned-after-plte` | PNG gAMA | palette, orientation 6, after PLTE | applies | ignores | ignores | rotate to 8x16 |
| `png-gAMA-rgb-turned` | PNG gAMA | RGB, orientation 6 | applies | applies | ignores | rotate to 8x16 |
| `png-sRGB-pal-before-plte` | PNG sRGB | palette, before PLTE | applies | ignores | ignores | keep |
| `png-sRGB-pal-after-plte` | PNG sRGB | palette, after PLTE | applies | ignores | ignores | keep |
| `png-sRGB-pal-after-idat` | PNG sRGB | palette, after IDAT | ignores | ignores | ignores | drop sRGB |
| `png-sRGB-pal-twice` | PNG sRGB | palette, twice before PLTE | applies | ignores | ignores | drop sRGB |
| `png-sRGB-pal-across-plte` | PNG sRGB | palette, before and after PLTE | applies | ignores | ignores | drop sRGB |
| `png-sRGB-pal-wrong-length` | PNG sRGB | palette, wrong length | ignores | ignores | ignores | refuse |
| `png-sRGB-rgb` | PNG sRGB | RGB | applies | ignores | ignores | keep |
| `png-sRGB-rgb-after-suggested` | PNG sRGB | RGB, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-sRGB-rgba-after-suggested` | PNG sRGB | RGBA, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-sRGB-rgb-before-suggested` | PNG sRGB | RGB, before a suggested PLTE | applies | ignores | ignores | drop PLTE |
| `png-sRGB-rgb-after-idat` | PNG sRGB | RGB, after IDAT | ignores | ignores | ignores | drop sRGB |
| `png-sRGB-rgb-twice` | PNG sRGB | RGB, twice | applies | ignores | ignores | drop sRGB |
| `png-sRGB-rgb-bad-crc` | PNG sRGB | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-sRGB-pal-turned-before-plte` | PNG sRGB | palette, orientation 6, before PLTE | applies | ignores | ignores | rotate to 8x16 |
| `png-sRGB-pal-turned-after-plte` | PNG sRGB | palette, orientation 6, after PLTE | applies | ignores | ignores | rotate to 8x16 |
| `png-sRGB-rgb-turned` | PNG sRGB | RGB, orientation 6 | applies | ignores | ignores | rotate to 8x16 |
| `png-cHRM-pal-before-plte` | PNG cHRM | palette, before PLTE | applies | applies | ignores | keep |
| `png-cHRM-pal-after-plte` | PNG cHRM | palette, after PLTE | applies | ignores | ignores | keep |
| `png-cHRM-pal-after-idat` | PNG cHRM | palette, after IDAT | ignores | ignores | ignores | drop cHRM |
| `png-cHRM-pal-twice` | PNG cHRM | palette, twice before PLTE | applies | applies | ignores | drop cHRM |
| `png-cHRM-pal-across-plte` | PNG cHRM | palette, before and after PLTE | applies | applies | ignores | drop cHRM |
| `png-cHRM-pal-wrong-length` | PNG cHRM | palette, wrong length | ignores | ignores | fails | refuse |
| `png-cHRM-rgb` | PNG cHRM | RGB | applies | applies | ignores | keep |
| `png-cHRM-rgb-after-suggested` | PNG cHRM | RGB, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-cHRM-rgba-after-suggested` | PNG cHRM | RGBA, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-cHRM-rgb-before-suggested` | PNG cHRM | RGB, before a suggested PLTE | applies | applies | ignores | drop PLTE |
| `png-cHRM-rgb-after-idat` | PNG cHRM | RGB, after IDAT | ignores | ignores | ignores | drop cHRM |
| `png-cHRM-rgb-twice` | PNG cHRM | RGB, twice | applies | applies | ignores | drop cHRM |
| `png-cHRM-rgb-bad-crc` | PNG cHRM | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-cHRM-pal-turned-before-plte` | PNG cHRM | palette, orientation 6, before PLTE | applies | applies | ignores | rotate to 8x16 |
| `png-cHRM-pal-turned-after-plte` | PNG cHRM | palette, orientation 6, after PLTE | applies | ignores | ignores | rotate to 8x16 |
| `png-cHRM-rgb-turned` | PNG cHRM | RGB, orientation 6 | applies | applies | ignores | rotate to 8x16 |
| `png-iCCP-pal-before-plte` | PNG iCCP | palette, before PLTE | applies | applies | ignores | keep |
| `png-iCCP-pal-after-plte` | PNG iCCP | palette, after PLTE | applies | ignores | ignores | keep |
| `png-iCCP-pal-after-idat` | PNG iCCP | palette, after IDAT | ignores | ignores | ignores | drop iCCP |
| `png-iCCP-pal-twice` | PNG iCCP | palette, twice before PLTE | applies | applies | ignores | drop iCCP |
| `png-iCCP-pal-across-plte` | PNG iCCP | palette, before and after PLTE | applies | applies | ignores | drop iCCP |
| `png-iCCP-pal-wrong-length` | PNG iCCP | palette, wrong length | ignores | ignores | ignores | refuse |
| `png-iCCP-rgb` | PNG iCCP | RGB | applies | applies | ignores | keep |
| `png-iCCP-rgb-after-suggested` | PNG iCCP | RGB, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-iCCP-rgba-after-suggested` | PNG iCCP | RGBA, after a suggested PLTE | applies | ignores | ignores | refuse |
| `png-iCCP-rgb-before-suggested` | PNG iCCP | RGB, before a suggested PLTE | applies | applies | ignores | drop PLTE |
| `png-iCCP-rgb-after-idat` | PNG iCCP | RGB, after IDAT | ignores | ignores | ignores | drop iCCP |
| `png-iCCP-rgb-twice` | PNG iCCP | RGB, twice | applies | applies | ignores | drop iCCP |
| `png-iCCP-rgb-bad-crc` | PNG iCCP | RGB, wrong CRC | ignores | applies | fails | refuse |
| `png-iCCP-pal-turned-before-plte` | PNG iCCP | palette, orientation 6, before PLTE | applies | applies | ignores | rotate to 8x16 |
| `png-iCCP-pal-turned-after-plte` | PNG iCCP | palette, orientation 6, after PLTE | applies | ignores | ignores | rotate to 8x16 |
| `png-iCCP-rgb-turned` | PNG iCCP | RGB, orientation 6 | applies | applies | ignores | rotate to 8x16 |
| `png-cICP-pal-before-plte` | PNG cICP | palette, before PLTE | applies | applies | ignores | keep |
| `png-cICP-pal-after-plte` | PNG cICP | palette, after PLTE | ignores | ignores | ignores | keep |
| `png-cICP-pal-after-idat` | PNG cICP | palette, after IDAT | ignores | ignores | ignores | drop cICP |
| `png-cICP-pal-twice` | PNG cICP | palette, twice before PLTE | applies | applies | ignores | drop cICP |
| `png-cICP-pal-across-plte` | PNG cICP | palette, before and after PLTE | applies | applies | ignores | drop cICP |
| `png-cICP-pal-wrong-length` | PNG cICP | palette, wrong length | ignores | ignores | ignores | drop cICP |
| `png-cICP-rgb` | PNG cICP | RGB | applies | applies | ignores | keep |
| `png-cICP-rgb-after-suggested` | PNG cICP | RGB, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-cICP-rgba-after-suggested` | PNG cICP | RGBA, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-cICP-rgb-before-suggested` | PNG cICP | RGB, before a suggested PLTE | applies | applies | ignores | drop PLTE |
| `png-cICP-rgb-after-idat` | PNG cICP | RGB, after IDAT | ignores | ignores | ignores | drop cICP |
| `png-cICP-rgb-twice` | PNG cICP | RGB, twice | applies | applies | ignores | drop cICP |
| `png-cICP-rgb-bad-crc` | PNG cICP | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-cICP-pal-turned-before-plte` | PNG cICP | palette, orientation 6, before PLTE | applies | applies | ignores | rotate to 8x16 |
| `png-cICP-pal-turned-after-plte` | PNG cICP | palette, orientation 6, after PLTE | ignores | ignores | ignores | rotate to 8x16 |
| `png-cICP-rgb-turned` | PNG cICP | RGB, orientation 6 | applies | applies | ignores | rotate to 8x16 |
| `png-mDCV-pal-before-plte` | PNG mDCV | palette, before PLTE | ignores | ignores | ignores | keep |
| `png-mDCV-pal-after-plte` | PNG mDCV | palette, after PLTE | ignores | ignores | ignores | keep |
| `png-mDCV-pal-after-idat` | PNG mDCV | palette, after IDAT | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-pal-twice` | PNG mDCV | palette, twice before PLTE | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-pal-across-plte` | PNG mDCV | palette, before and after PLTE | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-pal-wrong-length` | PNG mDCV | palette, wrong length | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-rgb` | PNG mDCV | RGB | ignores | ignores | ignores | keep |
| `png-mDCV-rgb-after-suggested` | PNG mDCV | RGB, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-mDCV-rgba-after-suggested` | PNG mDCV | RGBA, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-mDCV-rgb-before-suggested` | PNG mDCV | RGB, before a suggested PLTE | ignores | ignores | ignores | drop PLTE |
| `png-mDCV-rgb-after-idat` | PNG mDCV | RGB, after IDAT | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-rgb-twice` | PNG mDCV | RGB, twice | ignores | ignores | ignores | drop mDCV |
| `png-mDCV-rgb-bad-crc` | PNG mDCV | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-mDCV-pal-turned-before-plte` | PNG mDCV | palette, orientation 6, before PLTE | ignores | ignores | ignores | rotate to 8x16 |
| `png-mDCV-pal-turned-after-plte` | PNG mDCV | palette, orientation 6, after PLTE | ignores | ignores | ignores | rotate to 8x16 |
| `png-mDCV-rgb-turned` | PNG mDCV | RGB, orientation 6 | ignores | ignores | ignores | rotate to 8x16 |
| `png-cLLI-pal-before-plte` | PNG cLLI | palette, before PLTE | ignores | ignores | ignores | keep |
| `png-cLLI-pal-after-plte` | PNG cLLI | palette, after PLTE | ignores | ignores | ignores | keep |
| `png-cLLI-pal-after-idat` | PNG cLLI | palette, after IDAT | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-pal-twice` | PNG cLLI | palette, twice before PLTE | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-pal-across-plte` | PNG cLLI | palette, before and after PLTE | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-pal-wrong-length` | PNG cLLI | palette, wrong length | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-rgb` | PNG cLLI | RGB | ignores | ignores | ignores | keep |
| `png-cLLI-rgb-after-suggested` | PNG cLLI | RGB, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-cLLI-rgba-after-suggested` | PNG cLLI | RGBA, after a suggested PLTE | ignores | ignores | ignores | refuse |
| `png-cLLI-rgb-before-suggested` | PNG cLLI | RGB, before a suggested PLTE | ignores | ignores | ignores | drop PLTE |
| `png-cLLI-rgb-after-idat` | PNG cLLI | RGB, after IDAT | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-rgb-twice` | PNG cLLI | RGB, twice | ignores | ignores | ignores | drop cLLI |
| `png-cLLI-rgb-bad-crc` | PNG cLLI | RGB, wrong CRC | ignores | ignores | fails | refuse |
| `png-cLLI-pal-turned-before-plte` | PNG cLLI | palette, orientation 6, before PLTE | ignores | ignores | ignores | rotate to 8x16 |
| `png-cLLI-pal-turned-after-plte` | PNG cLLI | palette, orientation 6, after PLTE | ignores | ignores | ignores | rotate to 8x16 |
| `png-cLLI-rgb-turned` | PNG cLLI | RGB, orientation 6 | ignores | ignores | ignores | rotate to 8x16 |
| `png-sRGB-then-iCCP` | PNG sRGB and iCCP | sRGB then iCCP | applies | applies | ignores | keep |
| `png-iCCP-then-sRGB` | PNG sRGB and iCCP | iCCP then sRGB | applies | applies | ignores | keep |
| `png-gAMA-then-iCCP` | PNG sRGB and iCCP | gAMA then iCCP | applies | applies | ignores | keep |
| `png-iCCP-name-empty` | PNG iCCP | name empty | ignores | ignores | ignores | refuse |
| `png-iCCP-name-80` | PNG iCCP | name 80 | applies | ignores | ignores | refuse |
| `png-iCCP-method-1` | PNG iCCP | method 1 | ignores | ignores | fails | refuse |
| `png-iCCP-bytes-after-profile` | PNG iCCP | bytes after profile | applies | applies | ignores | refuse |
| `png-iCCP-bytes-after-stream` | PNG iCCP | bytes after stream | applies | applies | ignores | refuse |
| `png-iCCP-header-shorter` | PNG iCCP | header shorter | ignores | ignores | ignores | refuse |
| `png-iCCP-header-longer` | PNG iCCP | header longer | ignores | ignores | ignores | refuse |
| `png-iCCP-stream-cut` | PNG iCCP | stream cut | ignores | ignores | ignores | refuse |
| `png-iCCP-no-acsp` | PNG iCCP | no acsp | ignores | ignores | ignores | refuse |
| `png-iCCP-not-a-profile-after-idat` | PNG iCCP | not a profile after idat | ignores | ignores | ignores | refuse |
| `png-pHYs-rgb` | PNG pHYs | RGB | ignores | ignores | ignores | keep |
| `png-pHYs-after-idat` | PNG pHYs | RGB, after IDAT | ignores | ignores | ignores | drop pHYs |
| `png-pHYs-twice` | PNG pHYs | RGB, twice | ignores | ignores | ignores | drop pHYs |
| `png-pHYs-wrong-length` | PNG pHYs | RGB, wrong length | ignores | ignores | ignores | refuse |
| `png-pHYs-after-suggested` | PNG pHYs | RGB, after a suggested PLTE | ignores | ignores | ignores | drop PLTE |
| `png-sBIT-rgb` | PNG sBIT | RGB | ignores | ignores | ignores | keep |
| `png-sBIT-after-idat` | PNG sBIT | RGB, after IDAT | ignores | ignores | ignores | drop sBIT |
| `png-sBIT-twice` | PNG sBIT | RGB, twice | ignores | ignores | ignores | drop sBIT |
| `png-sBIT-wrong-length` | PNG sBIT | RGB, wrong length | ignores | ignores | ignores | drop sBIT |
| `png-sBIT-after-suggested` | PNG sBIT | RGB, after a suggested PLTE | ignores | ignores | ignores | drop PLTE |
| `png-bKGD-rgb` | PNG bKGD | RGB | ignores | ignores | ignores | keep |
| `png-bKGD-after-idat` | PNG bKGD | RGB, after IDAT | ignores | ignores | ignores | drop bKGD |
| `png-bKGD-twice` | PNG bKGD | RGB, twice | ignores | ignores | ignores | drop bKGD |
| `png-bKGD-wrong-length` | PNG bKGD | RGB, wrong length | ignores | ignores | ignores | drop bKGD |
| `png-bKGD-after-suggested` | PNG bKGD | RGB, after a suggested PLTE | ignores | ignores | ignores | drop PLTE |
| `png-gAMA-wrong-length-after-idat` | PNG gAMA | wrong length, after IDAT | ignores | ignores | fails | refuse |
| `png-sBIT-pal-after-plte` | PNG sBIT | palette, after PLTE | ignores | ignores | ignores | keep |
| `png-bKGD-pal-before-plte` | PNG bKGD | palette, before PLTE | fails | ignores | ignores | keep |
| `png-bKGD-rgba-clear` | PNG bKGD | RGBA, transparent pixels | draws a | draws a | draws b | keep |
| `png-PLTE-palette` | PNG PLTE | palette (control) | draws | draws | draws | keep |
| `png-PLTE-rgb-suggested` | PNG PLTE | RGB, suggested | ignores | ignores | ignores | drop PLTE |
| `png-PLTE-rgba-suggested` | PNG PLTE | RGBA, suggested | ignores | ignores | ignores | drop PLTE |
| `png-PLTE-grey` | PNG PLTE | grey, forbidden | ignores | ignores | ignores | drop PLTE |
| `png-PLTE-grey-alpha` | PNG PLTE | grey and alpha, forbidden | ignores | ignores | ignores | drop PLTE |
| `png-PLTE-palette-twice` | PNG PLTE | palette, twice | fails | fails | draws | refuse |
| `png-PLTE-palette-after-idat` | PNG PLTE | palette, again after IDAT | draws | fails | draws | refuse |
| `png-PLTE-rgb-suggested-twice` | PNG PLTE | RGB, suggested twice | fails | ignores | ignores | refuse |
| `png-PLTE-rgb-suggested-after-idat` | PNG PLTE | RGB, suggested after IDAT | ignores | ignores | ignores | drop PLTE |
| `png-PLTE-past-depth` | PNG PLTE | depth 1, three entries | draws | draws | draws | rewrite PLTE |
| `png-PLTE-length-7` | PNG PLTE | length 7 | draws | fails | draws | refuse |
| `png-PLTE-bad-crc` | PNG PLTE | wrong CRC | fails | fails | fails | refuse |
| `png-PLTE-index-past-palette` | PNG PLTE | a pixel names an entry past it | draws a | draws b | draws b | keep |
| `png-tRNS-palette` | PNG tRNS | palette (control) | applies | applies | applies | keep |
| `png-tRNS-palette-twice` | PNG tRNS | palette, twice | applies | applies | applies | refuse |
| `png-tRNS-before-plte` | PNG tRNS | palette, before PLTE | ignores | ignores | applies | refuse |
| `png-tRNS-after-idat` | PNG tRNS | palette, after IDAT | ignores | ignores | applies | refuse |
| `png-tRNS-longer` | PNG tRNS | palette, longer than PLTE | applies | ignores | applies | refuse |
| `png-tRNS-bad-crc` | PNG tRNS | palette, wrong CRC | ignores | ignores | fails | refuse |
| `png-tRNS-rgb` | PNG tRNS | RGB (control) | applies | applies | applies | keep |
| `png-tRNS-rgb-length-4` | PNG tRNS | RGB, length 4 | ignores | ignores | fails | refuse |
| `png-tRNS-rgb-after-suggested` | PNG tRNS | RGB, after a suggested PLTE | applies | applies | applies | drop PLTE |
| `png-tRNS-rgba` | PNG tRNS | RGBA, forbidden | ignores | ignores | ignores | drop tRNS |
| `png-tRNS-grey-alpha` | PNG tRNS | grey and alpha, forbidden | ignores | ignores | ignores | drop tRNS |
| `png-tRNS-grey` | PNG tRNS | grey (control) | applies | applies | applies | keep |
| `png-drop-tEXt` | PNG ancillary dropped | tEXt | ignores | ignores | ignores | drop tEXt |
| `png-drop-zTXt` | PNG ancillary dropped | zTXt | ignores | ignores | ignores | drop zTXt |
| `png-drop-iTXt` | PNG ancillary dropped | iTXt | ignores | ignores | ignores | drop iTXt |
| `png-drop-tIME` | PNG ancillary dropped | tIME | ignores | ignores | ignores | drop tIME |
| `png-drop-sPLT` | PNG ancillary dropped | sPLT | ignores | ignores | ignores | drop sPLT |
| `png-drop-oFFs` | PNG ancillary dropped | oFFs | ignores | ignores | ignores | drop oFFs |
| `png-drop-sTER` | PNG ancillary dropped | sTER | ignores | ignores | ignores | drop sTER |
| `png-drop-dSIG` | PNG ancillary dropped | dSIG | ignores | ignores | ignores | drop dSIG |
| `png-drop-prVt` | PNG ancillary dropped | prVt | ignores | ignores | ignores | drop prVt |
| `png-drop-hIST` | PNG ancillary dropped | hIST | ignores | ignores | ignores | drop hIST |
| `png-critical-unknown` | PNG critical chunks | unknown critical chunk | fails | fails | draws | refuse |
| `png-IDAT-split` | PNG critical chunks | IDAT split in two | draws | draws | draws | keep |
| `png-IDAT-interrupted` | PNG critical chunks | IDAT split by a tEXt | draws | fails | fails | refuse |
| `png-IDAT-empty-after` | PNG critical chunks | an empty IDAT after a tEXt | draws | draws | draws | refuse |
| `png-IHDR-twice` | PNG critical chunks | IHDR twice | fails | fails | draws | refuse |
| `png-IEND-trailer` | PNG critical chunks | bytes after IEND | ignores | ignores | ignores | drop bytes after IEND |
| `png-IEND-payload` | PNG critical chunks | IEND with a payload | draws | draws | draws | refuse |
| `png-eXIf-short-II` | PNG eXIf orientation | short II | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-short-MM` | PNG eXIf orientation | short MM | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-long` | PNG eXIf orientation | long | none | none | applies 6 | refuse |
| `png-eXIf-long-count-2` | PNG eXIf orientation | long count 2 | none | none | none | drop eXIf |
| `png-eXIf-sshort` | PNG eXIf orientation | sshort | none | none | applies 6 | refuse |
| `png-eXIf-byte` | PNG eXIf orientation | byte | none | none | none | drop eXIf |
| `png-eXIf-ascii` | PNG eXIf orientation | ascii | none | none | none | drop eXIf |
| `png-eXIf-count-2` | PNG eXIf orientation | count 2 | none | none | applies 6 | refuse |
| `png-eXIf-value-9` | PNG eXIf orientation | value 9 | none | none | none | drop eXIf |
| `png-eXIf-value-0` | PNG eXIf orientation | value 0 | none | none | none | drop eXIf |
| `png-eXIf-two-entries-6-then-3` | PNG eXIf orientation | two entries 6 then 3 | applies 6 | applies 3 | applies 3 | refuse |
| `png-eXIf-after-another-tag` | PNG eXIf orientation | after another tag | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-second-directory-only` | PNG eXIf orientation | second directory only | none | none | none | drop eXIf |
| `png-eXIf-directory-at-16` | PNG eXIf orientation | directory at 16 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-orientation-1` | PNG eXIf orientation | orientation 1 | none | none | none | drop eXIf |
| `png-eXIf-sbyte` | PNG eXIf orientation | sbyte | none | none | applies 6 | refuse |
| `png-eXIf-float` | PNG eXIf orientation | float | none | none | applies 6 | refuse |
| `png-eXIf-rational` | PNG eXIf orientation | rational | none | none | applies 6 | refuse |
| `png-eXIf-double` | PNG eXIf orientation | double | none | none | applies 6 | refuse |
| `png-eXIf-after-idat` | PNG eXIf orientation | after IDAT | none | none | applies 6 | refuse |
| `png-eXIf-labelled` | PNG eXIf orientation | with an Exif\0\0 label | none | none | applies 6 | refuse |
| `png-eXIf-twice-6-3` | PNG eXIf orientation | twice, 6 then 3 | applies 6 | applies 6 | applies 3 | refuse |
| `png-eXIf-twice-1-6` | PNG eXIf orientation | twice, 1 then 6 | none | none | applies 6 | refuse |
| `png-eXIf-bad-crc` | PNG eXIf orientation | wrong CRC | none | none | fails | refuse |
| `png-eXIf-palette` | PNG eXIf orientation | palette, after PLTE | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-palette-before-plte` | PNG eXIf orientation | palette, before PLTE | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-eXIf-not-tiff` | PNG eXIf orientation | not a TIFF structure | none | none | fails | refuse |
| `png-text-xmp-itxt` | PNG text orientation | XMP in an iTXt | none | none | applies 6 | refuse |
| `png-text-xmp-itxt-element` | PNG text orientation | XMP element in an iTXt | none | none | applies 6 | refuse |
| `png-text-xmp-itxt-compressed` | PNG text orientation | XMP in a compressed iTXt | none | none | applies 6 | refuse |
| `png-text-xmp-text` | PNG text orientation | XMP in a tEXt | none | none | applies 6 | refuse |
| `png-text-xmp-ztxt` | PNG text orientation | XMP in a zTXt | none | none | applies 6 | refuse |
| `png-text-xmp-after-idat` | PNG text orientation | XMP in an iTXt after IDAT | none | none | applies 6 | refuse |
| `png-text-xmp-beside-exif-6` | PNG text orientation | XMP with 1 beside an eXIf with 6 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `png-text-xmp-beside-exif-without` | PNG text orientation | XMP with 6 beside an eXIf without orientation | none | none | applies 6 | refuse |
| `png-text-xmp-value-1` | PNG text orientation | XMP with 1 | none | none | none | drop iTXt |
| `png-text-raw-profile-text` | PNG text orientation | Raw profile in a tEXt | none | none | applies 6 | refuse |
| `png-text-raw-profile-ztxt` | PNG text orientation | Raw profile in a zTXt | none | none | applies 6 | refuse |
| `png-text-raw-profile-itxt` | PNG text orientation | Raw profile in an iTXt | none | none | applies 6 | refuse |
| `png-text-raw-profile-after-idat` | PNG text orientation | Raw profile in a tEXt after IDAT | none | none | applies 6 | refuse |
| `png-text-raw-profile-beside-exif` | PNG text orientation | Raw profile with 6 beside an eXIf without orientation | none | none | none | drop eXIf; drop zTXt |
| `png-text-raw-profile-value-1` | PNG text orientation | Raw profile with 1 | none | none | none | drop zTXt |
| `png-text-raw-profile-not-hex` | PNG text orientation | Raw profile that is not hexadecimal | none | none | fails | refuse |
| `png-text-exif-key-text` | PNG text orientation | a tEXt keyed exif | none | none | applies 6 | refuse |
| `png-text-exif-key-ztxt` | PNG text orientation | a zTXt keyed exif | none | none | fails | refuse |
| `png-text-ztxt-method-1` | PNG text orientation | a zTXt of method 1 | none | none | fails | refuse |
| `png-text-ztxt-over-1-mb` | PNG text orientation | a zTXt inflating past 1 MB | none | none | fails | refuse |
| `png-acTL-control` | PNG acTL | 3 plays (control) | rep 2 | rep 2 | loop 3 | keep |
| `png-acTL-twice` | PNG acTL | twice, 3 then 5 plays | rep 2 | rep 2 | loop 3, 1 frames | refuse |
| `png-acTL-after-idat` | PNG acTL | after IDAT | rep 0, 1 frames | rep 0, 1 frames | loop 0, 1 frames | drop acTL |
| `png-acTL-no-frames` | PNG acTL | 0 frames | rep 0, 1 frames | rep 0, 1 frames | loop None, 1 frames | refuse |
| `png-acTL-fewer` | PNG acTL | 1 frame declared of 2 | rep 0, 1 frames | rep Infinity, 1 frames | loop 0, 1 frames | drop fcTL; drop fdAT |
| `png-acTL-more` | PNG acTL | 3 frames declared of 2 | rep Infinity | draws a still | fails | refuse |
| `png-acTL-length-9` | PNG acTL | length 9 | rep 0, 1 frames | rep 0, 1 frames | loop 0 | refuse |
| `png-acTL-turned` | PNG acTL | orientation 6, after acTL | applies 6 | none | applies 6 | refuse |
| `png-acTL-turned-exif-first` | PNG acTL | orientation 6, before acTL | applies 6 | none | applies 6 | refuse |
| `png-text-raw-profile-after-second-frame` | PNG text orientation | Raw profile after the second frame of an animation | draws | draws | draws | drop tEXt |
| `gif-loop-control` | GIF loop block | 03 01, count 3 (control) | rep 3 | rep 3 | loop 3 | keep |
| `gif-loop-absent` | GIF loop block | none | rep 0 | rep 0 | loop None | keep |
| `gif-loop-two-sub-blocks` | GIF loop block | two loop sub-blocks, 0 then 3 | rep Infinity | rep 3 | loop 0 | refuse |
| `gif-loop-id-9` | GIF loop block | sub-block id 9 | rep 0 | rep 3 | loop None | refuse |
| `gif-loop-buffering-only` | GIF loop block | a buffering sub-block only | rep 0 | rep 0 | loop None | refuse |
| `gif-loop-buffering-then-loop` | GIF loop block | buffering, then loop | rep 0 | rep 3 | loop None | refuse |
| `gif-loop-loop-then-buffering` | GIF loop block | loop, then buffering | rep 3 | rep 3 | loop 3 | refuse |
| `gif-loop-size-5` | GIF loop block | loop sub-block of 5 bytes | rep 0 | rep 3 | loop 3 | refuse |
| `gif-loop-size-2` | GIF loop block | loop sub-block of 2 bytes | rep 0 | fails | loop None | refuse |
| `gif-loop-size-1` | GIF loop block | loop sub-block of 1 byte | rep 0 | fails | loop None | refuse |
| `gif-loop-no-sub-block` | GIF loop block | no sub-block | fails | rep 0 | fails | refuse |
| `gif-loop-label-12` | GIF loop block | label of 12 bytes, NETSCAPE2.0X | rep 0 | rep 0 | loop 3 | refuse |
| `gif-loop-label-10` | GIF loop block | label of 10 bytes, NETSCAPE2. | rep 0 | rep 0 | loop None | drop application NETSCAPE2. |
| `gif-loop-netscape-2-1` | GIF loop block | label NETSCAPE2.1 | rep 0 | rep 0 | loop None | drop application NETSCAPE2.1 |
| `gif-loop-lower-case` | GIF loop block | label netscape2.0 | rep 0 | rep 0 | loop None | drop application netscape2.0 |
| `gif-loop-animexts` | GIF loop block | label ANIMEXTS1.0 | rep 3 | rep 3 | loop None | keep |
| `gif-loop-twice` | GIF loop block | twice before the first frame, 3 then 5 | rep 5 | rep 5 | loop 5 | drop application NETSCAPE2.0 |
| `gif-loop-after-xmp` | GIF loop block | after an XMP block | rep 3 | rep 3 | loop 3 | drop application XMP DataXMP |
| `gif-loop-after-first-frame` | GIF loop block | after the first frame | rep 3 | rep 0 | loop None | keep |
| `gif-loop-before-and-after` | GIF loop block | 3 before and 5 after the first frame | rep 5 | rep 3 | loop 3 | keep |
| `gif-control-control` | GIF graphic control | 4 bytes, 500 ms, transparent (control) | applies | applies | applies | keep |
| `gif-control-size-5` | GIF graphic control | 5 bytes | fails | applies | applies | refuse |
| `gif-control-size-3` | GIF graphic control | 3 bytes | fails | applies | fails | refuse |
| `gif-control-size-6` | GIF graphic control | 6 bytes | fails | applies | applies | refuse |
| `gif-control-size-0` | GIF graphic control | 0 bytes | fails | ignores | applies | refuse |
| `gif-control-extra-sub-block` | GIF graphic control | 4 bytes and another sub-block | fails | applies | applies | refuse |
| `gif-control-twice` | GIF graphic control | twice, the second opaque for 1 s | applies | applies | applies | refuse |
| `gif-control-twice-reversed` | GIF graphic control | twice, the first opaque for 1 s | applies | applies | applies | refuse |
| `gif-control-then-comment` | GIF graphic control | a comment between it and the frame | applies | applies | applies | drop comment |
| `gif-control-then-application` | GIF graphic control | an application block between it and the frame | applies | applies | applies | drop application XMP DataXMP |
| `gif-control-then-plain-text` | GIF graphic control | a plain text block between it and the frame | applies | applies | applies | drop plain text |
| `gif-control-then-plain-text-then-another` | GIF graphic control | plain text, then a second control | applies | applies | applies | refuse |
| `gif-control-flag-off` | GIF graphic control | transparency flag off, index set | applies | applies | applies | keep |
| `gif-control-disposal-7` | GIF graphic control | disposal 7, reserved | applies | applies | applies | keep |
| `gif-control-after-last-frame` | GIF graphic control | after the last frame | ignores | ignores | ignores | drop control |
| `gif-comment` | GIF other blocks | comment | ignores | ignores | ignores | drop comment |
| `gif-plain-text` | GIF other blocks | plain text | ignores | ignores | ignores | drop plain text |
| `gif-extension-02` | GIF other blocks | extension label 02 | ignores | ignores | ignores | drop extension 02 |
| `gif-xmp` | GIF other blocks | XMP block | ignores | ignores | ignores | drop application XMP DataXMP |
| `gif-xmp-orientation` | GIF other blocks | XMP block naming orientation 6 | ignores | ignores | ignores | drop application XMP DataXMP |
| `gif-trailer-bytes` | GIF other blocks | bytes after the trailer | ignores | ignores | ignores | drop bytes after the trailer |
| `gif-no-trailer` | GIF other blocks | no trailer | ignores | ignores | ignores | refuse |
| `gif-frame-partly-outside` | GIF other blocks | first frame partly outside the canvas | applies | applies | applies | keep |
| `gif-frame-outside` | GIF other blocks | first frame outside the canvas | applies | applies | applies | refuse |
| `jpeg-exif-short-II` | JPEG Exif orientation | short II | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-short-MM` | JPEG Exif orientation | short MM | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-long` | JPEG Exif orientation | long | none | none | applies 6 | refuse |
| `jpeg-exif-long-count-2` | JPEG Exif orientation | long count 2 | none | none | none | drop APP1 Exif |
| `jpeg-exif-sshort` | JPEG Exif orientation | sshort | none | none | applies 6 | refuse |
| `jpeg-exif-byte` | JPEG Exif orientation | byte | none | none | none | drop APP1 Exif |
| `jpeg-exif-ascii` | JPEG Exif orientation | ascii | none | none | none | drop APP1 Exif |
| `jpeg-exif-count-2` | JPEG Exif orientation | count 2 | none | none | applies 6 | refuse |
| `jpeg-exif-value-9` | JPEG Exif orientation | value 9 | none | none | none | drop APP1 Exif |
| `jpeg-exif-value-0` | JPEG Exif orientation | value 0 | none | none | none | drop APP1 Exif |
| `jpeg-exif-two-entries-6-then-3` | JPEG Exif orientation | two entries 6 then 3 | applies 6 | applies 3 | applies 3 | refuse |
| `jpeg-exif-after-another-tag` | JPEG Exif orientation | after another tag | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-second-directory-only` | JPEG Exif orientation | second directory only | none | none | none | drop APP1 Exif |
| `jpeg-exif-directory-at-16` | JPEG Exif orientation | directory at 16 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-orientation-1` | JPEG Exif orientation | orientation 1 | none | none | none | drop APP1 Exif |
| `jpeg-exif-sbyte` | JPEG Exif orientation | sbyte | none | none | applies 6 | refuse |
| `jpeg-exif-float` | JPEG Exif orientation | float | none | none | applies 6 | refuse |
| `jpeg-exif-rational` | JPEG Exif orientation | rational | none | none | applies 6 | refuse |
| `jpeg-exif-double` | JPEG Exif orientation | double | none | none | applies 6 | refuse |
| `jpeg-exif-label-00ff` | JPEG Exif orientation | label Exif\0\xff | applies 6 | none | none | refuse |
| `jpeg-exif-label-0058` | JPEG Exif orientation | label Exif\0X | applies 6 | none | none | refuse |
| `jpeg-exif-label-lower-case` | JPEG Exif orientation | label exif\0\0 | none | none | none | drop APP1 |
| `jpeg-exif-no-label` | JPEG Exif orientation | no label | none | none | none | drop APP1 |
| `jpeg-exif-after-xmp` | JPEG Exif orientation | after an XMP APP1 | applies 6 | none | applies 6 | refuse |
| `jpeg-exif-before-xmp` | JPEG Exif orientation | before an XMP APP1 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-twice-6-3` | JPEG Exif orientation | two Exif APP1, 6 then 3 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-twice-1-6` | JPEG Exif orientation | two Exif APP1, 1 then 6 | none | none | none | drop APP1 Exif |
| `jpeg-exif-00ff-then-0000` | JPEG Exif orientation | Exif\0\xff with 3, then Exif\0\0 with 6 | applies 3 | none | applies 6 | refuse |
| `jpeg-exif-directory-count-past-segment` | JPEG Exif orientation | a directory counting more entries than the segment holds | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-after-sof` | JPEG Exif orientation | after SOF | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-after-jfif` | JPEG Exif orientation | after JFIF | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-exif-between-scans` | JPEG Exif orientation | between the scans of a progressive picture | none | none | none | drop APP1 Exif |
| `jpeg-exif-continued` | JPEG Exif orientation | a directory running on into the next Exif APP1 | none | none | applies 6 | refuse |
| `jpeg-exif-label-twice` | JPEG Exif orientation | label Exif\0\0 twice | none | none | applies 6 | refuse |
| `jpeg-exif-not-tiff` | JPEG Exif orientation | not a TIFF structure | none | none | none | drop APP1 Exif |
| `jpeg-exif-not-tiff-with-density` | JPEG Exif orientation | not a TIFF structure, beside a JFIF with a density | none | none | fails | refuse |
| `jpeg-xmp-attribute` | JPEG XMP orientation | an attribute | none | none | applies 6 | refuse |
| `jpeg-xmp-element` | JPEG XMP orientation | an element | none | none | applies 6 | refuse |
| `jpeg-xmp-after-exif-without` | JPEG XMP orientation | after an Exif APP1 without orientation | none | none | applies 6 | refuse |
| `jpeg-xmp-beside-exif-unknown-type` | JPEG XMP orientation | beside an Exif orientation entry of type 0 | none | none | applies 6 | refuse |
| `jpeg-xmp-beside-exif-1` | JPEG XMP orientation | with 6 beside an Exif APP1 with 1 | none | none | none | drop APP1 Exif; drop APP1 XMP |
| `jpeg-xmp-beside-exif-6` | JPEG XMP orientation | with 3 beside an Exif APP1 with 6 | applies 6 | applies 6 | applies 6 | rotate to 8x16 |
| `jpeg-xmp-beside-exif-not-tiff` | JPEG XMP orientation | beside an Exif APP1 that is not a TIFF structure | none | none | none | drop APP1 Exif; drop APP1 XMP |
| `jpeg-xmp-twice-1-6` | JPEG XMP orientation | twice, 1 then 6 | none | none | applies 6 | refuse |
| `jpeg-xmp-twice-6-1` | JPEG XMP orientation | twice, 6 then 1 | none | none | none | drop APP1 XMP |
| `jpeg-xmp-value-9` | JPEG XMP orientation | value 9 | none | none | none | drop APP1 XMP |
| `jpeg-xmp-in-a-comment` | JPEG XMP orientation | named in an XML comment | none | none | applies 6 | refuse |
| `jpeg-xmp-extended` | JPEG XMP orientation | in an extended XMP APP1 | none | none | none | drop APP1 XMP |
| `jpeg-xmp-between-scans` | JPEG XMP orientation | between the scans of a progressive picture | none | none | none | drop APP1 XMP |
| `jpeg-jfif-rgb-named` | JPEG JFIF | components named R, G, B, a JFIF (control) | applies | applies | applies | keep |
| `jpeg-jfif-rgb-named-none` | JPEG JFIF | components named R, G, B, no JFIF | ignores | ignores | ignores | keep |
| `jpeg-jfif-rgb-named-thumbnail` | JPEG JFIF | components named R, G, B, a JFIF with a thumbnail | applies | applies | applies | rewrite APP0 JFIF |
| `jpeg-jfif-rgb-named-13` | JPEG JFIF | components named R, G, B, a JFIF of 13 bytes | ignores | ignores | ignores | drop APP0 JFIF |
| `jpeg-jfif-rgb-named-jfxx` | JPEG JFIF | components named R, G, B, a JFXX only | ignores | ignores | ignores | drop APP0 JFXX |
| `jpeg-jfif-rgb-named-version-9` | JPEG JFIF | components named R, G, B, a JFIF of version 9.9 | applies | applies | applies | keep |
| `jpeg-jfif-rgb-named-after-sof` | JPEG JFIF | components named R, G, B, a JFIF after SOF | applies | applies | applies | keep |
| `jpeg-jfif-twice` | JPEG JFIF | twice | ignores | ignores | ignores | drop APP0 JFIF |
| `jpeg-jfif-longer` | JPEG JFIF | bytes after its fourteen | ignores | ignores | ignores | rewrite APP0 JFIF |
| `jpeg-jfif-6` | JPEG JFIF | a JFIF of 6 bytes | draws | draws | fails | refuse |
| `jpeg-adobe-0` | JPEG Adobe | transform 0 on YCbCr data | applies | applies | applies | keep |
| `jpeg-adobe-1` | JPEG Adobe | transform 1 (control) | ignores | ignores | ignores | keep |
| `jpeg-adobe-11` | JPEG Adobe | transform 0, 11 bytes | ignores | ignores | ignores | drop APP14 Adobe |
| `jpeg-adobe-6` | JPEG Adobe | 6 bytes | draws | draws | fails | refuse |
| `jpeg-adobe-14` | JPEG Adobe | transform 0, 14 bytes | applies | applies | applies | rewrite APP14 Adobe |
| `jpeg-adobe-twice-1-0` | JPEG Adobe | twice, 1 then 0 | applies | applies | applies | drop APP14 Adobe |
| `jpeg-adobe-twice-0-1` | JPEG Adobe | twice, 0 then 1 | ignores | ignores | ignores | drop APP14 Adobe |
| `jpeg-adobe-after-sof` | JPEG Adobe | transform 0, after SOF | applies | applies | applies | keep |
| `jpeg-adobe-between-scans` | JPEG Adobe | transform 0, between progressive scans | ignores | ignores | ignores | keep |
| `jpeg-adobe-with-jfif` | JPEG Adobe | transform 0 beside a JFIF | ignores | ignores | ignores | keep |
| `jpeg-icc-one` | JPEG ICC | one segment (control) | applies | applies | ignores | keep |
| `jpeg-icc-two` | JPEG ICC | two segments in order | applies | applies | ignores | keep |
| `jpeg-icc-two-reversed` | JPEG ICC | two segments, 2 then 1 | applies | applies | ignores | keep |
| `jpeg-icc-three-shuffled` | JPEG ICC | three segments, 3, 1, 2 | applies | applies | ignores | keep |
| `jpeg-icc-numbered-1-twice` | JPEG ICC | two segments both numbered 1 | ignores | ignores | ignores | refuse |
| `jpeg-icc-one-of-two` | JPEG ICC | one segment that says 1 of 2 | ignores | ignores | ignores | refuse |
| `jpeg-icc-numbered-0` | JPEG ICC | one segment numbered 0 | ignores | ignores | ignores | refuse |
| `jpeg-icc-bytes-after` | JPEG ICC | bytes after the profile | applies | applies | ignores | refuse |
| `jpeg-icc-no-acsp` | JPEG ICC | no acsp signature | ignores | applies | ignores | refuse |
| `jpeg-icc-two-profiles` | JPEG ICC | two profiles, each 1 of 1 | applies | ignores | ignores | refuse |
| `jpeg-icc-header-shorter` | JPEG ICC | a header size short of the data | ignores | ignores | ignores | refuse |
| `jpeg-icc-label-only` | JPEG ICC | a label with no number, then a profile | applies | applies | fails | refuse |
| `jpeg-icc-after-sof` | JPEG ICC | after SOF | applies | applies | ignores | keep |
| `jpeg-icc-between-scans` | JPEG ICC | between progressive scans | ignores | ignores | ignores | keep |
| `jpeg-com` | JPEG other segments | COM | ignores | ignores | ignores | drop COM |
| `jpeg-app13` | JPEG other segments | APP13 Photoshop | ignores | ignores | ignores | drop APP13 |
| `jpeg-app15` | JPEG other segments | APP15 | ignores | ignores | ignores | drop APP15 |
| `jpeg-mpf` | JPEG other segments | APP2 MPF and a second picture after EOI | ignores | ignores | ignores | drop APP2 MPF; drop bytes after EOI |
| `jpeg-trailer` | JPEG other segments | bytes after EOI | ignores | ignores | ignores | drop bytes after EOI |
| `jpeg-table-after-scan` | JPEG other segments | DQT after the last scan | ignores | ignores | ignores | drop DQT |
| `jpeg-table-byte-after` | JPEG other segments | DQT with a byte after its table | fails | fails | fails | refuse |
| `jpeg-no-eoi` | JPEG other segments | no EOI | applies | applies | fails | refuse |
| `webp-exif-short-II` | WebP EXIF orientation | short II | none | none | applies 6 | refuse |
| `webp-exif-short-MM` | WebP EXIF orientation | short MM | none | none | applies 6 | refuse |
| `webp-exif-long` | WebP EXIF orientation | long | none | none | applies 6 | refuse |
| `webp-exif-long-count-2` | WebP EXIF orientation | long count 2 | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-sshort` | WebP EXIF orientation | sshort | none | none | applies 6 | refuse |
| `webp-exif-byte` | WebP EXIF orientation | byte | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-ascii` | WebP EXIF orientation | ascii | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-count-2` | WebP EXIF orientation | count 2 | none | none | applies 6 | refuse |
| `webp-exif-value-9` | WebP EXIF orientation | value 9 | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-value-0` | WebP EXIF orientation | value 0 | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-two-entries-6-then-3` | WebP EXIF orientation | two entries 6 then 3 | none | none | applies 3 | refuse |
| `webp-exif-after-another-tag` | WebP EXIF orientation | after another tag | none | none | applies 6 | refuse |
| `webp-exif-second-directory-only` | WebP EXIF orientation | second directory only | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-directory-at-16` | WebP EXIF orientation | directory at 16 | none | none | applies 6 | refuse |
| `webp-exif-orientation-1` | WebP EXIF orientation | orientation 1 | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-sbyte` | WebP EXIF orientation | sbyte | none | none | applies 6 | refuse |
| `webp-exif-float` | WebP EXIF orientation | float | none | none | applies 6 | refuse |
| `webp-exif-rational` | WebP EXIF orientation | rational | none | none | applies 6 | refuse |
| `webp-exif-double` | WebP EXIF orientation | double | none | none | applies 6 | refuse |
| `webp-exif-labelled` | WebP EXIF orientation | with an Exif\0\0 label | none | none | applies 6 | refuse |
| `webp-exif-flag-off` | WebP EXIF orientation | EXIF flag off | none | none | none | drop EXIF |
| `webp-exif-before-bitstream` | WebP EXIF orientation | before the bitstream | none | none | applies 6 | refuse |
| `webp-exif-lossy` | WebP EXIF orientation | lossy, as cwebp -metadata exif writes it | none | none | applies 6 | refuse |
| `webp-exif-twice-1-6` | WebP EXIF orientation | twice, 1 then 6 | none | none | none | rewrite VP8X; drop EXIF |
| `webp-exif-not-tiff` | WebP EXIF orientation | not a TIFF structure | none | none | fails | refuse |
| `webp-xmp-flagged` | WebP XMP orientation | XMP flag on | none | none | applies 6 | refuse |
| `webp-xmp-flag-off` | WebP XMP orientation | XMP flag off | none | none | none | drop XMP |
| `webp-xmp-before-bitstream` | WebP XMP orientation | before the bitstream | none | none | applies 6 | refuse |
| `webp-xmp-twice-1-6` | WebP XMP orientation | twice, 1 then 6 | none | none | none | rewrite VP8X; drop XMP |
| `webp-xmp-beside-exif-1` | WebP XMP orientation | with 6 beside an EXIF with 1 | none | none | none | rewrite VP8X; drop EXIF; drop XMP |
| `webp-xmp-beside-exif-flag-off` | WebP XMP orientation | with 6 beside an EXIF without orientation whose flag is off | none | none | applies 6 | refuse |
| `webp-iccp-control` | WebP ICCP | before the bitstream (control) | applies | applies | ignores | keep |
| `webp-iccp-flag-off` | WebP ICCP | ICC flag off | ignores | ignores | ignores | keep |
| `webp-iccp-flag-without-chunk` | WebP ICCP | ICC flag on, no ICCP | ignores | ignores | ignores | rewrite VP8X |
| `webp-iccp-after-bitstream` | WebP ICCP | after the bitstream | applies | applies | ignores | move VP8L, ICCP |
| `webp-iccp-twice` | WebP ICCP | twice | applies | applies | ignores | drop ICCP |
| `webp-iccp-not-a-profile` | WebP ICCP | not a profile | ignores | ignores | ignores | refuse |
| `webp-iccp-bytes-after` | WebP ICCP | bytes after the profile | applies | applies | ignores | refuse |
| `webp-iccp-not-a-profile-then-profile` | WebP ICCP | not a profile, then a profile | ignores | ignores | ignores | refuse |
| `webp-alph-control` | WebP ALPH | before VP8, alpha flag on (control) | applies | applies | applies | keep |
| `webp-alph-flag-off` | WebP ALPH | alpha flag off | ignores | ignores | ignores | refuse |
| `webp-alph-twice` | WebP ALPH | twice | fails | fails | fails | refuse |
| `webp-alph-after-vp8` | WebP ALPH | after VP8 | fails | fails | fails | refuse |
| `webp-alph-before-vp8l` | WebP ALPH | before VP8L | fails | fails | fails | refuse |
| `webp-alph-apart` | WebP ALPH | an unknown chunk between it and VP8 | fails | fails | fails | refuse |
| `webp-simple-lossy` | WebP chunks | simple lossy (control) | ignores | ignores | ignores | keep |
| `webp-second-bitstream` | WebP chunks | a second VP8L | fails | fails | fails | refuse |
| `webp-simple-second-bitstream` | WebP chunks | a simple file, a second VP8L | ignores | ignores | ignores | drop VP8L |
| `webp-unknown` | WebP chunks | an unknown chunk | ignores | ignores | ignores | drop ABCD |
| `webp-xmp` | WebP chunks | XMP | ignores | ignores | ignores | rewrite VP8X; drop XMP |
| `webp-vp8x-12` | WebP chunks | a VP8X of 12 bytes | fails | fails | fails | refuse |
| `webp-vp8x-canvas` | WebP chunks | a VP8X canvas of 17x8 | fails | fails | fails | refuse |
| `webp-frame-in-picture` | WebP chunks | an ANMF, animation flag off | fails | fails | fails | refuse |
| `webp-anim-in-picture` | WebP chunks | an ANIM, animation flag off | fails | fails | fails | refuse |
| `webp-riff-trailer` | WebP chunks | bytes after the RIFF size | ignores | ignores | ignores | drop bytes after the RIFF |
| `webp-anim-control` | WebP ANIM and ANMF | loop 3 (control) | rep 2 | rep 2 | loop 3 | keep |
| `webp-anim-anim-twice` | WebP ANIM and ANMF | ANIM twice, 3 then 5 | rep 2 | rep 2 | loop 3 | drop ANIM |
| `webp-anim-anim-missing` | WebP ANIM and ANMF | no ANIM | fails | fails | fails | keep |
| `webp-anim-anim-8` | WebP ANIM and ANMF | an ANIM of 8 bytes | rep 2 | rep 2 | loop 3 | rewrite ANIM |
| `webp-anim-anim-after-frames` | WebP ANIM and ANMF | ANIM after the frames | fails | fails | fails | keep |
| `webp-anim-frame-unknown-inside` | WebP ANIM and ANMF | an unknown chunk inside a frame | rep 2 | rep 2 | loop 3 | rewrite ANMF |
| `webp-anim-flag-off` | WebP ANIM and ANMF | animation flag off, frames present | fails | fails | fails | refuse |
| `webp-anim-turned` | WebP ANIM and ANMF | orientation 6 | none | none | applies 6 | refuse |
<!-- inventory:end -->
