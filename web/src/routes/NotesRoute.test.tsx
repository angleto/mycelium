// The notes list filters by what a note is (task 04b59727): choosing
// "Recording" asks the server for ``kinds=['voice']``, so the filter is
// applied before paging instead of over the rows already loaded.
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { act } from 'react'
import { createRoot, type Root } from 'react-dom/client'
import { MemoryRouter } from 'react-router-dom'
import '../i18n'
import i18n from '../i18n'

type Page = { items: never[]; next_cursor: null; truncated: boolean }
const notesPage = vi.fn<(query?: unknown) => Promise<Page>>(async () => ({
  items: [],
  next_cursor: null,
  truncated: false,
}))

vi.mock('../api/notes', () => ({ notesPage: (q: unknown) => notesPage(q) }))
vi.mock('../api/client', () => ({
  api: { GET: vi.fn(async () => ({ data: [] })), POST: vi.fn(), use: vi.fn() },
  authFetch: vi.fn(),
  errMessage: (e: unknown) => String(e),
  searchNotesByText: vi.fn(async () => []),
  workspaceHeader: () => ({}),
}))
vi.mock('../auth/useSession', () => ({ useSession: () => ({ user: { id: 'u' } }) }))
vi.mock('../components/RichEditor', () => ({ RichEditor: () => null }))
vi.mock('../components/RecentNotes', () => ({ RecentNotes: () => null }))
vi.mock('../components/PinnedNotes', () => ({ PinnedNotes: () => null }))
vi.mock('../components/VoiceRecorder', () => ({ VoiceRecorder: () => null }))

import { NotesRoute } from './NotesRoute'

describe('NotesRoute kind filter', () => {
  let host: HTMLDivElement
  let root: Root

  beforeEach(async () => {
    await i18n.changeLanguage('en')
    notesPage.mockClear()
    host = document.createElement('div')
    document.body.appendChild(host)
    root = createRoot(host)
  })

  afterEach(() => {
    act(() => root.unmount())
    host.remove()
  })

  it('asks the server for the chosen kind', async () => {
    await act(async () => {
      root.render(
        <MemoryRouter>
          <NotesRoute />
        </MemoryRouter>,
      )
    })
    expect(notesPage).toHaveBeenCalled()
    expect(notesPage.mock.calls.at(-1)?.[0]).not.toHaveProperty('kinds')

    const select = [...host.querySelectorAll('select')].find((s) =>
      [...s.options].some((o) => o.textContent === 'All kinds'),
    )
    expect(select).toBeDefined()
    const recording = [...select!.options].find((o) => o.textContent === 'Recording')
    expect(recording?.value).toBe('voice')

    await act(async () => {
      select!.value = 'voice'
      select!.dispatchEvent(new Event('change', { bubbles: true }))
    })
    expect(notesPage.mock.calls.at(-1)?.[0]).toMatchObject({ kinds: ['voice'] })
  })
})
