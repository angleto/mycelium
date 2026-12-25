import { useEffect } from 'react'
import type { NavigateFunction } from 'react-router-dom'
import { getCachedLookup, lookupPrefix, referenceLookup, type LookupKind, type LookupOut } from './prefixLookup'
import { openEntity, targetOfPath } from './open'

// One capture-phase interceptor for every click that opens a task or a
// note, so that there is one way of opening them (ADR-0099): a dialog over
// the page, with an address (lib/open.ts).
//
//   * any in-app anchor to `/tasks/<uuid>` or `/notes/<uuid>` -- a router
//     Link, a chip, a link written in a note -- opens the dialog instead of
//     navigating. Capture phase, so it runs before a router Link's own
//     handler, which then sees the default prevented and does nothing.
//   * `data-entity-route` -- a resolved chip, which is a plain anchor in
//     every root, including the editor's widgets with no router above
//     them: a task or a note opens as above, anything else (a tag's page)
//     navigates in the app.
//   * `data-entity-prefix` without a route -- a mark over a code that may
//     not be resolved yet, outside an editor: resolve it (the cache is
//     warmed by the editor's resolver loop, so this is usually synchronous)
//     and open it, falling back to the /t/:prefix resolver route (a
//     friendly 404 / disambiguator) when nothing is cached.
//
// A Cmd/Ctrl/Shift/Alt click, a middle click (which is not a `click`), a
// target other than this tab and a download are left to the browser: a new
// tab at `/tasks/<id>` opens the list with the dialog over it.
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
      // the page. Opening it is the eye in the chip's bar.
      if (target?.closest('.cm-content') && !target.closest('.eref__bar')) return
      if (e.metaKey || e.ctrlKey || e.shiftKey || e.altKey) return
      const routed = target?.closest('[data-entity-route]') as HTMLElement | null
      const route = routed?.getAttribute('data-entity-route') ?? ''
      if (route) {
        e.preventDefault()
        const named = targetOfPath(route)
        if (named) openEntity(named)
        else navigate(route)
        return
      }
      const anchor = target?.closest('a[href]') as HTMLAnchorElement | null
      if (anchor && !anchor.hasAttribute('download') && (!anchor.target || anchor.target === '_self')) {
        const url = new URL(anchor.href, window.location.href)
        const named = url.origin === window.location.origin ? targetOfPath(url.pathname) : null
        if (named) {
          e.preventDefault()
          openEntity(named)
          return
        }
      }
      const chip = target?.closest('[data-entity-prefix]') as HTMLElement | null
      const prefix = chip?.getAttribute('data-entity-prefix') ?? ''
      if (!prefix) return
      e.preventDefault()
      // A typed `@task:` / `@note:` reference names only its kind (ADR-0096).
      const kind = chip?.getAttribute('data-entity-kind')
      const opts = referenceLookup(
        kind === 'task' || kind === 'note' || kind === 'memory' ? kind : null,
      )
      const go = (res: LookupOut<LookupKind> | null) => {
        const m =
          res?.matches.find((x) => x.kind === 'task') ?? res?.matches?.[0]
        const named = m ? targetOfPath(m.route_url) : null
        if (named) openEntity(named)
        else navigate(m ? m.route_url : `/t/${prefix}`)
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
