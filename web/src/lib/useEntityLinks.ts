import { useEffect } from 'react'
import type { NavigateFunction } from 'react-router-dom'
import { getCachedLookup, lookupPrefix, RESOLVE_ID, type LookupOut } from './prefixLookup'

// One capture-phase interceptor for the click targets that are not router
// links because they cannot be: a written reference's chip (EntityRef,
// task dd291bc6) renders as a plain anchor in every root, including the
// editor's widgets, which have no router above them.
//
//   * `data-entity-route` -- a resolved chip: navigate in the app. A
//     Cmd/Ctrl/Shift click (and a middle click, which is not a `click`) is
//     left to the browser, which opens the anchor's `href` in a new tab.
//   * `data-entity-prefix` without a route -- a mark over a code that may
//     not be resolved yet, outside an editor: resolve it (the cache
//     is warmed by the editor's resolver loop, so this is usually
//     synchronous) and route, falling back to the /t/:prefix resolver
//     route (a friendly 404 / disambiguator) when nothing is cached.
//
// Every other link a reader can click comes from MarkdownView, which marks
// its own attachment links `md-att` with a preventDefault on them. What
// keeps that true is the invariant asserted in Markdown.test.tsx: an
// attachment href reaching the DOM without `md-att` navigates in the clear
// and answers 401, because the route is bearer-authenticated. If that test
// fails, the fix is the renderer, or a fallback back here -- never a
// relaxed assertion.
export function useEntityLinks(navigate: NavigateFunction): void {
  useEffect(() => {
    const onClick = (e: MouseEvent) => {
      if (e.button !== 0 || e.defaultPrevented) return
      const target = e.target as HTMLElement | null
      // Inside an editor's text a reference is something being written: a
      // click there puts the caret in it, in both views, and never leaves
      // the page. Opening it is the chip's own buttons, which sit in its bar
      // (the eye, and the open arrow, which is routed here as any chip).
      if (target?.closest('.cm-content') && !target.closest('.eref__bar')) return
      const routed = target?.closest('[data-entity-route]') as HTMLElement | null
      const route = routed?.getAttribute('data-entity-route') ?? ''
      if (route) {
        if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
        e.preventDefault()
        navigate(route)
        return
      }
      const chip = target?.closest('[data-entity-prefix]') as HTMLElement | null
      const prefix = chip?.getAttribute('data-entity-prefix') ?? ''
      if (!prefix) return
      e.preventDefault()
      // A typed `@task:` / `@note:` reference names only its kind (ADR-0096).
      const kind = chip?.getAttribute('data-entity-kind')
      const opts =
        kind === 'task' || kind === 'note' ? { ...RESOLVE_ID, kinds: [kind] as const } : RESOLVE_ID
      const go = (res: LookupOut | null) => {
        const m =
          res?.matches.find((x) => x.kind === 'task') ?? res?.matches?.[0]
        navigate(m ? m.route_url : `/t/${prefix}`)
      }
      const cached = getCachedLookup(prefix, opts)
      if (cached) go(cached)
      else
        void lookupPrefix(prefix, opts)
          .then(go)
          .catch(() => navigate(`/t/${prefix}`))
    }
    document.addEventListener('click', onClick, true)
    return () => document.removeEventListener('click', onClick, true)
  }, [navigate])
}
