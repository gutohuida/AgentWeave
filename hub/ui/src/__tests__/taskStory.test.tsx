import { describe, expect, it, vi } from 'vitest'
import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { TaskStory } from '@/components/tasks/TaskStory'
import type { TaskStory as Story } from '@/api/tasks'
import { claudePart, claudeSpend, copilotPart, spendOf } from '@/components/accounting/spendFixture'

/**
 * The task story (slice task-story). The payload below is in the order `GET /tasks/{id}/story`
 * returns (`hub/hub/task_story.py`: oldest first, ties cause before effect), so a renderer that
 * re-sorted, reversed or dropped events fails here (CLAUDE.md: a consumer's test uses the route's
 * real order).
 */

const STORY: Story = {
  task: { id: 'task-1', title: 'Watch folders', status: 'approved' },
  summary: {
    runs: 2,
    cost_usd: 2.81,
    spend: claudeSpend(2.81),
    tokens: 23000,
    premium_requests: null,
    ai_nano_aiu: null,
    evidence: { accepted: 1, rejected: 1, awaiting: 0 },
    merged: ['c6aed11aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa'],
    overrides: 1,
  },
  events: [
    { kind: 'created', id: 'task-1', at: '2026-10-16T14:02:00Z', by: 'Architect' },
    {
      kind: 'run', id: 'run-1', at: '2026-10-16T14:05:00Z', agent: 'Builder', status: 'completed',
      ended_at: '2026-10-16T14:16:00Z', duration_seconds: 660, model: 'claude-sonnet-5-5',
      runner: 'claude', cost_usd: 1.84, tokens: 12000, premium_requests: null, ai_nano_aiu: null, spend: claudeSpend(1.84),
      conversation_id: 'conv-1', error: null,
    },
    {
      kind: 'evidence', id: 'ev-old', at: '2026-10-16T14:15:00Z',
      evidence: {
        id: 'ev-old', summary: 'npm test 29/29', kind: 'test_result', locator: 'npm test',
        actor_kind: 'agent', actor: 'Builder', run_id: 'run-1', task_id: 'task-1',
        review_state: 'rejected', latest_review: null, produced_at: '2026-10-16T14:15:00Z',
        footprint: null, command: null, output: null, covers: null,
        requirement: { identifier: 'FR-5', statement: 'A watched folder can be renamed.' },
        superseded_by: 'ev-new',
      },
      reviews: [
        { decision: 'rejected', actor_kind: 'agent', actor: 'QA2', reason: 'rename fails with EPERM', at: '2026-10-16T14:20:00Z' },
      ],
    },
    {
      kind: 'transition', id: 'ttr-1', at: '2026-10-16T14:30:00Z', from: 'under_review',
      to: 'approved', actor_kind: 'run', actor: 'QA2', origin: 'actor', job: null, run_id: 'run-2',
      override_reason: 'the flaky suite fails on main too',
      override_by: 'operator',
    },
    {
      kind: 'evidence', id: 'ev-new', at: '2026-10-16T14:31:00Z',
      evidence: {
        id: 'ev-new', summary: 'npm test 34/34', kind: 'test_result', locator: '',
        actor_kind: 'agent', actor: 'Builder', run_id: 'run-3', task_id: 'task-1',
        review_state: 'accepted', latest_review: null, produced_at: '2026-10-16T14:31:00Z',
        footprint: { kind: 'git', branch: 'agentweave/task/task-1', commit_sha: 'c6aed11aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', outside_workspace_writes: null },
        command: 'npm test', output: '34 passed\n', covers: 'partial',
        requirement: { identifier: 'FR-5', statement: 'A watched folder can be renamed.' },
        superseded_by: null,
      },
      reviews: [
        { decision: 'accepted', actor_kind: 'agent', actor: 'QA2', reason: 'checked the rename', at: '2026-10-16T14:32:00Z' },
      ],
    },
    {
      kind: 'integration', id: 'tin-1', at: '2026-10-16T14:33:00Z', outcome: 'merged',
      commit_sha: 'c6aed11aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa', source_branch: 'agentweave/task/task-1',
      target_branch: 'master', reason: null, mechanism: 'local', actor_kind: 'agent', actor: 'QA2',
    },
  ],
}

const storyOverride = vi.hoisted(() => ({ current: null as unknown }))

vi.mock('@/api/tasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/tasks')>()
  return {
    ...actual,
    useTaskStory: () => ({ data: storyOverride.current ?? STORY, isLoading: false, isError: false }),
  }
})

