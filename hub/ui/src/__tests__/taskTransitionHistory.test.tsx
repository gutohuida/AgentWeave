import { describe, it, expect, vi, afterEach } from 'vitest'
import { cleanup, fireEvent, render, screen } from '@testing-library/react'

import { TaskTransitionHistory } from '@/components/tasks/TaskTransitionHistory'

import sendBack from './fixtures/taskTransitionSendBack.json'

/**
 * F203: `task_transitions` recorded every accepted move — who asked, from what, under which
 * policy — and nothing could read it. The drives opened sqlite to answer "who moved this?".
 *
 * The distinctions asserted here are the ones the table bothers to record separately: the
 * operator is not a run, and a move the Hub made on a run's behalf (`origin: "runtime"`) is not
 * a move that run chose.
 */

const ROWS = [
  {
    id: 'ttr-1',
    sequence: 1,
    task_id: 'task-1',
    from_status: 'pending',
    to_status: 'assigned',
    actor_kind: 'operator',
    actor_agent: null,
    run_id: null,
    origin: 'actor',
    policy_digest: null,
    created_at: '2026-09-22T10:00:00Z',
  },
  {
    id: 'ttr-2',
    sequence: 2,
    task_id: 'task-1',
    from_status: 'assigned',
    to_status: 'in_progress',
    actor_kind: 'run',
    actor_agent: 'builder',
    run_id: 'run-9',
    origin: 'runtime',
    policy_digest: 'abcdef1234567890',
    created_at: '2026-09-22T10:05:00Z',
  },
]


// The trace drawer itself is covered by traces.test.tsx; here a trace link is a button that reports
// which run it was asked to open.
const traceOpened = vi.hoisted(() => vi.fn())
vi.mock('@/components/traces/TraceDrawer', () => ({
  TraceButton: ({ runId, testId }: { runId?: string; testId?: string }) => (
    <button type="button" data-testid={testId} onClick={() => traceOpened(runId)}>
      trace
    </button>
  ),
  TraceDrawerPanel: () => null,
}))

let rows: typeof ROWS = ROWS

const overruled = vi.hoisted(() => vi.fn())

vi.mock('@/api/tasks', () => ({
  useTaskTransitions: () => ({
    data: { transitions: rows },
    isLoading: false,
    isError: false,
  }),
  useOverruleSide: () => ({
    isPending: false,
    mutate: (vars: unknown, opts?: { onSuccess?: () => void }) => {
      overruled(vars)
      opts?.onSuccess?.()
    },
  }),
}))

afterEach(() => {
  rows = ROWS
  cleanup()
})

