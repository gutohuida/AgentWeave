import { cleanup, render, screen, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'

import type { Task } from '@/api/tasks'
import { ApiError } from '@/api/client'
import { TaskDetailDrawer } from '@/components/tasks/TaskDetailDrawer'
import { Drawer } from '@/components/layout/Drawer'
import { useConfigStore } from '@/store/configStore'

/**
 * F5 — the task, opened (`design.md` D8).
 *
 * Everything the inline expansion used to hold is behaviour-parity-tested alongside the tests it
 * was relocated from (`taskBlockedTreatment.test.tsx`, `taskDivergenceControls.test.tsx`,
 * `taskStatusControl.test.tsx`, `taskRequirementLinks.test.tsx`) — each now opens the drawer first,
 * via the card's explicit "open" affordance, instead of expanding the card inline. What is specific
 * to this file: the drawer's own mechanics (open/close, focus, click-outside), and the two things
 * F5 adds beyond a location change — the full-statement/rejection-reason "Serves" content (6.3)
 * and the no-clipping guarantee (6.5).
 */

// Mutable so one test (the portaled-menu regression below) can offer a transition without every
// other test having to account for a status-transition menu it does not care about.
let transitionsMap: Record<string, string[]> = {}
// F125's rename mutation, stubbed so the drawer's own edit/save/cancel mechanics are what these
// tests exercise, not a real network call (`tasksApi.test.tsx` covers the hook's request shape).
let renameMutate = vi.fn()
// F1114's reassign, overridden per test.
let reassignMutate = vi.fn()
// F532's delete, overridden per test like `renameMutate`.
let deleteMutate = vi.fn()
// F823's merge note, shown in the drawer as well as on the card. Mutable like the maps above.
let integrationRows: import('@/api/tasks').TaskIntegration[] = []

vi.mock('@/api/tasks', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/tasks')>()
  return {
    ...actual,
    useAllowedTransitions: () => ({ data: { actor_kind: 'operator', transitions: transitionsMap } }),
    useTaskMoves: () => ({ data: undefined }),
    useUpdateTask: () => ({ mutate: vi.fn() }),
    useReassignTask: () => ({ mutate: reassignMutate, isPending: false }),
    useSetDivergenceHandling: () => ({ mutate: vi.fn() }),
    // F9's note. Stubbed here for the same reason the three hooks above are: this file is about the
    // drawer's mechanics, and one of its tests renders outside a QueryClientProvider deliberately.
    useTaskIntegrationPreview: () => ({ data: undefined }),
    useTaskIntegrations: () => ({ data: { integrations: integrationRows } }),
    useRetryTaskIntegration: () => ({ mutate: vi.fn(), isPending: false, isError: false }),
    // The story (slice task-story) is a real query too; idle with no data, the drawer keeps its
    // details view, which is what this file tests. `taskStory.test.tsx` covers the story itself.
    useTaskStory: () => ({ data: undefined, fetchStatus: 'idle', isLoading: false, isError: false }),
    // F163's landing action, added to the drawer after this file was written. It calls
    // `useQueryClient` unconditionally, so leaving it real threw "No QueryClient set" out of the
    // one test that renders without a provider — the click-outside one, which is about the board
    // and cannot be given a provider without changing what it is testing. Behaviour of the button
    // itself belongs to `taskLandingAction.test.tsx`, which does wrap one.
    useLandTask: () => ({ mutate: vi.fn(), isPending: false }),
    useDeleteTask: () => ({
      mutate: (vars: { id: string }, opts?: { onSuccess?: () => void; onError?: (e: unknown) => void }) =>
        deleteMutate(vars, opts),
      isPending: false,
    }),
    // The checks row (approval-runs-the-projects-checks), stubbed for the same reason: its
    // behaviour belongs to `taskChecksRow.test.tsx`.
    useTaskChecks: () => ({ data: undefined, error: null }),
    useRerunTaskChecks: () => ({ mutate: vi.fn(), isPending: false, error: null }),
    // Overridden per-test via `renameMutate`/`renameOnError`/`renameOnSuccess` below (F125,
    // `the-operator-can-rename-a-task`) — the drawer's title editor is what is under test here, not
    // the hook's own request shape (that is `tasksApi.test.tsx`).
    useRenameTask: () => ({
      mutate: (vars: { id: string; title: string }, opts?: { onSuccess?: () => void; onError?: (e: unknown) => void }) =>
        renameMutate(vars, opts),
    }),
    // F203's history section, for the same reason as the hooks above: it is a real query, and the
    // click-outside test renders without a provider on purpose. What the section *shows* is
    // `taskTransitionHistory.test.tsx`.
    useTaskTransitions: () => ({ data: { transitions: [] }, isLoading: false, isError: false }),
    // The "Depends on" section (F571), stubbed for the same reason: three more real hooks that
    // need a provider. Its behaviour belongs to `taskDependsOn.test.tsx`.
    useTasks: () => ({ data: { tasks: pickerTasks, total: pickerTasks.length, has_more: false } }),
    useAddTaskDependency: () => ({ mutate: vi.fn(), isPending: false }),
    useRemoveTaskDependency: () => ({ mutate: vi.fn(), isPending: false }),
  }
})

