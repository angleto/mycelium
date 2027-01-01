// The due date of a draft invoice (docs/adr/0132 point 7, task 2a31548a).
//
// Pinned: a date the payment terms give is shown as computed and never sent
// back as the person's; a date the person writes is sent; clearing it, or
// "Use the computed date", sends null. Seen failing on 029fec2c, where a save
// that did not touch the due date sent the one the server had filled in. A
// chosen date is said to be stated without the net days (point 8): the tests
// on the days were seen failing on 64627585, which said nothing about them.
//
// And the causali the document states (docs/adr/0054, task 2f46331f): the
// server's list, whatever the regime. Seen failing on 80610c399, where the
// window showed the purpose alone, and only for a forfettario issuer.

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import i18n from '../i18n'

const h = vi.hoisted(() => ({
  PATCH: vi.fn(),
  POST: vi.fn(),
  invoice: {} as Record<string, unknown>,
  preview: {} as Record<string, unknown>,
}))

vi.mock('../api/client', async (orig) => ({
  ...(await orig<object>()),
  workspaceHeader: () => ({}),
  api: {
    GET: (path: string) =>
      Promise.resolve({
        data:
          path === '/invoices/{invoice_id}'
            ? h.invoice
            : path === '/invoices/{invoice_id}/preview'
              ? h.preview
              : [],
      }),
    PATCH: h.PATCH,
    POST: h.POST,
  },
}))

import { InvoicesRoute } from './InvoicesRoute'

const COMPUTED = '2027-02-04'

function draft(over: Record<string, unknown>) {
  h.invoice = {
    id: 'i-1',
    client_tag_id: 'c-1',
    issuer_profile_id: 'p-1',
    kind: 'invoice',
    document_type: 'TD01',
    series: 'A',
    year: 2026,
    number: null,
    state: 'draft',
    currency: 'EUR',
    payment_due_date: null,
    payment_due_date_from_terms: true,
    payment_terms_days: 30,
    taxable: '0',
    vat: '0',
    stamp_duty: '0',
    total: '0',
    version: 3,
    ...over,
  }
  h.preview = {
    number: 'A-1',
    series: 'A',
    year: 2027,
    document_type: 'TD01',
    date: '2027-01-05',
    payment_due_date: h.invoice.payment_due_date ?? COMPUTED,
    payment_due_date_from_terms: h.invoice.payment_due_date_from_terms,
    computed_payment_due_date: COMPUTED,
    stated_terms_days: h.invoice.payment_due_date_from_terms ? 30 : null,
    stated_payment_conditions_code: 'TP03',
    stated_payment_method_code: 'MP19',
    issuer: null,
    client: null,
    purpose: null,
    causali: [],
    lines: [],
    totals: { taxable: '0', vat: '0', stamp_duty: '0', total: '0' },
    state: 'draft',
  }
}

let host: HTMLDivElement
let root: Root

async function open(
  over: Record<string, unknown> = {},
  previewed: Record<string, unknown> = {},
) {
  draft(over)
  Object.assign(h.preview, previewed)
  await act(async () =>
    root.render(
      <MemoryRouter initialEntries={['/invoices?id=i-1']}>
        <InvoicesRoute />
      </MemoryRouter>,
    ),
  )
  await act(async () => {
    await new Promise((r) => setTimeout(r, 0))
  })
}

