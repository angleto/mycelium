import { describe, expect, it } from 'vitest'
import { loadDirectories, resolveTarget } from './entityTargets'

// No session here, so the workspace header throws: what a signed-out page, or
// a test that renders a chip without one, does. A person or a tag then names
// nobody for this render; nothing rejects, so no chip leaves an unhandled
// rejection behind (it did, and the CI run counted it as an error).

describe('the directories without a session', () => {
  it('resolve a person and a tag to nothing instead of rejecting', async () => {
    await expect(resolveTarget('angeloleto', 'user')).resolves.toBeNull()
    await expect(resolveTarget('c0ffee12', 'tag')).resolves.toBeNull()
    await expect(loadDirectories()).resolves.toBeUndefined()
  })
})
