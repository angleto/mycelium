# ADR-0088: The server alone decides what an attachment may render as, and the SPA reads it off the response

Status: Accepted (2026-12-02; stored XSS found by an independent review of
task 31b52ece, fixed under task 66307e1c, project mycelium)
Relates to: ADR-0087 (the streaming upload capability, which widened who can
store a file).

This record decides that whether an attachment's bytes may be rendered by a
browser is decided once, by the download route, as an allowlist of types;
and that the SPA never builds a renderable `blob:` URL from attachment bytes
unless that route served them `inline`.

## Context

The SPA fetches attachments with the session's bearer and shows them through
`URL.createObjectURL`. A `blob:` URL inherits the app's origin, and a
browser renders it by the Blob's type, which was the stored type. Measured
on 2026-12-02:

| what | measured |
|---|---|
| `openAttachment` | decided "preview" from the link's file name, then opened the blob of the stored type in a new tab: `text/html` linked as `report.pdf` ran in the app origin |
| Attachments panel | the same blob pattern for thumbnails, the preview iframe and downloads; `useAuthBlobUrl` for embeds |
| download route | `inline` for every `image/*`, `audio/*`, `video/*`, `text/*` except a denylist of four types; `text/xsl` and `image/x+xml` were served inline, and browsers render XML types as documents |
| stored type | the uploader's declaration on the streaming path, and on the buffered path when libmagic is absent |
| CSP | none with a `script-src`; nginx sends only `frame-ancestors` |

Content-Disposition and `nosniff` did not apply: the bytes never reached the
browser as a navigation to the download route, only as a blob.

## Decision

1. `_is_inline_safe` in the download route is an allowlist: PDF, the raster
   image types, plain text, Markdown, CSV and TSV, and any audio or video
   subtype without a structured-syntax suffix. SVG is a download.
2. `web/src/lib/attachmentBlob.ts` turns a download response into a Blob
   that keeps its type only when the response was served `inline`, and is
   otherwise retyped `application/octet-stream`, which a browser downloads.
   Every SPA site that makes an object URL from attachment bytes goes
   through it.
3. `openAttachment` still opens the tab before the fetch (a popup opened
   after an `await` is blocked), and closes it to download instead when the
   response was not served inline.

## Consequences

- One list decides rendering, on the server. The SPA holds no second list
  that could drift from it: it reads the verdict off each response.
- SVG attachments no longer preview; they download.
- An attachment whose stored type is wrong in the safe direction (a real PDF
  stored as octet-stream) downloads instead of previewing.

What this does not protect against:

- A type on the allowlist whose renderer has its own flaw (a PDF viewer
  exploit) is out of reach of this record.
- An object URL made outside `attachmentBlob` from attachment bytes would
  reopen the hole. There is no lint for it: the SPA sites that make object
  URLs from server-generated documents (invoices, exports) and from the
  person's own recordings are not attachment downloads and were left alone.
- No `script-src` Content-Security-Policy is added. It would be the second
  wall behind this one and is not part of this record.

## Alternatives rejected

- **Keep the denylist and add the XML types.** A denylist fails open on the
  next type nobody listed, which is how `text/xsl` got through.
- **A second allowlist in the SPA, by type or by extension.** Two lists that
  must agree, one of them keyed on a file name the uploader chose.
- **Refuse to store active types at upload.** A person may legitimately
  attach an HTML file; what must not happen is rendering it in the app's
  origin, and that is decided where it is rendered.