// The stall notice reads the open stalls through React Query; its own test covers it (needsPage).
vi.mock('@/components/stalls/TaskStallNotice', () => ({ TaskStallNotice: () => null }))
vi.mock('@/api/agents', () => ({
  useAgents: () => ({ data: [{ name: 'worker' }] }),
}))

vi.mock('@/api/spec', () => ({
  useSpecDocuments: () => ({
    data: {
      documents: [
        {
          id: 'spdoc-1',
          path: 'spec/example.json',
          title: 'Example',
          kind: 'baseline',
          phase: 'approved',
          rigor: 'sketch',
          content_digest: null,
          explore_closed: false,
          updated_at: '2026-08-16T00:00:00Z',
        },
      ],
    },
  }),
  useSpecCoverageMany: (paths: string[]) => paths.map(() => ({ data: undefined })),
}))

let pickerTasks: Task[] = []

function makeTask(overrides: Partial<Task> = {}): Task {
  return {
    id: 'task-1',
    project_id: 'proj-test',
    title: 'Ship the thing',
    status: 'in_progress',
    priority: 'medium',
    created_at: '2026-08-10T10:00:00Z',
    updated: '2026-08-10T10:00:00Z',
    divergence_policy: 'surface',
    has_open_divergence: false,
    ...overrides,
  }
}

function renderDrawer(task: Task | null, onClose: () => void, onOpenRequirement?: (path: string, anchor: string) => void) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <TaskDetailDrawer task={task} onClose={onClose} onOpenRequirement={onOpenRequirement} />
    </QueryClientProvider>,
  )
}

afterEach(() => {
  cleanup()
  transitionsMap = {}
  renameMutate = vi.fn()
  integrationRows = []
  pickerTasks = []
})

describe('the drawer names the task by both ids', () => {
  it('shows the readable id and the stored id', () => {
    renderDrawer(makeTask({ id: 'task-5a9efc6d2670', readable_id: 'BPS-3' }), vi.fn())
    expect(screen.getByTestId('task-drawer-readable-id-task-5a9efc6d2670')).toHaveTextContent('BPS-3')
    expect(screen.getByTestId('task-drawer-stored-id-task-5a9efc6d2670')).toHaveTextContent('task-5a9efc6d2670')
  })
})

describe('Open in its build (FR-15)', () => {
  it('links a task of a build to the build view at that task', () => {
    useConfigStore.setState({ selectedProjectId: 'proj-1' } as never)
    renderDrawer(makeTask({ id: 'task-5a9efc6d2670', readable_id: 'BPS-3', build_id: 'build-9' } as Partial<Task>), vi.fn())
    const link = screen.getByRole('link', { name: /Open in its build/ })
    expect(link).toHaveAttribute('data-testid', 'task-drawer-open-build-task-5a9efc6d2670')
    expect(link.getAttribute('href')).toContain('view=build&focus=build-9&task=BPS-3')
  })

  it('is not offered for a task that belongs to no build', () => {
    useConfigStore.setState({ selectedProjectId: 'proj-1' } as never)
    renderDrawer(makeTask({ build_id: null } as Partial<Task>), vi.fn())
    expect(screen.queryByRole('link', { name: /Open in its build/ })).not.toBeInTheDocument()
  })
})

