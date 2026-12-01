import { afterEach, describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen } from '@testing-library/react'
import { TaskStory } from '@/components/tasks/TaskStory'
import { TaskBaseNote } from '@/components/tasks/TaskBaseNote'
import type { StoryEvent, TaskStory as Story } from '@/api/tasks'
// Held to what `GET /tasks/{id}/story` answers by `test_a_checkout_started_from_the_remotes_main_
// is_in_the_story` (hub/tests/test_a_tasks_whole_story_is_in_its_drawer.py).
import routeEvent from './fixtures/taskStoryBaseFromRemote.json'

/**
 * `local-and-github-main-stay-in-sync` FR-10: a task whose checkout started from the remote's main,
 * because the sync could not make the two mains one commit, says so on the task -- a line above
 * every view of the drawer and a row in its story.
 */

const based = routeEvent as StoryEvent
const created: StoryEvent = { kind: 'created', id: 'task-1', at: '2026-11-30T20:59:00+00:00', by: 'Architect' }

const STORY: Story = {
  task: { id: 'task-1', title: 'Split main', status: 'in_progress' },
  summary: {
    runs: 0, cost_usd: null, tokens: null, premium_requests: null, ai_nano_aiu: null,
    evidence: { accepted: 0, rejected: 0, awaiting: 0 }, merged: [], overrides: 0,
  },
  // Oldest first, as the route returns.
  events: [created, based],
}

vi.mock('@/api/tasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/tasks')>()
  return { ...actual, useTaskStory: () => ({ data: STORY, isLoading: false, isError: false }) }
})

afterEach(cleanup)

describe('a task started from the remote main says so', () => {
  it('shows the line above the drawer views, from the route payload', () => {
    render(<TaskBaseNote events={STORY.events} />)
    const note = screen.getByTestId('task-base-from-remote')
    expect(note.textContent).toContain('Started from origin/main: the local main is split')
    expect(note.textContent).toContain("the local main and origin's conflict on README.md")
    expect(note.textContent).toContain('(1111111)')
    expect(note.textContent).toContain('(2222222)')
    expect(note.textContent).not.toContain('task_base_from_remote')
  })

  it('reads the newest note, which is the route’s last', () => {
    const older: StoryEvent = { ...(based as Extract<StoryEvent, { kind: 'base_from_remote' }>), id: 'evt-older', at: '2026-11-30T20:00:00+00:00', remote: 'upstream' }
    render(<TaskBaseNote events={[created, older, based]} />)
    const note = screen.getByTestId('task-base-from-remote')
    expect(note.textContent).toContain('Started from origin/main')
    expect(note.textContent).not.toContain('upstream')
  })

  it('names why the two mains are not one commit, by the sync state', () => {
    const shaped = based as Extract<StoryEvent, { kind: 'base_from_remote' }>
    const cases: Array<[string, string]> = [
      ['unreachable', 'Started from origin/main: origin could not be reached'],
      ['protected', "Started from origin/main: origin's main does not accept the Hub's push"],
      ['dirty', 'Started from origin/main: the local checkout has uncommitted changes'],
      ['something-new', "Started from origin/main: the local main and origin's are not one commit"],
    ]
    for (const [state, head] of cases) {
      render(<TaskBaseNote events={[created, { ...shaped, state }]} />)
      expect(screen.getByTestId('task-base-from-remote').textContent).toContain(head)
      cleanup()
    }
  })

  it('says nothing for a task that started from the shared main', () => {
    render(<TaskBaseNote events={[created]} />)
    expect(screen.queryByTestId('task-base-from-remote')).toBeNull()
    render(<TaskBaseNote events={undefined} />)
    expect(screen.queryByTestId('task-base-from-remote')).toBeNull()
  })

  it('is a row of the story, never folded away', () => {
    render(<TaskStory taskId="task-1" />)
    const row = screen.getByTestId('story-event-evt-base-remote')
    expect(row.textContent).toContain('Started from origin/main: the local main is split')
    expect(row.textContent).toContain("so this checkout was cut from origin's main")
  })
})