const diffFetches: string[] = []
vi.mock('@/api/spec', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/spec')>()
  return {
    ...actual,
    useEvidenceDiff: (id: string, enabled: boolean) => {
      if (enabled) diffFetches.push(id)
      return {
        isLoading: false,
        data: enabled
          ? {
              files: [{ path: 'app/watcher.mjs', status: 'M', patch: '@@ -1 +1 @@\n-fs.watch(a)\n+fs.watch(b, { recursive: true })' }],
              base: 'b', commit: 'c', truncated: false, reason: null,
            }
          : undefined,
      }
    },
  }
})

describe('the task story', () => {
  it('renders every event in the order the route returns', () => {
    render(<TaskStory taskId="task-1" />)
    const list = screen.getByTestId('task-story-events-task-1')
    const ids = within(list)
      .getAllByRole('listitem')
      .map((item) => item.getAttribute('data-testid'))
      .filter((id): id is string => !!id && id.startsWith('story-event-'))
    expect(ids).toEqual(STORY.events.map((event) => `story-event-${event.id}`))
  })

  it('answers the summary first: state, cost, runs, evidence counts and what merged', () => {
    render(<TaskStory taskId="task-1" />)
    const summary = screen.getByTestId('task-story-summary-task-1')
    expect(summary.textContent).toContain('approved')
    expect(summary.textContent).toContain('$2.81')
    expect(summary.textContent).toContain('c6aed11a')
  })

  it('shows a Copilot run in AI credits with its ≈ estimate, and a mixed task as one ≈ sum with the parts on hover', () => {
    const run = STORY.events.find((e) => e.kind === 'run')!
    storyOverride.current = {
      ...STORY,
      summary: { ...STORY.summary, cost_usd: 1.84, premium_requests: 2, ai_nano_aiu: 340_000_000_000, spend: spendOf(claudePart(1.84), copilotPart(340)) },
      events: [
        ...STORY.events,
        {
          ...run, id: 'run-cp', at: '2026-10-16T14:40:00Z', runner: 'copilot', model: 'gpt-5.4',
          cost_usd: null, tokens: 3000, premium_requests: 2, ai_nano_aiu: 340_000_000_000, spend: spendOf(copilotPart(340)),
        },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const summary = screen.getByTestId('task-story-summary-task-1')
      expect(summary.querySelector('.aw-spend-headline')?.textContent).toBe('≈ $5.24')
      expect(within(summary).getByRole('tooltip')).toHaveTextContent('$1.84')
      expect(within(summary).getByRole('tooltip')).toHaveTextContent('340 AI credits')
      expect(summary.textContent).toContain('2 premium requests')
      const copilot = screen.getByTestId('story-event-run-cp')
      expect(copilot.querySelector('.aw-spend-headline')?.textContent).toBe('340 AI credits (≈ $3.40)')
      expect(screen.getByTestId('story-event-run-1').textContent).not.toContain('AI credits')
    } finally {
      storyOverride.current = null
    }
  })

  it('shows a Copilot-only task in AI credits, not as an unknown cost', () => {
    storyOverride.current = {
      ...STORY,
      summary: { ...STORY.summary, cost_usd: null, ai_nano_aiu: 150_000_000_000, spend: spendOf(copilotPart(150)) },
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const summary = screen.getByTestId('task-story-summary-task-1')
      expect(summary.querySelector('.aw-spend-headline')?.textContent).toBe('150 AI credits (≈ $1.50)')
      expect(summary.textContent).not.toContain('—')
    } finally {
      storyOverride.current = null
    }
  })

  it('no-zero-anywhere: a task with no recorded spend shows a dash, never $0.00, 0 AI credits or 0 tokens', () => {
    const run = STORY.events.find((e) => e.kind === 'run')!
    storyOverride.current = {
      ...STORY,
      summary: { ...STORY.summary, cost_usd: null, tokens: null, ai_nano_aiu: null, spend: spendOf() },
      events: [{ ...run, cost_usd: null, tokens: null, spend: spendOf() }],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const summary = screen.getByTestId('task-story-summary-task-1')
      expect(summary.querySelector('.aw-story-value')?.textContent).toBe('—')
      for (const el of [summary, screen.getByTestId('story-event-run-1')]) {
        expect(el.textContent).not.toMatch(/\$0\.00|\b0 AI credits|\b0 tokens/)
      }
    } finally {
      storyOverride.current = null
    }
  })

  it('shows the run with its agent, model and cost', () => {
    render(<TaskStory taskId="task-1" />)
    const run = screen.getByTestId('story-event-run-1')
    expect(run.textContent).toContain('Builder')
    expect(run.textContent).toContain('claude-sonnet-5-5')
    expect(run.textContent).toContain('$1.84')
    expect(run.textContent).toContain('11m 0s')
  })

  it('calls out an approval over failing checks, with its reason', () => {
    render(<TaskStory taskId="task-1" />)
    expect(screen.getByTestId('story-override-ttr-1').textContent).toContain(
      'the flaky suite fails on main too',
    )
  })

  it('says an operator override is the operator’s and the Hub’s own override is the Hub’s', () => {
    render(<TaskStory taskId="task-1" />)
    expect(screen.getByTestId('story-override-ttr-1').textContent).toContain('Approved over failing checks.')
    cleanup()
    const reason =
      'The Hub approved over failures that were not this task\'s: `pytest` test_ledger.py::test_a fails on main at 91b59b5aaaaa too (check run chk-1, main 91b59b5aaaaa; fix task task-fix).'
    storyOverride.current = {
      ...STORY,
      events: STORY.events.map((event) =>
        event.kind === 'transition' ? { ...event, override_reason: reason, override_by: 'hub' } : event,
      ),
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const override = screen.getByTestId('story-override-ttr-1')
      expect(override.textContent).toContain("Approved by the Hub over failures that were not this task's")
      expect(override.textContent).toContain('task-fix')
      expect(override.textContent).not.toContain('Approved over failing checks.')
    } finally {
      storyOverride.current = null
    }
  })

  it('marks a replaced piece and shows each review with its reason', () => {
    render(<TaskStory taskId="task-1" />)
    const old = screen.getByTestId('story-event-ev-old')
    expect(old.textContent).toContain('replaced by a later piece')
    expect(old.textContent).toContain('Rejected by QA2')
    expect(old.textContent).toContain('rename fails with EPERM')
  })

  it('opens the proof: the requirement beside the command, its output and the diff', async () => {
    render(<TaskStory taskId="task-1" />)
    expect(diffFetches).not.toContain('ev-new')
    const toggle = screen.getByTestId('evidence-proof-toggle-ev-new')
    expect(toggle.getAttribute('aria-expanded')).toBe('false')
    await userEvent.click(toggle)
    expect(toggle.getAttribute('aria-expanded')).toBe('true')
    const proof = screen.getByTestId('evidence-proof-ev-new')
    expect(proof.textContent).toContain('A watched folder can be renamed.')
    expect(proof.textContent).toContain('npm test')
    expect(screen.getByTestId('evidence-output-ev-new').textContent).toContain('34 passed')
    expect(proof.textContent).toContain('covers part of it')
    expect(diffFetches).toContain('ev-new')
    expect(screen.getByTestId('evidence-diff-ev-new').textContent).toContain('app/watcher.mjs')
  })
})


describe('slice remaining-hidden-data — transitions and runs open their conversation', () => {
  it('links a run, and a transition its run made, to that conversation; a run outside the story gets no link', async () => {
    const { useConfigStore } = await import('@/store/configStore')
    useConfigStore.setState({ selectedProjectId: 'proj-1' })
    const transition = STORY.events.find((e) => e.kind === 'transition')!
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        { ...transition, id: 'ttr-own', run_id: 'run-1' },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      expect(screen.getByTestId('story-run-conversation-run-1')).toBeInTheDocument()
      expect(screen.queryByTestId('story-transition-run-ttr-1')).toBeNull()
      await userEvent.click(screen.getByTestId('story-transition-run-ttr-own'))
      const params = new URLSearchParams(window.location.search)
      expect(params.get('agent')).toBe('Builder')
      expect(params.get('conversation')).toBe('conv-1')
    } finally {
      storyOverride.current = null
    }
  })
})