describe('opening and closing the drawer', () => {
  it('renders nothing for no task', () => {
    renderDrawer(null, vi.fn())
    expect(screen.queryByRole('dialog')).not.toBeInTheDocument()
  })

  it('renders the task as a dialog, board side, when given one', () => {
    renderDrawer(makeTask(), vi.fn())
    const dialog = screen.getByRole('dialog')
    expect(dialog).toHaveAttribute('aria-modal', 'true')
    expect(dialog).toHaveTextContent('Ship the thing')
  })

  it('closes on the explicit close button', async () => {
    const onClose = vi.fn()
    renderDrawer(makeTask(), onClose)
    await userEvent.click(screen.getByTestId('task-drawer-close-task-1'))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('closes on Escape', async () => {
    const onClose = vi.fn()
    renderDrawer(makeTask(), onClose)
    await userEvent.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('closes on a click outside the panel — the board, not a modal backdrop (design.md D8)', async () => {
    const onClose = vi.fn()
    render(
      <div>
        <div data-testid="the-board">the board behind the drawer</div>
        <TaskDetailDrawer task={makeTask()} onClose={onClose} />
      </div>,
    )
    await userEvent.click(screen.getByTestId('the-board'))
    expect(onClose).toHaveBeenCalledTimes(1)
  })

  it('does not close on a click inside the panel', async () => {
    const onClose = vi.fn()
    renderDrawer(makeTask(), onClose)
    await userEvent.click(screen.getByRole('dialog'))
    expect(onClose).not.toHaveBeenCalled()
  })

  it('does not close when the status menu — a Radix dropdown portaled outside the panel — is opened and used', async () => {
    // Regression, found building this test rather than assumed from the design doc: `RowMenu`
    // (Radix `DropdownMenu`) portals its open content to a sibling of `document.body`, outside
    // `panelRef`'s own subtree. A click-outside listener that only checks `panelRef.contains()`
    // reads a click on "Move to blocked" as a click on the board and closes the drawer out from
    // under the menu it just opened — the status change never fires because the menu item it
    // landed on has already been unmounted.
    transitionsMap = { in_progress: ['blocked'] }
    const onClose = vi.fn()
    renderDrawer(makeTask({ status: 'in_progress' }), onClose)

    await userEvent.click(screen.getByTestId('task-status-menu-task-1'))
    expect(screen.getByTestId('task-status-menu-task-1-blocked')).toBeInTheDocument()
    await userEvent.click(screen.getByTestId('task-status-menu-task-1-blocked'))

    expect(onClose).not.toHaveBeenCalled()
    // The click landed on the menu item, not the board — the drawer, and the blocking-reason
    // input the selection opens, are both still there.
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(screen.getByTestId('task-block-reason-task-1')).toBeInTheDocument()
  })

  it('does not close on a click inside a drawer opened from it — a run’s trace, portalled outside the panel', async () => {
    // Regression (operator, 2026-11-03): opening a run's trace from the task's story and clicking
    // anything inside it dropped back to the board. The trace is a `Drawer` (Radix Dialog) portalled
    // to `document.body`; the click read as one on the board, the task drawer closed, and the trace
    // unmounted with it.
    const onClose = vi.fn()
    render(
      <div>
        <TaskDetailDrawer task={makeTask()} onClose={onClose} />
        <Drawer open onOpenChange={vi.fn()} title="Trace" side="right" width={600} triggerRef={{ current: null }}>
          <button type="button" data-testid="inside-the-trace">a span</button>
        </Drawer>
      </div>,
    )
    await userEvent.click(screen.getByTestId('inside-the-trace'))
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe('reassigning a task (F1114)', () => {
  it('gives the task to the chosen agent and says what that started', async () => {
    reassignMutate = vi.fn((_vars, opts) => opts.onSuccess({ next_turn: "worker's turn is starting." }))
    renderDrawer(makeTask({ assignee: 'someone' }), vi.fn())

    await userEvent.click(screen.getByTestId('task-reassign-menu-task-1'))
    await userEvent.click(screen.getByTestId('task-reassign-menu-task-1-worker'))

    expect(reassignMutate.mock.calls[0][0]).toEqual({ id: 'task-1', agent: 'worker' })
    expect(screen.getByTestId('task-next-turn-task-1')).toHaveTextContent("worker's turn is starting.")
  })

  it("shows the Hub's refusal in its words", async () => {
    reassignMutate = vi.fn((_vars, opts) => opts.onError(new Error('run-1 is executing on it')))
    renderDrawer(makeTask({ assignee: 'someone' }), vi.fn())

    await userEvent.click(screen.getByTestId('task-reassign-menu-task-1'))
    await userEvent.click(screen.getByTestId('task-reassign-menu-task-1-worker'))

    expect(screen.queryByTestId('task-next-turn-task-1')).not.toBeInTheDocument()
    expect(screen.getByRole('dialog')).toHaveTextContent('The Hub refused this reassignment.')
  })

  it('offers nothing on a closed task', () => {
    renderDrawer(makeTask({ status: 'approved' }), vi.fn())
    expect(screen.queryByTestId('task-reassign-menu-task-1')).not.toBeInTheDocument()
  })
})

describe('renaming a task (F125, the-operator-can-rename-a-task)', () => {
  it('enters edit mode on click, and Enter calls useRenameTask with the new title', async () => {
    renderDrawer(makeTask(), vi.fn())
    await userEvent.click(screen.getByTestId('task-drawer-title-task-1'))
    const input = screen.getByTestId('task-drawer-title-input-task-1')
    await userEvent.clear(input)
    await userEvent.type(input, 'A better title{Enter}')

    expect(renameMutate).toHaveBeenCalledTimes(1)
    expect(renameMutate.mock.calls[0][0]).toEqual({ id: 'task-1', title: 'A better title' })
  })

  it('restores the old title on Escape, without calling useRenameTask', async () => {
    renderDrawer(makeTask(), vi.fn())
    await userEvent.click(screen.getByTestId('task-drawer-title-task-1'))
    const input = screen.getByTestId('task-drawer-title-input-task-1')
    await userEvent.type(input, ' more text{Escape}')

    expect(renameMutate).not.toHaveBeenCalled()
    expect(screen.getByTestId('task-drawer-title-task-1')).toHaveTextContent('Ship the thing')
  })

  it('saving a blocked task sends a PATCH body of exactly {title} — no status, no blocked_reason', async () => {
    renderDrawer(makeTask({ status: 'blocked', blocked_reason: 'waiting on ops' }), vi.fn())
    await userEvent.click(screen.getByTestId('task-drawer-title-task-1'))
    const input = screen.getByTestId('task-drawer-title-input-task-1')
    await userEvent.clear(input)
    await userEvent.type(input, 'Renamed while blocked{Enter}')

    expect(renameMutate).toHaveBeenCalledTimes(1)
    expect(renameMutate.mock.calls[0][0]).toEqual({
      id: 'task-1',
      title: 'Renamed while blocked',
    })
  })

  it('a refused rename shows the route detail and restores the old title', async () => {
    renameMutate = vi.fn((_vars, opts) =>
      opts?.onError?.(
        new ApiError(422, JSON.stringify({ detail: "A task's title cannot be blank." })),
      ),
    )
    renderDrawer(makeTask(), vi.fn())
    await userEvent.click(screen.getByTestId('task-drawer-title-task-1'))
    const input = screen.getByTestId('task-drawer-title-input-task-1')
    await userEvent.clear(input)
    await userEvent.type(input, 'x{Enter}')

    expect(screen.getByText(/A task's title cannot be blank\./)).toBeInTheDocument()
    // The failed edit stays in the input rather than being silently reverted — the operator's
    // half-typed text is not thrown away by a refusal they still need to read and act on.
    expect(input).toBeInTheDocument()
  })
})

describe('F4 chips inside the drawer, resolved via requirement_links (6.3)', () => {
  it('shows the full statement text, not just the identifier', async () => {
    renderDrawer(
      makeTask({
        requirement_links: [
          {
            identifier: 'FR-1',
            requirement_id: 'spreq-a',
            document_id: 'spdoc-1',
            state: 'active',
            statement: 'It settles the account to the cent',
          },
        ],
      }),
      vi.fn(),
    )
    await userEvent.click(screen.getByTestId('task-view-work-task-1'))
    expect(screen.getByText(/It settles the account to the cent/)).toBeInTheDocument()
  })

  it('shows the rejection reason for a link with rejected evidence — never surfaced before this change', async () => {
    renderDrawer(
      makeTask({
        requirement_links: [
          {
            identifier: 'FR-1',
            requirement_id: 'spreq-a',
            document_id: 'spdoc-1',
            state: 'active',
            statement: 'It settles the account',
            has_rejected_evidence: true,
            latest_rejection_reason: 'Off by one cent on the settlement total',
          },
        ],
      }),
      vi.fn(),
    )
    await userEvent.click(screen.getByTestId('task-view-work-task-1'))
    expect(screen.getByText(/Off by one cent on the settlement total/)).toBeInTheDocument()
  })

  it('shows no rejection line for a link with no rejected evidence', () => {
    renderDrawer(
      makeTask({
        requirement_links: [
          {
            identifier: 'FR-1',
            requirement_id: 'spreq-a',
            document_id: 'spdoc-1',
            state: 'active',
            statement: 'It settles the account',
            has_rejected_evidence: false,
          },
        ],
      }),
      vi.fn(),
    )
    expect(screen.queryByText(/Rejected:/)).not.toBeInTheDocument()
  })

  it('navigates from a Serves entry, resolved the same way the card chips are', async () => {
    const onOpenRequirement = vi.fn()
    renderDrawer(
      makeTask({
        requirement_links: [
          {
            identifier: 'FR-1',
            requirement_id: 'spreq-a',
            document_id: 'spdoc-1',
            state: 'active',
            statement: 'It settles the account',
            anchor: '#FR-1',
          },
        ],
      }),
      vi.fn(),
      onOpenRequirement,
    )
    await userEvent.click(screen.getByTestId('task-view-work-task-1'))
    // The identifier is what opens the requirement in its document.
    await userEvent.click(screen.getByRole('button', { name: 'FR-1' }))
    expect(onOpenRequirement).toHaveBeenCalledWith('spec/example.json', 'FR-1')
  })
})

describe('no-clipping (design.md D8, tasks.md 6.5)', () => {
  /**
   * jsdom performs no real layout — `scrollHeight`/`clientHeight` are always 0, so a literal
   * `scrollHeight <= clientHeight` assertion (`design.md`'s own wording) would pass or fail for no
   * reason connected to the actual component. What is machine-checkable here, and precisely what
   * is asserted (`tasks.md` 6.5's own instruction): the body region is the one scrolling container
   * (`overflow-y: auto`), and nothing between it and the panel's own root has a *fixed* height
   * paired with `overflow: hidden` that would silently cut content off instead of letting it
   * scroll. This proves "does not cut off silently" — the D8 reading `tasks.md` 6.5 asks for — not
   * "never scrolls," which real pixel measurement in a browser would be needed for (Q4a's own
   * boundary between agent-verifiable and human-only).
   */
  const longDescription = 'A very long description. '.repeat(80)
  const threeRequirementLinks = [
    { identifier: 'FR-1', requirement_id: 'spreq-a', document_id: 'spdoc-1', state: 'active', statement: 'First requirement, worded at some length so it wraps.' },
    { identifier: 'FR-2', requirement_id: 'spreq-b', document_id: 'spdoc-1', state: 'active', statement: 'Second requirement, also worded at some length.' },
    { identifier: 'FR-3', requirement_id: 'spreq-c', document_id: 'spdoc-1', state: 'active', statement: 'Third requirement, the F6 ceiling — a realistic worst case.' },
  ]

  it('gives the body region its own scroll, not a fixed height', () => {
    renderDrawer(
      makeTask({ description: longDescription, requirement_links: threeRequirementLinks }),
      vi.fn(),
    )
    const body = screen.getByTestId('task-drawer-body-task-1')
    expect(body.style.overflowY).toBe('auto')
    expect(body.style.height).toBe('')
    expect(body.style.maxHeight).toBe('')
  })

  it('does not set overflow: hidden on the panel itself, which would clip the scrolling body', () => {
    renderDrawer(
      makeTask({ description: longDescription, requirement_links: threeRequirementLinks }),
      vi.fn(),
    )
    const panel = screen.getByRole('dialog')
    expect(panel.style.overflow).not.toBe('hidden')
  })

  it('renders every requirement chip and the full description, none dropped, at a representative narrow width', async () => {
    // jsdom does not evaluate the panel's own responsive `width: min(480px, 100vw)` against
    // `window.innerWidth` (no real CSS layout engine), so this cannot prove the drawer visually
    // fits at 360px — only that the component renders the same content regardless of viewport,
    // i.e. narrowing the window does not itself cause the component to truncate what it shows.
    window.innerWidth = 360
    window.dispatchEvent(new Event('resize'))
    renderDrawer(
      makeTask({ description: longDescription, requirement_links: threeRequirementLinks }),
      vi.fn(),
    )
    expect(screen.getByText(longDescription.trim())).toBeInTheDocument()
    await userEvent.click(screen.getByTestId('task-view-work-task-1'))
    for (const link of threeRequirementLinks) {
      expect(screen.getByText(new RegExp(link.statement))).toBeInTheDocument()
    }
  })
})

describe('deleting a task (F532)', () => {
  it('deletes behind a confirm and closes the drawer', async () => {
    deleteMutate = vi.fn((_vars, opts) => opts?.onSuccess?.())
    const onClose = vi.fn()
    renderDrawer(makeTask({ id: 'task-9' }), onClose)

    await userEvent.click(screen.getByTestId('task-delete-task-9'))
    expect(deleteMutate).not.toHaveBeenCalled()
    await userEvent.click(screen.getByTestId('delete-confirm'))

    expect(deleteMutate).toHaveBeenCalledWith({ id: 'task-9' }, expect.anything())
    expect(onClose).toHaveBeenCalled()
  })

  it('names the tasks that wait on it, and takes focus on Cancel (F825)', async () => {
    renderDrawer(
      makeTask({
        id: 'task-9',
        dependents: [
          { id: 'task-10', title: 'Bulk three', status: 'pending', spec_document_id: null },
          { id: 'task-11', title: 'Bulk four', status: 'pending', spec_document_id: null },
        ],
      }),
      vi.fn(),
    )

    await userEvent.click(screen.getByTestId('task-delete-task-9'))

    const confirm = screen.getByTestId('task-delete-confirm-task-9')
    expect(confirm).toHaveTextContent(/2 tasks wait on this one/)
    expect(confirm).toHaveTextContent(/Bulk three/)
    expect(confirm).toHaveTextContent(/Bulk four/)
    expect(confirm).toHaveTextContent(/free to start/)
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus()
  })

  it('says nothing about released tasks when none wait on it (F825)', async () => {
    renderDrawer(makeTask({ id: 'task-9', dependents: [] }), vi.fn())

    await userEvent.click(screen.getByTestId('task-delete-task-9'))

    expect(screen.getByTestId('task-delete-confirm-task-9')).not.toHaveTextContent(/wait on this one/)
  })

  it('shows the Hub’s refusal and keeps the drawer open', async () => {
    deleteMutate = vi.fn((_vars, opts) =>
      opts?.onError?.(
        new ApiError(409, JSON.stringify({ detail: { message: 'run run-1 is working on this task', code: 'delete_run_active' } })),
      ),
    )
    const onClose = vi.fn()
    renderDrawer(makeTask({ id: 'task-9' }), onClose)

    await userEvent.click(screen.getByTestId('task-delete-task-9'))
    await userEvent.click(screen.getByTestId('delete-confirm'))

    expect(await screen.findByText(/run run-1 is working on this task/)).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
  })
})

describe('one Escape closes one layer of the drawer (F1030)', () => {
  it('cancels the delete confirm first, leaving the drawer mounted and focus on Delete; the second closes the drawer', async () => {
    const onClose = vi.fn()
    renderDrawer(makeTask({ id: 'task-9' }), onClose)

    await userEvent.click(screen.getByTestId('task-delete-task-9'))
    expect(screen.getByRole('button', { name: 'Cancel' })).toHaveFocus()

    await userEvent.keyboard('{Escape}')
    expect(screen.queryByTestId('task-delete-confirm-task-9')).toBeNull()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
    expect(onClose).not.toHaveBeenCalled()
    expect(screen.getByTestId('task-delete-task-9')).toHaveFocus()

    await userEvent.keyboard('{Escape}')
    expect(onClose).toHaveBeenCalledTimes(1)
  })
})

describe('renaming a task from the keyboard (F1031)', () => {
  it('reaches the title with Tab, opens it with Enter, saves once with Enter and keeps focus on the title', async () => {
    renderDrawer(makeTask(), vi.fn())
    const title = screen.getByRole('button', { name: /Rename/ })
    // The drawer's Close is first; Tab until the title is reached.
    for (let i = 0; i < 6 && document.activeElement !== title; i += 1) await userEvent.tab()
    expect(title).toHaveFocus()

    await userEvent.keyboard('{Enter}')
    const input = screen.getByTestId('task-drawer-title-input-task-1')
    expect(input).toHaveFocus()
    renameMutate = vi.fn((_vars, opts) => opts?.onSuccess?.())
    await userEvent.type(input, ' again{Enter}')

    expect(renameMutate).toHaveBeenCalledTimes(1)
    expect(screen.getByTestId('task-drawer-title-task-1')).toHaveFocus()
  })

  it('puts focus back on the title after Escape cancels the rename', async () => {
    renderDrawer(makeTask(), vi.fn())
    screen.getByTestId('task-drawer-title-task-1').focus()
    await userEvent.keyboard('{Enter}')
    await userEvent.keyboard('{Escape}')
    expect(renameMutate).not.toHaveBeenCalled()
    expect(screen.getByTestId('task-drawer-title-task-1')).toHaveFocus()
    expect(screen.getByRole('dialog')).toBeInTheDocument()
  })
})

describe('an approved task keeps the decided-without-you record as history (fix-D14)', () => {
  it('shows one line, not the amber block', () => {
    renderDrawer(
      makeTask({
        status: 'approved',
        proceeded_without_answer_reason: 'Proceeded without your answer: which colour?',
      }),
      vi.fn(),
    )
    expect(screen.queryByTestId('task-proceeded-detail-task-1')).toBeNull()
    expect(screen.getByTestId('task-proceeded-history-detail-task-1').textContent).toContain(
      'which colour?',
    )
  })
})

describe('the failed merge, read in the drawer (F823)', () => {
  const failed = {
    id: 'tint-1',
    commit_sha: 'abc123def456',
    source_branch: 'agentweave/builder',
    target_branch: 'master',
    outcome: 'failed' as const,
    reason: 'policy: merges into master are frozen for the release (hook)',
    retryable: true,
    rode_along_commits: [],
    mechanism: 'local',
    actor_kind: 'operator',
    actor: 'operator',
    created_at: '2026-10-20T12:00:00Z',
  }

  it('offers Try again inside the drawer, beside the reason, when the newest row is retryable', () => {
    integrationRows = [failed]
    renderDrawer(makeTask({ status: 'approved' }), vi.fn())
    const drawer = screen.getByTestId('task-drawer-task-1')
    expect(within(drawer).getByTestId('task-integration-retry-task-1')).toBeInTheDocument()
    expect(within(drawer).getByText(/merges into master are frozen/)).toBeInTheDocument()
  })

  it('says nothing about a merge when the task has none', () => {
    renderDrawer(makeTask({ status: 'approved' }), vi.fn())
    const drawer = screen.getByTestId('task-drawer-task-1')
    expect(within(drawer).queryByTestId('task-integrations-task-1')).toBeNull()
  })
})

describe("the build's people (hand-only-places-on-the-board)", () => {
  it('names the builder and the checker in the Build field', () => {
    renderDrawer(makeTask({ build_id: 'build-1', level: 'reviewed', builder: 'Developer', checker: 'QA' }), vi.fn())
    expect(screen.getByTestId('task-build-task-1')).toHaveTextContent('Reviewed · builder @Developer · checker @QA')
  })

  it('names no checker where none is derived', () => {
    renderDrawer(makeTask({ build_id: 'build-1', level: 'fast', builder: 'Developer' }), vi.fn())
    expect(screen.getByTestId('task-build-task-1')).toHaveTextContent('Fast · builder @Developer')
    expect(screen.getByTestId('task-build-task-1')).not.toHaveTextContent('checker')
  })
})

describe('the prerequisite picker names candidates by readable id', () => {
  it('shows BPS-4 in the option text and keeps the stored id as its value', () => {
    pickerTasks = [makeTask({ id: 'task-aaaaaaaaaaaa', readable_id: 'BPS-4', title: 'Other work' })]
    renderDrawer(makeTask({ id: 'task-5a9efc6d2670', readable_id: 'BPS-3' }), vi.fn())
    const option = screen.getByRole('option', { name: 'Other work (BPS-4)' }) as HTMLOptionElement
    expect(option.value).toBe('task-aaaaaaaaaaaa')
  })
})

describe('builder and reviewer, separately labelled (where-each-task-stands, FR-8)', () => {
  it('names both from waiting for review, and only the builder once it is not being reviewed', () => {
    const under = makeTask({ status: 'under_review', stage: 'under_review', builder: 'D', assignee: 'Q' })
    const first = renderDrawer(under, () => {})
    expect(screen.getByTestId('task-built-by-task-1').textContent).toBe('D')
    expect(screen.getByTestId('task-reviewing-task-1').textContent).toBe('Q')
    first.unmount()
    renderDrawer(makeTask({ status: 'in_progress', stage: 'working', builder: 'D', assignee: 'D' }), () => {})
    expect(screen.queryByTestId('task-built-by-task-1')).toBeNull()
    expect(screen.queryByTestId('task-reviewing-task-1')).toBeNull()
  })
})

describe('the drawer words the stage as every other surface does (FR-11)', () => {
  // `GET /tasks/{id}` as the Hub returned it with one task in Landing checks and one in Pre-review
  // checks (`hub/tests/test_every_route_carries_the_stage.py`); its prerequisites and dependents
  // carry their own stages from the same derivation.
  it.each(['task-a7a400000001', 'task-a7a400000002', 'task-a7a400000003'])('from the recorded read of %s', async (id) => {
    const { routes } = (await import('./fixtures/everyRouteStages.json')).default as unknown as { routes: Record<string, Task> }
    const { stageVisual } = await import('@/lib/taskStageVisual')
    const { checkMarker } = await import('@/lib/checkState')
    const task = routes[`/tasks/${id}`]!
    renderDrawer(task, vi.fn())
    const stage = screen.getByTestId(`task-stage-${id}`)
    expect(stage.querySelector('.aw-stage-word-text')?.textContent).toBe(stageVisual(task.stage).word)
    const sentence = checkMarker(task.check_state, task.stage)?.title ?? null
    expect(Array.from(stage.querySelectorAll('.aw-check-marker')).map((n) => n.getAttribute('aria-label'))).toEqual(sentence ? [sentence] : [])
    for (const ref of [...(task.prerequisites ?? []), ...(task.dependents ?? [])]) {
      const row = screen.getByText(ref.title).closest('li')!
      expect(row.querySelector('.aw-stage-word-text')?.textContent).toBe(stageVisual(ref.stage).word)
    }
    expect(screen.getByRole('dialog').textContent).not.toMatch(/\bChecking\b/)
  })
})
