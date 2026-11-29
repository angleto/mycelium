// Hand the browser a file to save.
//
// Extracted from RichEditor, which held the SPA's only text-download
// helper, so that a second caller does not become a seventh private copy
// of the Blob/objectURL dance (the existing copies already revoke on
// three different schedules, which is how you can tell nobody owns it).
//
// Content built in memory (text, a blob), a response already fetched, or
// a URL the page already holds (an image shown in the viewer). Downloads
// that stream an authenticated response and hand the object URL to
// ``window.open`` keep their own handling, because that needs a far later
// revoke than the one here.

/** Strip what is unsafe or awkward in a filename across macOS / Windows
 *  / Linux, control characters included -- a newline reaching the
 *  ``download`` attribute is a real hazard, not a cosmetic one. Runs of
 *  whitespace collapse, the result is capped at 120 characters, and
 *  ``fallback`` stands in when nothing usable survives. */
export function sanitizeFilename(name: string | undefined, fallback = 'untitled'): string {
  const s = (name ?? '').trim()
  if (!s) return fallback
  const FORBIDDEN = /[\\/:*?"<>|]|\p{Cc}/gu
  const cleaned = s.replace(FORBIDDEN, '-').replace(/\s+/g, ' ').trim()
  return (cleaned || fallback).slice(0, 120)
}

/** Save ``content`` as ``filename``. */
export function downloadText(filename: string, mime: string, content: string): void {
  downloadBlob(filename, new Blob([content], { type: mime }))
}

/** Save ``blob`` as ``filename``. The object URL is revoked on the next
 *  tick: the click has already consumed it by then, and holding it longer
 *  only leaks the blob. */
export function downloadBlob(filename: string, blob: Blob): void {
  const url = URL.createObjectURL(blob)
  clickDownload(url, filename)
  setTimeout(() => URL.revokeObjectURL(url), 0)
}

/** Save what an existing URL points at, without taking ownership of it: an
 *  object URL handed in here belongs to a cache that other viewers of the
 *  same image still read, so it is never revoked here.
 *
 *  The ``download`` attribute is honoured only for same-origin, blob: and
 *  data: URLs. A cross-origin image (an absolute http link in a note) would
 *  instead NAVIGATE the tab away from the app, so it opens in a new tab,
 *  where the browser's own "Save image" applies. */
export function downloadUrl(url: string, filename: string): void {
  let sameOrigin: boolean
  try {
    const u = new URL(url, window.location.href)
    sameOrigin = u.protocol === 'blob:' || u.protocol === 'data:' || u.origin === window.location.origin
  } catch {
    sameOrigin = false
  }
  clickDownload(url, filename, !sameOrigin)
}

function clickDownload(url: string, filename: string, newTab = false): void {
  const a = document.createElement('a')
  a.href = url
  a.download = filename
  a.rel = 'noopener'
  if (newTab) a.target = '_blank'
  document.body.append(a)
  a.click()
  a.remove()
}

/** The filename a server chose, out of its ``Content-Disposition``.
 *  Returns '' when the header is absent or unparsable, so the caller
 *  can fall back to a name of its own rather than downloading
 *  something called "download". */
export function filenameFromContentDisposition(header: string | null): string {
  if (!header) return ''
  const m = /filename\*?=(?:UTF-8'')?"?([^";]+)"?/i.exec(header)
  return m ? decodeURIComponent(m[1]) : ''
}

/** Save an already-fetched response body under the name the server
 *  asked for, falling back to ``fallback``. Separate from
 *  {@link downloadText} because the bytes came off the network: the
 *  caller has already checked ``res.ok`` and handled the error body. */
export async function downloadResponse(res: Response, fallback: string): Promise<void> {
  const blob = await res.blob()
  downloadBlob(filenameFromContentDisposition(res.headers.get('content-disposition')) || fallback, blob)
}
