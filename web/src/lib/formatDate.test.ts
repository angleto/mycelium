import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import i18n from '../i18n'
import { formatDate, formatNumber } from './formatDate'
import { periodRange } from './period'
import { display } from './revisionDiff'
import { relTime } from './time'
import { fmtClock, fmtDateTime, fmtDay } from './tz'

// Dates in the language of the interface, whatever the browser speaks (task
// e348127a). Seen failing on 983e654b with the interface in Italian and the
// browser in English: "Dec 25, 2026, 12:43 AM", "Fri, Dec 25, 2026", "7/3/2026".

const WHEN = '2026-12-25T00:43:00'
const NOON = new Date(2026, 11, 25, 12)

const browserSpeaks = (...languages: string[]) =>
  vi.spyOn(navigator, 'languages', 'get').mockReturnValue(languages)

beforeEach(() => i18n.changeLanguage('it'))
afterEach(async () => {
  vi.restoreAllMocks()
  await i18n.changeLanguage('en')
})

describe('with the interface in Italian and the browser in English', () => {
  beforeEach(() => void browserSpeaks('en-US', 'en'))

  it('every named form is in Italian', () => {
    expect(fmtDateTime(WHEN)).toBe('25 dic 2026, 00:43')
    expect(fmtDateTime(WHEN, 'no/such-zone')).toBe('25 dic 2026, 00:43')
    expect(fmtDay(WHEN)).toBe('25 dic 2026')
    expect(fmtClock(WHEN)).toBe('00:43')
    expect(formatDate(WHEN, { weekday: 'long', month: 'long' })).toMatch(/dicembre/)
    expect(formatNumber(1234567.5, { minimumFractionDigits: 2 })).toBe('1.234.567,50')
  })

  it('and so is what is built on them', () => {
    expect(periodRange('day', NOON).label).toBe('ven 25 dic 2026')
    expect(periodRange('week', NOON).label).toBe('21 dic – 27 dic 2026')
    expect(periodRange('month', NOON).label).toBe('dicembre 2026')
    expect(relTime(WHEN, 'it', NOON.getTime() + 90 * 86_400_000)).toBe('25 dic 2026')
    expect(display(WHEN, 'datetime', i18n.t)).toBe('25 dic 2026, 00:43')
    expect(display('1234.5', 'decimal', i18n.t)).toBe('1234,50')
  })
})

describe('with the interface in English', () => {
  beforeEach(() => i18n.changeLanguage('en'))
  const numeric = { day: '2-digit', month: '2-digit', year: 'numeric' } as const

  it('takes the region of a browser that speaks English', () => {
    browserSpeaks('it-IT', 'en-GB')
    expect(formatDate(WHEN, numeric)).toBe('25/12/2026')
    browserSpeaks('en-US')
    expect(formatDate(WHEN, numeric)).toBe('12/25/2026')
  })

  it('and is in English on a browser that does not', () => {
    browserSpeaks('it-IT', 'it')
    expect(fmtDay(WHEN)).toBe('Dec 25, 2026')
  })
})