describe('a task’s transition history', () => {
  it('names the operator and the agent separately, because the record does', () => {
    render(<TaskTransitionHistory taskId="task-1" open />)
    const text = screen.getByTestId('task-transitions-task-1').textContent ?? ''

    expect(text).toContain('You')
    expect(text).toContain('builder')
    expect(text).toContain('pending')
    expect(text).toContain('in_progress')
  })

  it('does not credit a run with a move the runtime made on its behalf', () => {
    render(<TaskTransitionHistory taskId="task-1" open />)
    const text = screen.getByTestId('task-transitions-task-1').textContent ?? ''

    expect(text).toContain('was moved for')
  })

  it('shows the policy digest that governed a move, and nothing where none did', () => {
    render(<TaskTransitionHistory taskId="task-1" open />)
    const text = screen.getByTestId('task-transitions-task-1').textContent ?? ''

    expect(text).toContain('abcdef12')
    expect(text).not.toContain('under policy null')
  })

  it('attributes a scheduled job’s move to the flow or loop, whatever order the rows arrive in', () => {
    const job = (id: string, sequence: number, kind: 'flow' | 'loop', name: string) => ({
      ...ROWS[0],
      id,
      sequence,
      origin: 'job',
      job_id: `job-${id}`,
      job_name: name,
      job_kind: kind,
    })
    const flowRow = job('ttr-f', 1, 'flow', 'Ship it')
    const loopRow = job('ttr-l', 2, 'loop', 'Tidy')
    for (const order of [
      [flowRow, loopRow, ROWS[0]],
      [ROWS[0], loopRow, flowRow],
    ]) {
      rows = order as typeof ROWS
      render(<TaskTransitionHistory taskId="task-1" open />)
      const lines = Array.from(
        screen.getByTestId('task-transitions-task-1').querySelectorAll('li'),
      ).map((li) => li.textContent ?? '')
      expect(lines.filter((l) => l.includes('Flow Ship it moved'))).toHaveLength(1)
      expect(lines.filter((l) => l.includes('Loop Tidy moved'))).toHaveLength(1)
      expect(lines.filter((l) => l.includes('You moved'))).toHaveLength(1)
      cleanup()
    }
  })

  it('names the project’s checks for a task they returned, not the operator', () => {
    // `checks-run-before-anyone-reviews` D7: the move is the operator's authority (actor_kind)
    // with the checks as its cause (origin), which must not read as "You".
    rows = [
      {
        ...ROWS[0],
        id: 'ttr-c',
        from_status: 'completed',
        to_status: 'revision_needed',
        origin: 'checks',
      },
    ]
    render(<TaskTransitionHistory taskId="task-1" open />)
    const text = screen.getByTestId('task-transitions-task-1').textContent ?? ''

    expect(text).toContain('The project’s checks moved completed → revision_needed')
    expect(text).not.toContain('You')
  })

  it('shows why a task was sent back: its class and sentence, as the route returns them', () => {
    // FR-8. `fixtures/taskTransitionSendBack.json` is held to the route's real row by
    // `hub/tests/test_every_send_back_says_why.py`.
    rows = [ROWS[0], sendBack] as typeof ROWS
    render(<TaskTransitionHistory taskId="task-1" open />)
    const reason = screen.getByTestId(`task-transition-reason-${sendBack.id}`).textContent ?? ''

    expect(reason).toContain('merge-needed')
    expect(reason).toContain(sendBack.reason)
    expect(screen.getByTestId('task-transitions-task-1').textContent).toContain(
      'reviewer moved under_review → revision_needed',
    )
  })

  it('says a send-back recorded no reason, and adds nothing to other moves', () => {
    rows = [ROWS[0], { ...sendBack, reason_class: null, reason: null }] as typeof ROWS
    render(<TaskTransitionHistory taskId="task-1" open />)

    expect(screen.getByTestId(`task-transition-reason-${sendBack.id}`).textContent).toBe(
      'no reason recorded',
    )
    expect(screen.queryByTestId('task-transition-reason-ttr-1')).toBeNull()
  })

  it('reads the side in words with who decided it and the contested mark, no raw enum', () => {
    const fault = { side: 'harness', decided_by: 'classifier', contested: true, basis: 'The check env failed.' }
    rows = [ROWS[0], { ...sendBack, fault }] as unknown as typeof ROWS
    render(<TaskTransitionHistory taskId="task-1" open />)
    const side = screen.getByTestId(`task-transition-side-${sendBack.id}`).textContent ?? ''

    expect(side).toContain('Checks or tools’ fault')
    expect(side).toContain('decided by the classifier')
    expect(side).not.toContain('harness')
    expect(side).not.toContain('classifier ')
    expect(screen.getByTestId(`task-transition-contested-${sendBack.id}`)).toBeTruthy()
  })

  it('shows an undecided side as such, and offers no contested mark', () => {
    rows = [{ ...sendBack, fault: { side: 'pending', decided_by: 'rule', contested: false } }] as unknown as typeof ROWS
    render(<TaskTransitionHistory taskId="task-1" open />)
    expect(screen.getByTestId(`task-transition-side-${sendBack.id}`).textContent).toContain('Not yet decided')
    expect(screen.queryByTestId(`task-transition-contested-${sendBack.id}`)).toBeNull()
  })

  it('lets the operator change the side, sending the stored name', () => {
    overruled.mockClear()
    rows = [sendBack] as unknown as typeof ROWS
    render(<TaskTransitionHistory taskId="task-1" open />)
    fireEvent.click(screen.getByTestId(`task-transition-change-side-${sendBack.id}`))
    fireEvent.change(screen.getByLabelText('Whose fault'), { target: { value: 'spec' } })
    fireEvent.click(screen.getByTestId(`task-transition-side-save-${sendBack.id}`))
    expect(overruled).toHaveBeenCalledExactlyOnceWith({
      transitionId: sendBack.id,
      side: 'spec',
      reason: 'You set it to: The specification.',
    })
    // The reason is in words, so the row never has to show a stored side name.
    expect(overruled.mock.calls[0][0].reason).not.toContain('side to')
  })

  it('renders nothing for a task whose history predates the table', () => {
    rows = []
    render(<TaskTransitionHistory taskId="task-1" open />)
    expect(screen.queryByTestId('task-transitions-task-1')).toBeNull()
  })
})

describe('every run named in a task’s history opens its trace', () => {
  it('opens run-9’s trace from the move it made, and offers none on the operator’s move', () => {
    traceOpened.mockClear()
    render(<TaskTransitionHistory taskId="task-1" open />)
    expect(screen.queryByTestId('task-transition-trace-ttr-1')).toBeNull()
    fireEvent.click(screen.getByTestId('task-transition-trace-ttr-2'))
    expect(traceOpened).toHaveBeenCalledExactlyOnceWith('run-9')
  })
})
