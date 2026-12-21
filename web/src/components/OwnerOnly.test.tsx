// The owner's pages (billing, invoices: docs/adr/0100). Pinned: anyone else
// gets the page that says so and the page's own content never mounts, so
// none of its requests is sent to be refused; the owner gets the page; and
// nothing renders while the membership is still loading. Who is the owner
// is the server's answer (`reads_economics` from /workspaces/me, for the
// role the request acts as: docs/adr/0109), never deduced from `my_role`.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { OwnerOnly } from './OwnerOnly'
import { setAdminMode, setWorkspaceRole } from '../auth/session'
import i18n from '../i18n'

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

const state: { ws: { my_role: string; reads_economics: boolean } | null } = { ws: null }
vi.mock('../auth/useMyWorkspace', () => ({
  useMyWorkspace: () => ({ ws: state.ws, reload: async () => {} }),
}))

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  setAdminMode(false)
  setWorkspaceRole('')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  setWorkspaceRole('')
})

function render(): void {
  act(() => {
    root.render(
      <OwnerOnly>
        <p>the invoices</p>
      </OwnerOnly>,
    )
  })
}

describe('OwnerOnly', () => {
  it('shows the reserved state to a member, without mounting the page', () => {
    state.ws = { my_role: 'member', reads_economics: false }
    setWorkspaceRole('owner')
    render()
    expect(host.textContent).toContain(i18n.t('economics.ownerOnlyTitle'))
    expect(host.textContent).not.toContain('the invoices')
  })

  it('shows the page to the owner acting as owner', () => {
    state.ws = { my_role: 'owner', reads_economics: true }
    setWorkspaceRole('owner')
    render()
    expect(host.textContent).toContain('the invoices')
  })

  it('shows the reserved state to the owner acting as a user', () => {
    state.ws = { my_role: 'owner', reads_economics: false }
    render()
    expect(host.textContent).toContain(i18n.t('economics.ownerOnlyTitle'))
  })

  it('follows the server, not the role: no client-side rule raises it', () => {
    // A member whose request asks for owner and an admin-mode flag set in
    // the browser: the page still waits for the server's answer.
    state.ws = { my_role: 'member', reads_economics: false }
    setWorkspaceRole('owner')
    setAdminMode(true)
    render()
    expect(host.textContent).not.toContain('the invoices')
  })

  it('renders nothing while the membership loads', () => {
    state.ws = null
    render()
    expect(host.textContent).toBe('')
  })
})
