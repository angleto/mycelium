import { describe, expect, it } from 'vitest'
import { pngScale, standaloneSvg, svgDataUrl } from './diagramExport'

// The shape mermaid 11 emits for a flowchart, trimmed: inline-page sizing
// (width 100%, a max-width style, no height) and HTML labels inside a
// <foreignObject>, serialised HTML-style with an unclosed <br>.
const MERMAID_LIKE =
  '<svg id="mmd-1" width="100%" xmlns="http://www.w3.org/2000/svg" class="flowchart" ' +
  'style="max-width: 412.5px;" viewBox="-8 -8 412.5 230.25" role="graphics-document document">' +
  '<style>#mmd-1{font-family:"trebuchet ms";}</style>' +
  '<g><foreignObject width="60" height="24"><div xmlns="http://www.w3.org/1999/xhtml">' +
  '<span class="nodeLabel">one<br>two</span></div></foreignObject></g></svg>'

describe('standaloneSvg', () => {
  it('gives the diagram an intrinsic size from its viewBox, rounded up', () => {
    const out = standaloneSvg(MERMAID_LIKE)
    expect(out).not.toBeNull()
    expect(out!.size).toEqual({ w: 413, h: 231 })
    const doc = new DOMParser().parseFromString(out!.markup, 'image/svg+xml')
    const root = doc.documentElement
    expect(root.getAttribute('width')).toBe('413')
    expect(root.getAttribute('height')).toBe('231')
    // The inline-page cap is gone: in a file it only fights the width.
    expect(root.getAttribute('style') ?? '').not.toMatch(/max-width/)
  })

  it('writes well-formed XML even though mermaid emitted HTML-style labels', () => {
    // An XML parse of mermaid's own string fails on the bare <br>; this is
    // the reason the module parses as HTML. If it ever regressed, the
    // downloaded .svg would not open and the viewer's <img> would be blank.
    const raw = new DOMParser().parseFromString(MERMAID_LIKE, 'image/svg+xml')
    expect(raw.getElementsByTagName('parsererror').length).toBeGreaterThan(0)

    // Observed failing on the first version of standaloneSvg, which did not
    // drop the label <div>'s literal xmlns: the serializer wrote it twice
    // ("1:275: duplicate attribute: xmlns") and this parse returned a
    // parsererror.
    const out = standaloneSvg(MERMAID_LIKE)!
    const doc = new DOMParser().parseFromString(out.markup, 'image/svg+xml')
    expect(doc.getElementsByTagName('parsererror')).toHaveLength(0)
    expect(doc.documentElement.namespaceURI).toBe('http://www.w3.org/2000/svg')
    // The label survives, in the XHTML namespace a renderer needs.
    const span = doc.getElementsByTagName('span')[0]
    expect(span.namespaceURI).toBe('http://www.w3.org/1999/xhtml')
    expect(span.textContent).toBe('onetwo')
  })

  it('falls back to numeric width and height when there is no viewBox', () => {
    const out = standaloneSvg('<svg width="120" height="80.5"><g/></svg>')
    expect(out!.size).toEqual({ w: 120, h: 81 })
  })

  it('refuses markup with no <svg> or no usable extent', () => {
    expect(standaloneSvg('<p>not a diagram</p>')).toBeNull()
    expect(standaloneSvg('<svg width="100%"><g/></svg>')).toBeNull()
    expect(standaloneSvg('<svg viewBox="0 0 0 10"><g/></svg>')).toBeNull()
  })
})

describe('svgDataUrl', () => {
  it('round-trips the markup', () => {
    const out = standaloneSvg(MERMAID_LIKE)!
    const url = svgDataUrl(out)
    expect(url.startsWith('data:image/svg+xml;charset=utf-8,')).toBe(true)
    expect(decodeURIComponent(url.slice(url.indexOf(',') + 1))).toBe(out.markup)
  })
})

describe('pngScale', () => {
  it('is 2x for an ordinary diagram', () => {
    expect(pngScale({ w: 1200, h: 800 })).toBe(2)
  })

  it('drops below 2x to keep a huge diagram inside the canvas area limit', () => {
    const size = { w: 6000, h: 4000 }
    const k = pngScale(size)
    expect(k).toBeLessThan(2)
    expect(size.w * k * size.h * k).toBeLessThanOrEqual(16_000_000 + 1)
  })

  it('keeps a very long diagram inside the per-side limit', () => {
    const size = { w: 20000, h: 50 }
    expect(size.w * pngScale(size)).toBeLessThanOrEqual(16384)
  })
})
