import { useCallback, useState } from 'react'
import { NavigationType, useLocation, useNavigationType, useSearchParams } from 'react-router-dom'

// The text of a search box whose value the URL keeps a copy of, under the
// query parameter ``param``.
//
// The text is the box's own state, and the URL holds a copy of it. The router
// applies every location change inside a React transition, and a text input
// cannot be controlled by one: the urgent renders of the same keystroke
// ("searching", the list re-filtering) commit the box with the previous text,
// and the next keystroke lands on it. Bound to the URL, a 50-character query
// typed fast kept 2 or 3 of them (task 4e9e8325, e2e task-search-typing).
// Rejected: turning transitions off for the whole router, which changes every
// navigation to fix one field.
//
// The box takes the URL's value on every navigation that did not come from
// the box, and never on the echo of its own writes. Which is which is read
// from the navigation, not from its text: the box writes with REPLACE and a
// location state naming it, and anything else is adopted (Back and forward
// are POP, a link is PUSH, another REPLACE carries other state). Each render
// decides from the location it renders, so nothing waits for the URL to
// reach a value. A navigation is a new location object: the router memoises
// it on pathname, search, hash, state and key. Not the key alone: an entry
// pushed outside the router has the key "default", and two of them in a row
// would read as one navigation.
//
// Measured on 21 December 2026, one input event and one popstate in the same
// task: a box that waited for the URL to reach the text it wrote (the rule
// this replaces) stayed on "alfab" with the URL at "zeta", and on every later
// navigation; this one follows both. The mutations that break each half of
// ``isOwnWrite`` are listed in useSearchBoxText.test.tsx.
//
// Not covered: a REPLACE elsewhere that copies the current state (the entity
// dialog's ``leave``) onto an entry the box wrote reads as an echo; it keeps
// the entry's value, which the box already holds. A popstate onto an entry
// with the same URL, state and key as the location last rendered is not a
// navigation to the router either.
export function useSearchBoxText(param: string): [string, (next: string) => void] {
  const [searchParams, setSearchParams] = useSearchParams()
  const location = useLocation()
  const navigationType = useNavigationType()
  const urlText = searchParams.get(param) ?? ''
  const [text, setText] = useState(urlText)
  const [locationSeen, setLocationSeen] = useState(location)
  if (location !== locationSeen) {
    setLocationSeen(location)
    if (!isOwnWrite(navigationType, location.state, param)) setText(urlText)
  }
  const write = useCallback(
    (next: string) => {
      setText(next)
      setSearchParams(
        (prev) => {
          const out = new URLSearchParams(prev)
          if (next) out.set(param, next)
          else out.delete(param)
          return out
        },
        { replace: true, state: { searchBoxWrote: param } satisfies SearchBoxWrite },
      )
    },
    [param, setSearchParams],
  )
  return [text, write]
}

type SearchBoxWrite = { searchBoxWrote: string }

function isOwnWrite(navigationType: NavigationType, state: unknown, param: string): boolean {
  return (
    navigationType === NavigationType.Replace &&
    (state as Partial<SearchBoxWrite> | null)?.searchBoxWrote === param
  )
}
