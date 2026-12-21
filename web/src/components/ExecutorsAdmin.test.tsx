// An executor's credits are the owner's to read and to write
// (docs/adr/0109). Pinned: anyone else is offered neither the rate nor the
// budget, and the request their form sends leaves both out instead of
// sending a value the server would refuse; the owner's form sends both.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const GET = vi.fn(() => Promise.resolve({ data: [] }))
const POST = vi.fn(() => Promise.resolve({ data: {} }))

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return {
    ...real,
    api: { ...real.api, GET, POST },
    workspaceHeader: () => ({ 'X-Workspace-Id': 'ws-1' }),
  }
})
vi.mock('../auth/useSession', () => ({
  useSession: () => ({ workspaceId: 'ws-1' }),
}))
const reads = { economics: true as boolean | null }
vi.mock('../auth/useReadsEconomics', () => ({
  useReadsEconomics: () => reads.economics,
}))

const { ExecutorsAdmin } = await import('./ExecutorsAdmin')

;(globalThis as { IS_REACT_ACT_ENVIRONMENT?: boolean }).IS_REACT_ACT_ENVIRONMENT = true

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  GET.mockClear()
  POST.mockClear()
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

async function submitNewAgent(): Promise<Record<string, unknown>> {
  await act(async () => {
    root.render(<ExecutorsAdmin />)
  })
  const add = Array.from(host.querySelectorAll('button')).find(
    (b) => b.textContent === i18n.t('exec.newAgent'),
  )
  await act(async () => {
    add!.click()
  })
  const form = host.querySelector('form')!
  await act(async () => {
    form.dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
  })
  const calls = POST.mock.calls as unknown as [string, { body: Record<string, unknown> }][]
  expect(calls).toHaveLength(1)
  return calls[0][1].body
}

describe('ExecutorsAdmin', () => {
  it("leaves the credits out of a non-owner's form and request", async () => {
    reads.economics = false
    const body = await submitNewAgent()
    expect(host.textContent).not.toContain(i18n.t('exec.rate'))
    expect(body).not.toHaveProperty('credit_budget')
    expect(body).not.toHaveProperty('credit_rate_per_hour')
  })

  it("sends the credits from the owner's form", async () => {
    reads.economics = true
    const body = await submitNewAgent()
    expect(body).toHaveProperty('credit_budget', null)
    expect(body).toHaveProperty('credit_rate_per_hour', '0')
  })
})
