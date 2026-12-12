import { test as base } from '@playwright/test'
import { attachBrowserPasskey } from './passkey'

// The suite's ``test``: every page holds the e2e person's browser passkey
// in a virtual authenticator (passkey.ts), so a write reserved to a person
// goes through the web client's step-up and is approved as the person's
// authenticator would approve it. A page a test opens itself (a second tab,
// a popup) holds none.
export const test = base.extend({
  page: async ({ page }, provide) => {
    const detach = await attachBrowserPasskey(page)
    await provide(page)
    await detach()
  },
})

export { expect } from '@playwright/test'
export type { Page } from '@playwright/test'
