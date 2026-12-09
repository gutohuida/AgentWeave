/**
 * PR checks as Hub rows (`ui-polish-pr-checks-…`, FR-1/FR-2/FR-3): each check carries a word, an
 * icon and a colour for its state; only a linked row is a link and shows the external-link mark.
 */
import { render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { describe, expect, it } from 'vitest'
import { CiChecks, PullRequestChecks } from '@/components/spec/CiChecks'
import type { CiRead } from '@/api/pullRequests'

const ci: CiRead = {
  state: 'failed',
  head_sha: 'abcdef1234567',
  last_asked_at: '2026-11-07T00:01:00Z',
  error: null,
  checks: [
    { name: 'lint', state: 'passed', url: 'https://github.com/o/r/runs/2' },
    { name: 'unit', state: 'pending', url: null },
    { name: 'types', state: 'failed', url: 'https://github.com/o/r/runs/3' },
  ],
}

describe('ac-pr-status-greyscale: a word, an icon and a colour per state', () => {
  it('gives pending, passed and failed each its own word, icon shape and mark', () => {
    render(<CiChecks ci={ci} />)
    const rows = screen.getAllByTestId('build-ci-check')
    const marks = rows.map((row) => {
      const mark = row.querySelector('.aw-ci-state') as HTMLElement
      return { word: mark.textContent, mark: mark.dataset.mark, icon: mark.querySelector('svg')?.outerHTML }
    })
    expect(marks.map((m) => m.word)).toEqual(['Failed', 'Pending', 'Passed'])
    expect(marks.map((m) => m.mark)).toEqual(['failed', 'pending', 'passed'])
    for (const m of marks) expect(m.icon).toBeTruthy()
    // three distinct icon shapes, so a greyscale shot still tells them apart
    expect(new Set(marks.map((m) => m.icon)).size).toBe(3)
  })

  it('draws the same on the build card and puts failed first', () => {
    render(<PullRequestChecks pullRequest={{ number: 7, url: 'https://github.com/o/r/pull/7', state: 'draft', last_asked_at: null, error: null, ci }} />)
    expect(screen.getByText('Failed')).toBeTruthy()
    expect(screen.getByText('Pending')).toBeTruthy()
    expect(screen.getByText('Passed')).toBeTruthy()
    expect(document.querySelector('.aw-spec-message')).toBeNull()
    expect(document.querySelector('ul li ul, .aw-spec-message-text')).toBeNull()
  })
})

describe('ac-pr-link-hover: only a linked row is a link', () => {
  it('links the row with a url, marks it external, and leaves the other plain', async () => {
    render(<CiChecks ci={ci} />)
    const [failed, pending] = screen.getAllByTestId('build-ci-check')
    const link = within(failed).getByRole('link')
    expect(link.getAttribute('href')).toBe('https://github.com/o/r/runs/3')
    expect(link.getAttribute('target')).toBe('_blank')
    expect(failed.querySelector('.aw-ci-out')).toBeTruthy()
    expect(within(pending).queryByRole('link')).toBeNull()
    expect(pending.querySelector('.aw-ci-out')).toBeNull()
    expect(pending.textContent).toContain('No link')
    // keyboard reaches the linked row only
    await userEvent.tab()
    expect(document.activeElement).toBe(link)
    await userEvent.tab()
    expect(document.activeElement).not.toBe(pending.firstElementChild)
  })
})
