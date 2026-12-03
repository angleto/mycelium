// An attachment's bytes never become a renderable blob: URL in the app's
// origin unless the server served them inline.
//
// Origin: 2026-12-02, a security review found that openAttachment opened
// `URL.createObjectURL(await res.blob())` in a new tab, so an attachment
// stored as text/html and linked as "report.pdf" ran as a page of the app.
// The openAttachment cases were observed failing that day against the code
// without attachmentBlob: the html blob was created and the tab navigated
// to it.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'

vi.mock('../api/client', () => ({ authFetch: vi.fn() }))

import { authFetch } from '../api/client'
import { attachmentBlob, servedInline } from './attachmentBlob'
import { openAttachment } from './attachmentRef'

const HTML = '<script>alert(document.domain)</script>'

function download(body: string, type: string, disposition: string): Response {
  return new Response(body, {
    status: 200,
    headers: { 'content-type': type, 'content-disposition': disposition },
  })
}

describe('attachmentBlob', () => {
  it('keeps the type the server served inline', async () => {
    const res = download('%PDF-1.4', 'application/pdf', 'inline; filename="a.pdf"')
    expect(servedInline(res)).toBe(true)
    expect((await attachmentBlob(res)).type).toBe('application/pdf')
  })

  it('makes a download of everything the server did not serve inline', async () => {
    for (const type of ['text/html', 'image/svg+xml', 'text/xsl', 'image/x+xml']) {
      const res = download(HTML, type, 'attachment; filename="report.pdf"')
      expect(servedInline(res)).toBe(false)
      const blob = await attachmentBlob(res)
      expect(blob.type).toBe('application/octet-stream')
      expect(await blob.text()).toBe(HTML)
    }
  })

  it('treats a response without a disposition as not inline', async () => {
    const res = new Response(HTML, { headers: { 'content-type': 'text/html' } })
    expect((await attachmentBlob(res)).type).toBe('application/octet-stream')
  })
})

describe('openAttachment', () => {
  const made: Blob[] = []
  let tab: { location: { href: string }; close: ReturnType<typeof vi.fn> }

  beforeEach(() => {
    made.length = 0
    tab = { location: { href: '' }, close: vi.fn() }
    vi.spyOn(window, 'open').mockReturnValue(tab as unknown as Window)
    URL.createObjectURL = vi.fn((b: Blob) => {
      made.push(b)
      return `blob:test/${made.length}`
    })
    URL.revokeObjectURL = vi.fn()
  })

  afterEach(() => {
    vi.restoreAllMocks()
  })

  it('never opens an html attachment linked as a pdf in the app origin', async () => {
    vi.mocked(authFetch).mockResolvedValue(
      download(HTML, 'text/html', 'attachment; filename="report.pdf"'),
    )
    await openAttachment('/attachments/x/download', 'report.pdf')
    expect(made.map((b) => b.type)).toEqual(['application/octet-stream'])
    expect(tab.location.href).toBe('')
    expect(tab.close).toHaveBeenCalled()
  })

  it('previews what the server served inline', async () => {
    vi.mocked(authFetch).mockResolvedValue(
      download('%PDF-1.4', 'application/pdf', 'inline; filename="a.pdf"'),
    )
    await openAttachment('/attachments/x/download', 'a.pdf')
    expect(made.map((b) => b.type)).toEqual(['application/pdf'])
    expect(tab.location.href).toBe('blob:test/1')
  })
})
