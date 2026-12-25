// The top of a decided task's page: who decided that it is not to be done,
// when, and why in their words, before the task itself (task 76a015d2).

import { afterEach, beforeEach, expect, it } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { DecidedNotice } from './DecidedNotice'
import i18n from '../i18n'
import type { components } from '../shared'

type Standing = components['schemas']['StandingDecision']

const DECISION: Standing = {
  decision_id: 'd-1',
  kind: 'wontfix',
  reason: 'Too soon: the interface will change.',
  reason_truncated: false,
  decided_at: '2026-12-10T09:00:00Z',
  decided_by: 'ada',
  others: 0,
}

let host: HTMLDivElement
let root: Root

beforeEach(() => {
  host = document.createElement('div')
  document.body.appendChild(host)
  root = createRoot(host)
})

afterEach(async () => {
  await act(async () => root.unmount())
  host.remove()
  await i18n.changeLanguage('en')
})

async function shown(lang: 'en' | 'it', decision: Standing | null): Promise<string> {
  await i18n.changeLanguage(lang)
  await act(async () => root.render(<DecidedNotice decision={decision} />))
  return host.querySelector('[role="status"]')?.textContent ?? ''
}

it('says who decided, and why in their words', async () => {
  const text = await shown('en', DECISION)
  expect(text).toContain('@ada decided on')
  expect(text).toContain('that this task is not to be done.')
  expect(text).toContain('Why: “Too soon: the interface will change.”')
  expect(text).not.toContain('older decision')
})

it('says it in the language of the interface, with the older decisions that stand', async () => {
  const text = await shown('it', { ...DECISION, reason_truncated: true, others: 2 })
  expect(text).toContain('@ada ha deciso il')
  expect(text).toContain('Perché: «Too soon: the interface will change.…»')
  expect(text).toContain('Valgono anche 2 decisioni più vecchie.')
})

it('shows nothing where no decision stands', async () => {
  expect(await shown('en', null)).toBe('')
  expect(host.innerHTML).toBe('')
})
