// The arithmetic behind the image viewer's zoom and pan, kept free of the
// DOM so it can be tested by itself.
//
// A view is the transform `translate(x, y) scale(scale)` applied, with
// `transform-origin: 0 0`, to content of natural size w x h inside a
// viewport. A content point p lands at (x + p * scale) on screen, so
// zooming "around" a screen point s keeps the content point under s fixed:
// x' = s - (s - x) * (scale' / scale). Everything else here follows from
// that one relation.

export interface View {
  scale: number
  x: number
  y: number
}

export interface Size {
  w: number
  h: number
}

// Below 5% even a large diagram is a smudge; past 32x a pixel of a small
// screenshot fills a phone screen. Both bounds are generous on purpose: the
// fit scale of a huge diagram can be well under 1 and must stay reachable.
export const MIN_SCALE = 0.05
export const MAX_SCALE = 32

/** One wheel notch or one button press. 1.25 keeps eight presses at ~6x,
 *  which is the range a person zooms through on a dense diagram. */
export const ZOOM_STEP = 1.25

export function clampScale(scale: number): number {
  return Math.min(MAX_SCALE, Math.max(MIN_SCALE, scale))
}

/** The view that shows the whole content centred in the viewport, never
 *  enlarged past its natural size (a small image is not blown up into a
 *  blur just because the screen is big). */
export function fitView(content: Size, viewport: Size): View {
  if (content.w <= 0 || content.h <= 0 || viewport.w <= 0 || viewport.h <= 0) {
    return { scale: 1, x: 0, y: 0 }
  }
  const scale = clampScale(Math.min(1, viewport.w / content.w, viewport.h / content.h))
  return {
    scale,
    x: (viewport.w - content.w * scale) / 2,
    y: (viewport.h - content.h * scale) / 2,
  }
}

/** The view at natural size (1:1), centred. */
export function actualSizeView(content: Size, viewport: Size): View {
  return {
    scale: 1,
    x: (viewport.w - content.w) / 2,
    y: (viewport.h - content.h) / 2,
  }
}

/** Multiply the scale by `factor`, keeping the content point under the
 *  screen point (sx, sy) where it is. The factor is applied to the clamped
 *  result, so a zoom that hits a bound stops there instead of drifting. */
export function zoomAt(view: View, factor: number, sx: number, sy: number): View {
  const scale = clampScale(view.scale * factor)
  const k = scale / view.scale
  return {
    scale,
    x: sx - (sx - view.x) * k,
    y: sy - (sy - view.y) * k,
  }
}

export function panBy(view: View, dx: number, dy: number): View {
  return { scale: view.scale, x: view.x + dx, y: view.y + dy }
}

/** The zoom factor one wheel event asks for. A mouse notch reports ~100px
 *  of deltaY and should be one ZOOM_STEP; a trackpad reports many small
 *  deltas and should zoom smoothly, so the factor is exponential in the
 *  delta rather than one step per event. Line-mode deltas (Firefox) are
 *  converted to pixels first. */
export function wheelFactor(deltaY: number, deltaMode: number): number {
  const px = deltaMode === 1 ? deltaY * 33 : deltaMode === 2 ? deltaY * 800 : deltaY
  return Math.pow(ZOOM_STEP, -px / 100)
}
