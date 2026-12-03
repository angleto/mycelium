// The bytes of an attachment download, as a Blob that is safe to hand to
// URL.createObjectURL.
//
// A blob: URL inherits the app's origin, and a browser renders it by the
// Blob's type. An attachment's stored type is whatever its uploader declared
// or a sniffer guessed, so a blob of the stored type opened in a tab or an
// iframe runs an uploaded text/html (or any XML type) as a page of the app:
// a stored XSS reachable by anyone who can attach a file (found by review,
// 2026-12-02, through openAttachment with a link named "*.pdf").
//
// The server already decides which types may render: it serves those
// `inline` and everything else `attachment` (`_is_inline_safe` in
// api/src/mycelium_api/routers/attachments.py, an allowlist). This module
// reads that verdict off the response instead of keeping a second list here
// that could drift from it: a blob keeps its type only when the response was
// served inline, and is otherwise retyped application/octet-stream, which a
// browser downloads and never renders.

const INERT = 'application/octet-stream'

/** Whether the server served this download for rendering. */
export function servedInline(res: Response): boolean {
  const disposition = res.headers.get('content-disposition') ?? ''
  return disposition.trim().toLowerCase().startsWith('inline')
}

/** The response body as a Blob whose type a browser may act on: the served
 *  type when the server said inline, otherwise an opaque binary. */
export async function attachmentBlob(res: Response): Promise<Blob> {
  const blob = await res.blob()
  // slice() retypes the same bytes without copying them through a new Blob,
  // which also holds when the blob comes from another realm (a jsdom test,
  // where `new Blob([blob])` stringifies it instead).
  return servedInline(res) ? blob : blob.slice(0, blob.size, INERT)
}
