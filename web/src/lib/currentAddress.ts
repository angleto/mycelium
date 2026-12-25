import { useCallback, useContext } from 'react'
import {
  UNSAFE_NavigationContext as NavigationContext,
  useNavigate,
  useSearchParams,
  type Location,
  type NavigateOptions,
} from 'react-router-dom'

// The address as it is now, for whoever writes a part of it.
//
// The router renders every navigation inside a React transition, so the
// location a component holds is the one last rendered, which on a busy page
// comes well after the one last written. `setSearchParams((prev) => ...)` gives
// that rendered one as `prev`, and two writes made between two renders each
// start from it: the second carries the whole address without the first. On
// the task list a tag filter chosen just before typing in the search box was
// lost in 3 runs of 3 (task 857cb80d).
//
// The history is written at once by every navigation, so it is the one value to
// start from. It is the router's `navigator`, which the router exports only
// under its UNSAFE_ name; `window.location` was rejected because a test under a
// memory router would read an address that is not its own.

function historyLocation(navigator: object): Location {
  const at = (navigator as { location?: Location }).location
  // Falling back on the rendered location would lose writes again, silently.
  if (!at) throw new Error('the router does not expose its current location')
  return at
}

/** Reads the address at the moment of the call. */
export function useCurrentLocation(): () => Location {
  const { navigator } = useContext(NavigationContext)
  return useCallback(() => historyLocation(navigator), [navigator])
}

/** The parameters last rendered, and a write that changes some of them and
 *  keeps the others as they are now. */
export function useAddressParams(): [
  URLSearchParams,
  (change: (params: URLSearchParams) => void, options?: NavigateOptions) => void,
] {
  const [rendered] = useSearchParams()
  const current = useCurrentLocation()
  const navigate = useNavigate()
  const write = useCallback(
    (change: (params: URLSearchParams) => void, options?: NavigateOptions) => {
      const params = new URLSearchParams(current().search)
      change(params)
      navigate(`?${params}`, options)
    },
    [current, navigate],
  )
  return [rendered, write]
}
