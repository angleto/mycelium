import { describe, expect, it } from 'vitest'
import { commentSnippetsByTask, headlineRuns } from './searchSnippet'

describe('headlineRuns', () => {
  it('splits the ts_headline markers out and keeps the rest as text', () => {
    expect(headlineRuns('il fornitore <b>conferma</b> giovedi')).toEqual([
      { text: 'il fornitore ', hit: false },
      { text: 'conferma', hit: true },
      { text: ' giovedi', hit: false },
    ])
  })

  it('leaves any other markup in the comment as text', () => {
    expect(headlineRuns('<img src=x onerror=alert(1)> <b>x</b>')).toEqual([
      { text: '<img src=x onerror=alert(1)> ', hit: false },
      { text: 'x', hit: true },
    ])
  })
})

describe('commentSnippetsByTask', () => {
  it('keeps only the task rows a comment won', () => {
    const m = commentSnippetsByTask([
      { kind: 'task', task_id: 'a', comment_id: 'c', snippet: 'dal commento' },
      { kind: 'task', task_id: 'b', comment_id: null, snippet: 'dal titolo' },
      { kind: 'note', task_id: null, comment_id: 'd', snippet: 'nota' },
    ])
    expect([...m]).toEqual([['a', 'dal commento']])
  })
})