describe('F731 — a flow is named a flow, as the Details history names it', () => {
  it('reads "Flow <job>" for a move a flow made', () => {
    const transition = STORY.events.find((e) => e.kind === 'transition')!
    storyOverride.current = {
      ...STORY,
      events: [{ ...transition, id: 'ttr-flow', origin: 'job', job: 'build', job_kind: 'flow' }],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      expect(screen.getByTestId('story-event-ttr-flow').textContent).toContain('Flow build')
    } finally {
      storyOverride.current = null
    }
  })
})

describe('F711 — a jammed task tells its jam', () => {
  it('shows a refused turn with its refusal and a failed checkout release with its reason', () => {
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        {
          kind: 'turn', id: 'entry-1', at: '2026-10-16T14:40:00Z', agent: 'beta', review: false,
          state: 'queued', refusal: 'Could not prepare the checkout for task task-1: refusing path',
          ended_reason: null, attempts: 2, run_id: null,
        },
        {
          kind: 'workspace', id: 'ev-ws', at: '2026-10-16T14:41:00Z', outcome: 'release_failed',
          reason: 'Permission denied',
        },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const turn = screen.getByTestId('story-event-entry-1')
      expect(turn.textContent).toContain('beta')
      expect(turn.textContent).toContain('Could not prepare the checkout')
      expect(turn.textContent).toContain('2 attempts')
      expect(screen.getByTestId('story-event-ev-ws').textContent).toContain('Permission denied')
    } finally {
      storyOverride.current = null
    }
  })
})

