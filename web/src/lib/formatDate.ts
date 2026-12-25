import i18n from '../i18n'

// How a date or a number is written: in the language the person chose for the
// interface, not in the browser's. With the interface in Italian and the
// browser in English, 43 of the 54 calls that wrote a date wrote it in
// English, because `toLocaleString()` with no locale means the browser's (task
// e348127a). Every date goes through here, and the lint configuration refuses
// the calls that would not.
//
// The region is the browser's when the browser speaks the chosen language, so
// a person in London keeps 25/12/2026 with the interface in English, where the
// bare `en` would write 12/25/2026.
//
// Not covered: the calendar a browser opens on a date field, which follows the
// browser and offers no way to choose.

function locale(): string {
  const chosen = i18n.language
  const spoken = navigator.languages.find((l) => l.toLowerCase().split('-')[0] === chosen)
  return spoken ?? chosen
}

/** The parts of the date named in `style`, for the ones that have no name in
 *  tz.ts. */
export function formatDate(when: string | number | Date, style: Intl.DateTimeFormatOptions): string {
  // eslint-disable-next-line no-restricted-properties -- the one call, with the chosen language
  return new Date(when).toLocaleString(locale(), style)
}

export function formatNumber(n: number, style: Intl.NumberFormatOptions): string {
  // eslint-disable-next-line no-restricted-properties -- the one call, with the chosen language
  return n.toLocaleString(locale(), style)
}
