// Settings -> issuer profiles: the time zone of the invoices, and the year of
// a new counter (docs/adr/0132).
//
// Pinned: the form shows the profile's zone and sends what the person writes,
// emptied as null (the server then puts back the country's default); a new
// counter is offered for the year the SERVER says this issuer numbers in, not
// for this browser's (seen failing with 2026 when the form read the clock here).

import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import i18n from '../i18n'

const profile = {
  id: 'p-1',
  label: 'Studio',
  legal_name: 'Acme',
  first_name: null,
  last_name: null,
  country_code: 'IT',
  address: '',
  postal_code: '',
  city: '',
  tax_regime: 'RF01',
  legal_reference: null,
  statutory_causali: null,
  stamp_duty_wording: null,
  effective_statutory_causali: [],
  effective_legal_reference: null,
  effective_stamp_duty_wording: 'Bollo assolto ai sensi del decreto MEF 17 GIUGNO 2014 (ART. 6)',
  timezone: 'Europe/Rome',
  // A year no clock of a test machine answers.
  numbering_year: 2091,
  is_default: true,
  has_logo: false,
  version: 1,
}

const h = vi.hoisted(() => ({ PATCH: vi.fn() }))

vi.mock('../api/client', async (orig) => ({
  ...(await orig<object>()),
  workspaceHeader: () => ({}),
  api: {
    GET: (path: string) =>
      Promise.resolve({ data: path === '/issuer-profiles' ? [profile] : [] }),
    PATCH: h.PATCH,
  },
}))

import { IssuerProfiles } from './IssuerProfiles'

let host: HTMLDivElement
let root: Root

beforeEach(async () => {
  h.PATCH.mockReset().mockResolvedValue({ data: profile })
  await i18n.changeLanguage('en')
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
  await act(async () => root.render(<IssuerProfiles />))
})

afterEach(() => {
  act(() => root.unmount())
  host.remove()
})

function button(name: string): HTMLButtonElement {
  const found = [...host.querySelectorAll('button')].find(
    (b) => b.textContent?.trim() === name,
  )
  if (!found) throw new Error(`no button ${name}: ${host.textContent}`)
  return found
}

function type(input: HTMLInputElement, value: string) {
  const set = Object.getOwnPropertyDescriptor(
    HTMLInputElement.prototype,
    'value',
  )!.set!
  set.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

function typeTextarea(input: HTMLTextAreaElement, value: string) {
  const set = Object.getOwnPropertyDescriptor(
    HTMLTextAreaElement.prototype,
    'value',
  )!.set!
  set.call(input, value)
  input.dispatchEvent(new Event('input', { bubbles: true }))
}

describe('IssuerProfiles', () => {
  it.each([
    ['Europe/Lisbon', 'Europe/Lisbon'],
    ['', null],
  ])('sends the zone written as %j', async (written, sent) => {
    await act(async () => button(i18n.t('invoices.edit')).click())
    const zone = host.querySelector<HTMLInputElement>(
      '[aria-describedby="issuer-timezone-hint"]',
    )!
    expect(zone.value).toBe('Europe/Rome')
    await act(async () => type(zone, written))
    await act(async () => button(i18n.t('invoices.saveProfile')).click())
    expect(h.PATCH.mock.calls[0][1].body.timezone).toBe(sent)
  })

  it('sends statutory invoice wordings as parsed array and strings, clearing empty to null', async () => {
    await act(async () => button(i18n.t('invoices.edit')).click())
    const causali = host.querySelector<HTMLTextAreaElement>(
      '[aria-describedby="issuer-statutory-causali-hint"]',
    )!
    const legalRef = host.querySelector<HTMLInputElement>(
      '[aria-describedby="issuer-legal-reference-hint"]',
    )!
    const bollo = host.querySelector<HTMLInputElement>(
      '[aria-describedby="issuer-stamp-duty-wording-hint"]',
    )!

    await act(async () => {
      typeTextarea(causali, 'Line one\n\n  Line two  \n')
      type(legalRef, 'Art. 234 D.Lgs. 117/2026')
      type(bollo, 'Custom bollo')
    })
    await act(async () => button(i18n.t('invoices.saveProfile')).click())
    expect(h.PATCH.mock.calls[0][1].body.statutory_causali).toEqual([
      'Line one',
      'Line two',
    ])
    expect(h.PATCH.mock.calls[0][1].body.legal_reference).toBe(
      'Art. 234 D.Lgs. 117/2026',
    )
    expect(h.PATCH.mock.calls[0][1].body.stamp_duty_wording).toBe('Custom bollo')

    h.PATCH.mockClear()
    await act(async () => button(i18n.t('invoices.edit')).click())
    await act(async () => {
      typeTextarea(
        host.querySelector<HTMLTextAreaElement>(
          '[aria-describedby="issuer-statutory-causali-hint"]',
        )!,
        '   \n  ',
      )
      type(
        host.querySelector<HTMLInputElement>(
          '[aria-describedby="issuer-legal-reference-hint"]',
        )!,
        '   ',
      )
      type(
        host.querySelector<HTMLInputElement>(
          '[aria-describedby="issuer-stamp-duty-wording-hint"]',
        )!,
        '',
      )
    })
    await act(async () => button(i18n.t('invoices.saveProfile')).click())
    expect(h.PATCH.mock.calls[0][1].body.statutory_causali).toBeNull()
    expect(h.PATCH.mock.calls[0][1].body.legal_reference).toBeNull()
    expect(h.PATCH.mock.calls[0][1].body.stamp_duty_wording).toBeNull()
  })

  it('offers a new counter for the year the server numbers in', async () => {
    await act(async () => button(i18n.t('invoices.counters')).click())
    await act(async () => button(i18n.t('invoices.countersAdd')).click())
    const values = [...host.querySelectorAll('input')].map((i) => i.value)
    expect(values).toContain('2091')
  })
})