describe('F768 — a completed task that waited for a reviewer says why', () => {
  it('shows the review_unstaffed event with its reason', () => {
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        {
          kind: 'review_unstaffed', id: 'ev-unstaffed', at: '2026-10-16T14:50:00Z',
          reason: 'No agent can review this: add one.',
        },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const row = screen.getByTestId('story-event-ev-unstaffed')
      expect(row.textContent).toContain('Nobody could be found to review this')
      expect(row.textContent).toContain('No agent can review this: add one.')
    } finally {
      storyOverride.current = null
    }
  })
})

describe('FR-3 — a reviewer the Hub picked says nobody was declared', () => {
  it('names the picked reviewer and that nobody was declared', () => {
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        {
          kind: 'review_staffed', id: 'ev-staffed', at: '2026-11-13T14:50:00Z',
          reviewer: 'critic', declared: false,
          reason: 'Nobody was declared to check T-1, so the Hub picked critic to review it.',
        },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const row = screen.getByTestId('story-event-ev-staffed')
      expect(row.textContent).toContain('The Hub picked critic to review it: nobody was declared')
      expect(row.textContent).toContain('Nobody was declared to check T-1')
    } finally {
      storyOverride.current = null
    }
  })

  it('names a declared checker as named', () => {
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        { kind: 'review_staffed', id: 'ev-declared', at: '2026-11-13T14:50:00Z', reviewer: 'QA', declared: true, reason: null },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const row = screen.getByTestId('story-event-ev-declared')
      expect(row.textContent).toContain('QA reviews it, as its named checker')
      expect(row.textContent).not.toContain('nobody was declared')
    } finally {
      storyOverride.current = null
    }
  })
})

describe('checks-wait-less — a skipped check is in the story, not left out (FR-8)', () => {
  it('names the skipped check on a passed run, and does not call it failing', () => {
    storyOverride.current = {
      ...STORY,
      events: [
        ...STORY.events,
        {
          kind: 'check', id: 'chk-1', at: '2026-10-16T14:34:00Z', state: 'passed', ended_at: '2026-10-16T14:35:00Z',
          results: [
            { name: 'hub-tests', exit_code: null, skipped: true },
            { name: 'lint', exit_code: 0 },
          ],
          error: null, merged_sha: null,
        },
      ],
    }
    try {
      render(<TaskStory taskId="task-1" />)
      const item = screen.getByTestId('story-event-chk-1')
      expect(item).toHaveTextContent('hub-tests skipped (no matching changes)')
      expect(item.querySelector('.tone-red')).toBeNull()
    } finally {
      storyOverride.current = null
    }
  })
})

describe('the task’s run count', () => {
  it('asks Settings › Traces for exactly this task’s runs', async () => {
    const { useTracesRequestStore } = await import('@/store/tracesRequestStore')
    const { useConfigStore } = await import('@/store/configStore')
    useConfigStore.setState({ selectedProjectId: 'proj-a' })
    useTracesRequestStore.getState().clear()
    render(<TaskStory taskId="task-1" />)
    await userEvent.click(screen.getByTestId('task-story-runs-open-task-1'))
    expect(useTracesRequestStore.getState().request).toMatchObject({ task: 'task-1' })
    expect(window.location.search).toContain('tab=environment&section=traces')
  })
})
