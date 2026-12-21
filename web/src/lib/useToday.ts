import { api, workspaceHeader } from '../api/client'
import type { components } from '../shared'
import { polledRead, type PolledState } from './polledRead'

// What waits for the person (task dae41bb8), read once for the Oggi page
// and the top-bar badge. The badge's count is the page's first group, so
// the two come from this one read and cannot disagree.
export type TodayPage = components['schemas']['TodayOut']
export type TodayItem = components['schemas']['TodayItem']
export type TodayState = PolledState<TodayPage>

const store = polledRead<TodayPage>(async () => {
  const { data, error } = await api.GET('/today', { params: { header: workspaceHeader() } })
  return error ? undefined : data
})

/** Read now, joining a read already on the wire. A row resolved on the
 * page calls this so it leaves the list at once rather than at the next
 * poll. */
export const refreshToday = store.refresh

export const useToday = store.use

/** Test seam: forget what was read. Never call from app code. */
export const __resetToday = store.reset
