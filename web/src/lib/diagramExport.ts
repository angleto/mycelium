import type { Size } from './panZoom'

// A rendered diagram (mermaid's SVG markup) turned into something that can
// stand on its own: a standalone SVG file, an <img> source for the viewer,
// or a PNG.
//
// Mermaid's markup is written for being inlined into a page: `width="100%"`
// and a `max-width` style, no intrinsic size. As a file or as an <img> that
// has no natural size at all (an <img> of it reports whatever the browser
// guesses, 300x150 in Chromium), so the viewer could not fit it and a PNG
// would come out at a size nobody chose. The viewBox is the diagram's real
// extent, and it becomes the explicit width and height here.
//
// Parsed as HTML (DOMParser, text/html), not as XML, on purpose: mermaid's labels are HTML inside
// <foreignObject>, and its serialiser emits them HTML-style (`<br>` with no
// closing slash). An XML parse of that is a parsererror document. The HTML
// parser builds the right namespaces (SVG outside, XHTML inside the
// foreignObject), and XMLSerializer then writes a well-formed file with
// both declared.

export interface StandaloneSvg {
  markup: string
  size: Size
}

/** The standalone form of `svg`, or null when it holds no <svg> or no
 *  usable extent. */
export function standaloneSvg(svg: string): StandaloneSvg | null {
  // DOMParser, not innerHTML on a scratch element: a parsed document is
  // inert (no script runs, no image loads, no event handler fires), while
  // an element of the live document fetches an <img> and runs its onerror
  // even detached. Mermaid's output is already sanitised; this keeps the
  // parse safe on its own rather than safe because of what feeds it.
  const doc = new DOMParser().parseFromString(svg, 'text/html')
  const root = doc.body.querySelector('svg')
  if (!root) return null
  const size = svgExtent(root)
  if (!size) return null
  const out = root.cloneNode(true) as SVGSVGElement
  dropLiteralXmlns(out)
  out.setAttribute('width', String(size.w))
  out.setAttribute('height', String(size.h))
  // The inline-page sizing, which in a file only fights the width above.
  out.style.removeProperty('max-width')
  if (!out.getAttribute('style')) out.removeAttribute('style')
  return { markup: new XMLSerializer().serializeToString(out), size }
}

const XMLNS = 'http://www.w3.org/2000/xmlns/'

/**
 * Remove `xmlns` attributes that the HTML parser kept as ordinary
 * attributes. On an HTML element (mermaid's label <div>, inside the
 * foreignObject) `xmlns="…xhtml"` is just a string to the HTML parser, and
 * XMLSerializer then writes it AND the declaration the element's real
 * namespace needs: a duplicate attribute, which makes the file malformed.
 * Measured in jsdom by the test beside this module. The serializer derives
 * every declaration from the elements' namespaces, so none of these
 * literals carries information.
 */
function dropLiteralXmlns(root: Element): void {
  for (const el of [root, ...root.querySelectorAll('*')]) {
    for (const attr of [...el.attributes]) {
      const named = attr.name === 'xmlns' || attr.name.startsWith('xmlns:')
      if (named && attr.namespaceURI !== XMLNS) el.removeAttributeNode(attr)
    }
  }
}

function svgExtent(root: Element): Size | null {
  const vb = (root.getAttribute('viewBox') ?? '').trim().split(/[\s,]+/).map(Number)
  if (vb.length === 4 && vb[2] > 0 && vb[3] > 0) {
    return { w: Math.ceil(vb[2]), h: Math.ceil(vb[3]) }
  }
  const w = parseFloat(root.getAttribute('width') ?? '')
  const h = parseFloat(root.getAttribute('height') ?? '')
  // A percentage width is a layout instruction, not an extent.
  if (w > 0 && h > 0 && !/%/.test(root.getAttribute('width') ?? '')) {
    return { w: Math.ceil(w), h: Math.ceil(h) }
  }
  return null
}

/** `svg` as a data: URL. The viewer shows the diagram from one, and so does
 *  the PNG rasteriser. Nothing to revoke, so nothing to leak when a viewer
 *  closes, and nothing for React's StrictMode double effects to revoke
 *  while the viewer still shows it. */
export function svgDataUrl(svg: StandaloneSvg): string {
  return 'data:image/svg+xml;charset=utf-8,' + encodeURIComponent(svg.markup)
}

// Canvas limits. Chromium refuses a canvas side past 32767 px and an area
// past ~268M px; Safari's area limit is ~16.7M px (4096 x 4096). Staying
// under Safari's keeps the PNG working everywhere, and a diagram that large
// at 2x is still sharper than any screen it will be shown on.
const MAX_SIDE = 16384
const MAX_AREA = 16_000_000

/** The pixel ratio a PNG of `size` is drawn at: 2x for a crisp image on a
 *  high-density screen, less when 2x would exceed the canvas limits. */
export function pngScale(size: Size, wanted = 2): number {
  const bySide = MAX_SIDE / Math.max(size.w, size.h)
  const byArea = Math.sqrt(MAX_AREA / (size.w * size.h))
  return Math.min(wanted, bySide, byArea)
}

/**
 * Draw the standalone SVG onto a canvas and encode it as PNG.
 *
 * `background` fills the canvas first: mermaid draws on a transparent
 * ground, and a dark-theme diagram (light ink) saved transparent reads as
 * blank in any viewer with a white background. The caller passes the
 * surface the diagram was shown on, so the PNG looks like what was seen.
 *
 * The source is a data: URL. Measured: in Chromium a mermaid flowchart
 * with HTML labels (<foreignObject>) drawn this way leaves the canvas
 * untainted and toBlob succeeds (e2e/image-viewer.spec.ts). Not measured:
 * Firefox and Safari. A browser that does taint makes toBlob throw, and
 * the viewer then shows the error next to the buttons rather than saving
 * nothing in silence; the SVG download is unaffected either way.
 */
export function svgToPng(svg: StandaloneSvg, background: string): Promise<Blob> {
  return new Promise((resolve, reject) => {
    const img = new Image()
    img.onload = () => {
      try {
        const k = pngScale(svg.size)
        const canvas = document.createElement('canvas')
        canvas.width = Math.max(1, Math.round(svg.size.w * k))
        canvas.height = Math.max(1, Math.round(svg.size.h * k))
        const ctx = canvas.getContext('2d')
        if (!ctx) throw new Error('canvas 2d context unavailable')
        if (background) {
          ctx.fillStyle = background
          ctx.fillRect(0, 0, canvas.width, canvas.height)
        }
        ctx.drawImage(img, 0, 0, canvas.width, canvas.height)
        canvas.toBlob((b) => (b ? resolve(b) : reject(new Error('PNG encoding failed'))), 'image/png')
      } catch (e) {
        reject(e instanceof Error ? e : new Error(String(e)))
      }
    }
    img.onerror = () => reject(new Error('the diagram could not be loaded as an image'))
    img.src = svgDataUrl(svg)
  })
}
