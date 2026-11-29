import { describe, expect, it } from 'vitest'
import {
  MAX_SCALE,
  MIN_SCALE,
  ZOOM_STEP,
  actualSizeView,
  fitView,
  panBy,
  wheelFactor,
  zoomAt,
  type View,
} from './panZoom'

/** Where content point (px, py) lands on screen under `v`. */
function screenOf(v: View, px: number, py: number): [number, number] {
  return [v.x + px * v.scale, v.y + py * v.scale]
}

describe('fitView', () => {
  it('shrinks a diagram larger than the viewport to fit it, centred', () => {
    const v = fitView({ w: 4000, h: 1000 }, { w: 1000, h: 800 })
    expect(v.scale).toBeCloseTo(0.25)
    // 4000 * 0.25 = 1000 wide: flush left and right; 250 tall in 800.
    expect(v.x).toBeCloseTo(0)
    expect(v.y).toBeCloseTo((800 - 250) / 2)
  })

  it('never enlarges a small image past its natural size', () => {
    const v = fitView({ w: 200, h: 100 }, { w: 1000, h: 800 })
    expect(v.scale).toBe(1)
    expect(v.x).toBe(400)
    expect(v.y).toBe(350)
  })

  it('stays at the minimum scale for an absurdly large content', () => {
    expect(fitView({ w: 1e7, h: 10 }, { w: 100, h: 100 }).scale).toBe(MIN_SCALE)
  })

  it('answers the identity for an unmeasured content or viewport', () => {
    expect(fitView({ w: 0, h: 0 }, { w: 100, h: 100 })).toEqual({ scale: 1, x: 0, y: 0 })
    expect(fitView({ w: 10, h: 10 }, { w: 0, h: 100 })).toEqual({ scale: 1, x: 0, y: 0 })
  })
})

describe('zoomAt', () => {
  it('keeps the content point under the cursor where it is', () => {
    const start: View = { scale: 0.5, x: 30, y: -20 }
    const sx = 310
    const sy = 140
    // The content point currently under (sx, sy).
    const px = (sx - start.x) / start.scale
    const py = (sy - start.y) / start.scale
    const v = zoomAt(start, 3, sx, sy)
    expect(v.scale).toBeCloseTo(1.5)
    const [ax, ay] = screenOf(v, px, py)
    expect(ax).toBeCloseTo(sx)
    expect(ay).toBeCloseTo(sy)
  })

  it('stops at the bounds instead of drifting the view', () => {
    const atMax: View = { scale: MAX_SCALE, x: 5, y: 7 }
    expect(zoomAt(atMax, 2, 100, 100)).toEqual(atMax)
    const atMin: View = { scale: MIN_SCALE, x: 5, y: 7 }
    expect(zoomAt(atMin, 0.5, 100, 100)).toEqual(atMin)
  })

  it('in then out by the same step comes back to the same view', () => {
    const start: View = { scale: 1, x: 12, y: 34 }
    const back = zoomAt(zoomAt(start, ZOOM_STEP, 50, 60), 1 / ZOOM_STEP, 50, 60)
    expect(back.scale).toBeCloseTo(start.scale)
    expect(back.x).toBeCloseTo(start.x)
    expect(back.y).toBeCloseTo(start.y)
  })
})

describe('actualSizeView and panBy', () => {
  it('centres the content at scale 1', () => {
    expect(actualSizeView({ w: 300, h: 100 }, { w: 1000, h: 500 })).toEqual({
      scale: 1,
      x: 350,
      y: 200,
    })
  })

  it('moves the view and nothing else', () => {
    expect(panBy({ scale: 2, x: 1, y: 2 }, 10, -5)).toEqual({ scale: 2, x: 11, y: -3 })
  })
})

describe('wheelFactor', () => {
  it('makes one mouse notch (100px) one zoom step, in the right direction', () => {
    expect(wheelFactor(-100, 0)).toBeCloseTo(ZOOM_STEP)
    expect(wheelFactor(100, 0)).toBeCloseTo(1 / ZOOM_STEP)
  })

  it('treats a line-mode notch (Firefox, 3 lines) as about one notch', () => {
    const f = wheelFactor(-3, 1)
    expect(f).toBeGreaterThan(ZOOM_STEP * 0.95)
    expect(f).toBeLessThan(ZOOM_STEP * 1.05)
  })

  it('zooms a trackpad gesture smoothly: many small deltas add up to the same total', () => {
    let f = 1
    for (let i = 0; i < 10; i++) f *= wheelFactor(-10, 0)
    expect(f).toBeCloseTo(wheelFactor(-100, 0))
  })
})
