// The platform administrator's list of installations that report here
// (docs/adr/0130). Pinned: the pairing code is shown once, after it is asked
// for, and not kept in the list; the fingerprint is shown for comparison;
// suspend, resume and revoke send the source's id; revoking asks first.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

type Row = Record<string, unknown>

const active: Row = {
  id: 'src-1',
  name: 'Elsewhere',
  status: 'active',
  suspended: false,
  key_fingerprint: 'abcd-ef01-2345-6789',
  client_info: {},
  pairing_pending: false,
  pairing_expires_at: null,
  paired_at: '2026-12-20T10:00:00Z',
  last_seen_at: null,
  created_at: '2026-12-20T09:00:00Z',
}
const rows = { list: [active] as Row[] }

const GET = vi.fn(() => Promise.resolve({ data: rows.list }))
const POST = vi.fn((path: string) =>
  Promise.resolve(
    path === '/admin/report-sources/pairing-code'
      ? { data: { source_id: 'src-1', code: 'K7Q2M9XD', expires_at: '2026-12-21T10:15:00Z' } }
      : { data: active },
  ),
)

vi.mock('../api/client', async (orig) => {
  const real = await orig<typeof import('../api/client')>()
  return { ...real, api: { ...real.api, GET, POST } }
})

const { ReportSourcesAdmin } = await import('./ReportSourcesAdmin')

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
  rows.list = [active]
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
  vi.restoreAllMocks()
})

async function render() {
  await act(async () => {
    root.render(<ReportSourcesAdmin />)
  })
}

function button(label: string): HTMLButtonElement {
  const found = Array.from(host.querySelectorAll('button')).find((b) => b.textContent === label)
  expect(found, label).toBeDefined()
  return found!
}

function posted(): [string, { body: Row }][] {
  return POST.mock.calls as unknown as [string, { body: Row }][]
}

describe('ReportSourcesAdmin', () => {
  it('lists the sources with their fingerprint', async () => {
    await render()
    expect(host.textContent).toContain('Elsewhere')
    expect(host.textContent).toContain('abcd-ef01-2345-6789')
    expect(host.textContent).toContain(i18n.t('reportSources.stateActive'))
  })

  it('says when there is none', async () => {
    rows.list = []
    await render()
    expect(host.textContent).toContain(i18n.t('reportSources.empty'))
  })

  it('creates a source with the typed name', async () => {
    await render()
    const input = host.querySelector<HTMLInputElement>('#report-source-name')!
    await act(async () => {
      const set = Object.getOwnPropertyDescriptor(HTMLInputElement.prototype, 'value')!.set!
      set.call(input, '  Other place ')
      input.dispatchEvent(new Event('input', { bubbles: true }))
    })
    await act(async () => {
      host
        .querySelector('form')!
        .dispatchEvent(new Event('submit', { bubbles: true, cancelable: true }))
    })
    expect(posted()).toEqual([['/admin/report-sources', { body: { name: 'Other place' } }]])
  })

  it('shows the pairing code once, after confirming a re-pairing', async () => {
    vi.spyOn(window, 'confirm').mockReturnValue(true)
    await render()
    expect(host.textContent).not.toContain('K7Q2M9XD')
    await act(async () => {
      button(i18n.t('reportSources.repair')).click()
    })
    expect(window.confirm).toHaveBeenCalledWith(i18n.t('reportSources.confirmRepair'))
    expect(posted()[0]).toEqual([
      '/admin/report-sources/pairing-code',
      { body: { source_id: 'src-1' } },
    ])
    expect(host.textContent).toContain('K7Q2M9XD')
    await act(async () => {
      button(i18n.t('reportSources.codeDone')).click()
    })
    expect(host.textContent).not.toContain('K7Q2M9XD')
  })

  it('suspends, and resumes from the reloaded list', async () => {
    await render()
    // What the server answers once the source is suspended.
    rows.list = [{ ...active, suspended: true }]
    await act(async () => {
      button(i18n.t('reportSources.suspend')).click()
    })
    expect(host.textContent).toContain(i18n.t('reportSources.stateSuspended'))
    await act(async () => {
      button(i18n.t('reportSources.resume')).click()
    })
    expect(posted()).toEqual([
      ['/admin/report-sources/suspend', { body: { source_id: 'src-1', suspended: true } }],
      ['/admin/report-sources/suspend', { body: { source_id: 'src-1', suspended: false } }],
    ])
  })

  // Observed failing on 2026-12-21 with the confirmation removed from revoke.
  it('revokes only after confirming', async () => {
    const confirm = vi.spyOn(window, 'confirm').mockReturnValue(false)
    await render()
    await act(async () => {
      button(i18n.t('reportSources.revoke')).click()
    })
    expect(POST).not.toHaveBeenCalled()
    confirm.mockReturnValue(true)
    await act(async () => {
      button(i18n.t('reportSources.revoke')).click()
    })
    expect(posted()).toEqual([['/admin/report-sources/revoke', { body: { source_id: 'src-1' } }]])
  })
})
