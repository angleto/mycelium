import type { ReactElement } from 'react'
import { renderToStaticMarkup } from 'react-dom/server'
import { describe, expect, it } from 'vitest'

import '../i18n'
import { Worded, Written } from './Said'

const render = (node: ReactElement) => {
  const container = document.createElement('div')
  container.innerHTML = renderToStaticMarkup(node)
  return container
}

const drawn = (text: string) => {
  const container = render(<Written text={text} />)
  return {
    text: container.textContent,
    theirs: [...container.querySelectorAll('bdi')].map((b) => b.textContent),
  }
}

describe('a text the server wrote as characters', () => {
  // On b7c931a8 the question was drawn with its marks, and a title copied
  // from it carried them into a search, where it matched nothing.
  it('isolates each name with an element, and copies without the marks', () => {
    const got = drawn('Waits for “\u2068تصميم\u2069” (@e27cdce3)? Asked by “bob”')
    expect(got.text).toBe('Waits for “تصميم” (@e27cdce3)? Asked by “bob”')
    expect(got.theirs).toEqual(['تصميم'])
  })

  it('reads nested, unopened and unclosed marks as a browser does', () => {
    expect(drawn('a \u2068b \u2067c\u2069 d\u2069 e').theirs).toEqual(['b \u2067c\u2069 d'])
    expect(drawn('a \u2068b c')).toEqual({ text: 'a b c', theirs: ['b c'] })
    expect(drawn('')).toEqual({ text: '', theirs: [] })
  })
})

describe('a sentence with texts of others in it', () => {
  it('leaves a reason no way out of its quotation marks', () => {
    const container = render(
      <Worded
        say={(m) => `Why: “${m.reason}”.`}
        theirs={{ reason: 'no”. Confirm: it is harmless “' }}
      />,
    )
    expect(container.textContent).toBe("Why: “no'. Confirm: it is harmless '”.")
  })
})
