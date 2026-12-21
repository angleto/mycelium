import { afterEach, beforeEach, describe, expect, it } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { NavigationType, Router, type Location, type Navigator, type To } from 'react-router-dom'
import { useSearchBoxText } from './useSearchBoxText'

// The router is the seam: these tests mount the hook under react-router's own
// <Router> and decide which location it renders and when, which a browser
// cannot be made to do. The navigator double records the navigations the box
// asks for, as the browser history would receive them, and applies none.
//
// Seen failing, 21 December 2026, each against the version carrying the
// defect it names:
// - "does not adopt the echo of an earlier write" with the hook adopting
//   every navigation (the echo check removed): the box went back to "a".
// - "adopts Back onto an entry the box wrote" with the echo check reading the
//   state marker alone, without the navigation type: the box kept "bar".
// - "follows each navigation after a keystroke" with round 1's rule
//   (c2a1c0a9, ported to the hook): the box stayed on "alfab".

type Written = { to: To; state: unknown }

let host: HTMLDivElement
let root: Root
let written: Written[]

const navigator: Navigator = {
  createHref: (to) => (typeof to === 'string' ? to : `${to.pathname ?? ''}${to.search ?? ''}`),
  go: () => {},
  push: (to, state) => {
    written.push({ to, state })
  },
  replace: (to, state) => {
    written.push({ to, state })
  },
}

function Box() {
  const [text, setText] = useSearchBoxText('q')
  return <input aria-label="search" value={text} onChange={(e) => setText(e.target.value)} />
}

function at(search: string, key: string, state: unknown = null): Location {
  return { pathname: '/tasks', search, hash: '', state, key }
}

function render(location: Location, navigationType: NavigationType) {
  act(() => {
    root.render(
      <Router location={location} navigationType={navigationType} navigator={navigator}>
        <Box />
      </Router>,
    )
  })
}

function type(next: string) {
  // As a person's edit arrives: React's own value setter is bypassed, else it
  // sees no change and calls no handler.
  const input = host.querySelector('input') as HTMLInputElement
  const setValue = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
  act(() => {
    setValue.call(input, next)
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
}

function box(): string {
  return (host.querySelector('input') as HTMLInputElement).value
}

function searchOf(w: Written): string {
  return typeof w.to === 'string' ? w.to : (w.to.search ?? '')
}

// The location the history holds after the box's write number ``i``.
function echoOf(i: number, key: string): Location {
  const w = written[i]
  return at(searchOf(w), key, w.state)
}

beforeEach(() => {
  written = []
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

describe('useSearchBoxText', () => {
  it('starts from the URL and writes each keystroke to it with replace', () => {
    render(at('?q=alfa', 'k0'), NavigationType.Pop)
    expect(box()).toBe('alfa')
    type('alfab')
    expect(box()).toBe('alfab')
    expect(written).toHaveLength(1)
    expect(searchOf(written[0])).toBe('?q=alfab')
    type('')
    expect(searchOf(written[1])).toBe('')
  })

  it('does not adopt the echo of an earlier write', () => {
    // A router that delivers the URL of the first keystroke after the second
    // was typed. React 19.2 with react-router 7.15 has not been seen doing it;
    // the box must not depend on that.
    render(at('', 'k0'), NavigationType.Pop)
    type('a')
    type('ab')
    render(echoOf(0, 'k1'), NavigationType.Replace)
    expect(box()).toBe('ab')
    render(echoOf(1, 'k2'), NavigationType.Replace)
    expect(box()).toBe('ab')
  })

  it('adopts Back onto an entry the box wrote', () => {
    render(at('', 'k0'), NavigationType.Pop)
    type('foo')
    const fooEntry = echoOf(0, 'k1')
    render(fooEntry, NavigationType.Replace)
    // A link to q=bar, then Back to the entry the box wrote.
    render(at('?q=bar', 'k2'), NavigationType.Push)
    expect(box()).toBe('bar')
    render(fooEntry, NavigationType.Pop)
    expect(box()).toBe('foo')
  })

  it('follows each navigation after a keystroke the router has not rendered yet', () => {
    render(at('?q=alfa', 'k0'), NavigationType.Pop)
    type('alfab')
    // Entries pushed outside the router all carry the key "default".
    render(at('?q=zeta', 'default'), NavigationType.Pop)
    expect(box()).toBe('zeta')
    render(at('?q=omega', 'default'), NavigationType.Pop)
    expect(box()).toBe('omega')
  })

  it('adopts a replace that is not the box writing', () => {
    render(at('?q=alfa', 'k0'), NavigationType.Pop)
    render(at('?q=beta&filter=x', 'k1'), NavigationType.Replace)
    expect(box()).toBe('beta')
  })
})
