// Shared geometry for top-layer hover action bars (`.eref__bar`).
// Places the bar above the hovered line box (or below when there is no room
// above), horizontally centered near the pointer when available and clamped to
// the anchor's span and the viewport.

export const HOVER_SHOW_AFTER_MS = 350
export const HOVER_HIDE_AFTER_MS = 150
export const HOVER_GAP_PX = 6

export function placeHoverBar(
  anchor: HTMLElement,
  bar: HTMLElement,
  pointerX: number | null = null,
): void {
  const rects = Array.from(anchor.getClientRects())
  const b = bar.getBoundingClientRect()
  const bounds = anchor.getBoundingClientRect()

  let line = rects[0] ?? bounds
  if (pointerX !== null && rects.length > 1) {
    let bestDist = Infinity
    for (const r of rects) {
      const dist = pointerX < r.left ? r.left - pointerX : pointerX > r.right ? pointerX - r.right : 0
      if (dist < bestDist) {
        bestDist = dist
        line = r
      }
    }
  }

  const above = line.top - b.height - HOVER_GAP_PX
  const top = above >= HOVER_GAP_PX ? above : line.bottom + HOVER_GAP_PX

  let desiredLeft = line.left
  if (pointerX !== null) {
    const centered = pointerX - b.width / 2
    const minAnchor = Math.min(line.left, bounds.left)
    const maxAnchor = Math.max(line.right, bounds.right) - b.width
    desiredLeft =
      maxAnchor >= minAnchor
        ? Math.max(minAnchor, Math.min(centered, maxAnchor))
        : centered
  }

  const left = Math.max(
    HOVER_GAP_PX,
    Math.min(desiredLeft, window.innerWidth - b.width - HOVER_GAP_PX),
  )
  bar.style.top = `${Math.round(top)}px`
  bar.style.left = `${Math.round(left)}px`
}

export function placeHoverBarAtRect(
  rect: DOMRect,
  bar: HTMLElement,
  pointerX: number | null = null,
): void {
  const b = bar.getBoundingClientRect()
  const above = rect.top - b.height - HOVER_GAP_PX
  const top = above >= HOVER_GAP_PX ? above : rect.bottom + HOVER_GAP_PX
  const desiredLeft = pointerX !== null ? pointerX - b.width / 2 : rect.left
  const left = Math.max(
    HOVER_GAP_PX,
    Math.min(desiredLeft, window.innerWidth - b.width - HOVER_GAP_PX),
  )
  bar.style.top = `${Math.round(top)}px`
  bar.style.left = `${Math.round(left)}px`
}