beforeEach(async () => {
  h.PATCH.mockReset().mockResolvedValue({ data: {} })
  h.POST.mockReset().mockResolvedValue({ data: {} })
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

function labelled<T extends Element>(text: string, selector: string): T {
  const label = [...document.querySelectorAll('label')].find((l) =>
    l.textContent?.trim().startsWith(text),
  )
  const field = label?.querySelector<T>(selector)
  if (!field) throw new Error(`no field ${text}: ${document.body.textContent}`)
  return field
}

const due = () =>
  labelled<HTMLInputElement>(i18n.t('invoices.dueDate'), 'input')

const hint = () =>
  document.getElementById(due().getAttribute('aria-describedby')!)!.textContent

function type(field: HTMLInputElement | HTMLTextAreaElement, value: string) {
  Object.getOwnPropertyDescriptor(
    Object.getPrototypeOf(field) as object,
    'value',
  )!.set!.call(field, value)
  field.dispatchEvent(new Event('input', { bubbles: true }))
}

async function press(name: string) {
  const found = [...document.querySelectorAll('button')].find(
    (b) => b.textContent?.trim() === name,
  )
  if (!found) throw new Error(`no button ${name}`)
  await act(async () => found.click())
}

async function save(): Promise<Record<string, unknown>> {
  await press(i18n.t('invoices.save'))
  return h.PATCH.mock.calls[0][1].body as Record<string, unknown>
}

describe('the due date of a draft', () => {
  it.each([
    ['en', 'Computed from the payment terms: 2027-02-04 if issued today'],
    ['it', 'Calcolata dai giorni di termine: 2027-02-04 se la emetti oggi'],
  ])('is shown as computed, in %s', async (lang, words) => {
    await i18n.changeLanguage(lang)
    await open()
    expect(due().value).toBe('')
    expect(hint()).toContain(words)
  })

  it('is not sent by a save that leaves it alone', async () => {
    await open()
    await act(async () =>
      type(labelled<HTMLTextAreaElement>(i18n.t('invoices.notes'), 'textarea'), 'x'),
    )
    const body = await save()
    expect(body.notes).toBe('x')
    expect(body).not.toHaveProperty('payment_due_date')
  })

  it('kept from an earlier dispatch is not sent either', async () => {
    await open({ payment_due_date: COMPUTED })
    expect(due().value).toBe('')
    expect(hint()).toContain('counted from the date this document already has')
    await act(async () =>
      type(labelled<HTMLTextAreaElement>(i18n.t('invoices.notes'), 'textarea'), 'x'),
    )
    expect(await save()).not.toHaveProperty('payment_due_date')
  })

  it('written by the person is sent', async () => {
    await open()
    await act(async () => type(due(), '2027-06-30'))
    expect(hint()).toContain('Set on the invoice')
    expect((await save()).payment_due_date).toBe('2027-06-30')
  })

  it.each([
    ['en', 'Set on the invoice', 'it would be 2027-02-04'],
    ['it', 'Scritta sulla fattura', 'sarebbe 2027-02-04'],
  ])('chosen says so and shows the other, in %s', async (lang, chosen, other) => {
    await i18n.changeLanguage(lang)
    await open({ payment_due_date: '2027-06-30', payment_due_date_from_terms: false })
    expect(due().value).toBe('2027-06-30')
    expect(hint()).toContain(chosen)
    expect(hint()).toContain(other)
  })

  it.each([
    ['en', 'states only this date, without the net days'],
    ['it', 'indica solo questa data, senza i giorni di termine'],
  ])('chosen promises no days, in %s', async (lang, words) => {
    await i18n.changeLanguage(lang)
    await open()
    expect(hint()).not.toContain(words)
    await act(async () => type(due(), '2027-06-30'))
    expect(hint()).toContain(words)
  })

  it('says the days an invoice was issued with, until its terms change', async () => {
    await open(
      { payment_due_date: '2027-06-30', payment_due_date_from_terms: false },
      { stated_terms_days: 30 },
    )
    expect(hint()).toContain('issued stating 30 net days')
    await act(async () => type(due(), '2027-07-31'))
    expect(hint()).toContain('states only this date')
  })

  it('offers no inherited days on a document that has its date', async () => {
    const days = () =>
      labelled<HTMLInputElement>(i18n.t('invoices.termsDays'), 'input')
    await open()
    expect(days().placeholder).toBe('inherit')
    await act(async () => root.unmount())
    root = createRoot(host)
    await open({ document_date: '2026-12-10' })
    expect(days().placeholder).toBe('')
  })

  it.each([
    ['a draft', {}, 'TP02', 'MP05'],
    ['a document that has its date', { document_date: '2026-12-10' }, 'TP03', 'MP19'],
    [
      'codes of its own, which would be inherited anew once emptied',
      {
        document_date: '2026-12-10',
        payment_conditions_code: 'TP03',
        payment_method_code: 'MP19',
      },
      'TP02',
      'MP05',
    ],
  ])('the empty choice of %s names what it would state', async (_, over, cond, method) => {
    await open(over)
    const empty = (key: string) =>
      labelled<HTMLSelectElement>(i18n.t(key), 'select').options[0].text
    expect(empty('invoices.condizioni')).toContain(cond)
    expect(empty('invoices.modalita')).toContain(method)
  })

  it.each(['cleared', 'given back'])('%s sends null', async (how) => {
    await open({ payment_due_date: '2027-06-30', payment_due_date_from_terms: false })
    if (how === 'cleared') await act(async () => type(due(), ''))
    else await press(i18n.t('invoices.due.useTerms'))
    expect(due().value).toBe('')
    expect((await save()).payment_due_date).toBeNull()
  })

  it('shows no date for terms not saved yet', async () => {
    await open()
    await act(async () =>
      type(labelled<HTMLInputElement>(i18n.t('invoices.termsDays'), 'input'), '60'),
    )
    expect(hint()).toBe(i18n.t('invoices.due.afterSave'))
  })

  it('toggles emitted invoice payment status between Mark paid and Mark unpaid with feedback', async () => {
    await open({ state: 'transmitted', number: 1, payment_status: 'unpaid', version: 4 })
    h.POST.mockImplementationOnce(async () => {
      h.invoice = { ...h.invoice, payment_status: 'paid', version: 5 }
      return { data: h.invoice }
    })
    await press(i18n.t('invoices.paid'))
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(h.POST).toHaveBeenCalledWith(
      '/invoices/{invoice_id}/paid',
      expect.objectContaining({
        params: expect.objectContaining({ query: { expected_version: 4 } }),
      }),
    )
    expect(document.body.textContent).toContain(i18n.t('invoices.markedPaid'))
    expect(document.body.textContent).toContain(i18n.t('invoices.markUnpaid'))

    h.POST.mockImplementationOnce(async () => {
      h.invoice = { ...h.invoice, payment_status: 'unpaid', version: 6 }
      return { data: h.invoice }
    })
    await press(i18n.t('invoices.markUnpaid'))
    await act(async () => {
      await new Promise((r) => setTimeout(r, 0))
    })
    expect(h.POST).toHaveBeenCalledWith(
      '/invoices/{invoice_id}/unpaid',
      expect.objectContaining({
        params: expect.objectContaining({ query: { expected_version: 5 } }),
      }),
    )
    expect(document.body.textContent).toContain(i18n.t('invoices.markedUnpaid'))
  })
})

describe('the causali of the document', () => {
  const shown = () =>
    Array.from(document.querySelectorAll('.docpanel__causale'), (p) => p.textContent)

  it.each([true, false])('are all shown, forfettario or not (%s)', async (is_forfettario) => {
    const causali = ['Consulenza gennaio', 'Dicitura IVA', 'Dicitura ritenuta']
    await open({ purpose: causali[0] }, { is_forfettario, purpose: causali[0], causali })
    expect(shown()).toEqual(causali)
  })

  it('include the statutory wording of a draft with no purpose', async () => {
    await open({ purpose: null }, { is_forfettario: true, causali: ['Dicitura IVA'] })
    expect(shown()).toEqual(['Dicitura IVA'])
    expect(labelled<HTMLInputElement>(i18n.t('invoices.causale'), 'input').value).toBe('')
  })
})
