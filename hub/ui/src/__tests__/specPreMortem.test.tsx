import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { render, screen, waitFor, within } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { SpecPreMortem } from '@/components/spec/page/SpecPreMortem'
import type { PreMortem } from '@/api/manager'
import { useConfigStore } from '@/store/configStore'
import managerJobsRoute from './fixtures/managerJobs.route.json'

/**
 * The Pre-mortem section on a spec page, fed from the Hub
 * (`the-spec-journey-spends-the-operator-s-attention-only-on-their-decisions`, FR-11). The route
 * answers newest first (`pre_mortem.list_for_document`; pinned by
 * `test_a_button_whose_reader_finds_nothing_or_fails_is_listed_unwritten`), and the list here is in
 * that order. The jobs listing is the route's own fixture. Only `fetch` is stubbed.
 */

const PATH = 'spec/changes/hello-file/spec.json'
const failed: PreMortem = {
  id: 'evt-failed',
  at: '2026-11-22T22:00:00+00:00',
  trigger: 'requested',
  model: 'claude-haiku-5-5',
  outcome: 'failed',
  detail: 'the CLI is not installed',
  cost_usd_micros: null,
  findings: [],
}
const written: PreMortem = {
  id: 'evt-written',
  at: '2026-11-22T21:00:00+00:00',
  trigger: 'criteria_written',
  model: 'claude-haiku-5-5',
  outcome: 'written',
  detail: 'Found 1 ways the change could fail.',
  cost_usd_micros: 900,
  findings: [{ story: 'Under load the route took 900ms.', requirement: 'FR-1', cites: ['app.py:12'] }],
}

let preMortems: PreMortem[]
let enabled: boolean
let posted: unknown[]

function respond(status: number, body: unknown) {
  return new Response(JSON.stringify(body), { status })
}

function show() {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(
    <QueryClientProvider client={client}>
      <SpecPreMortem path={PATH} now={new Date('2026-11-22T23:00:00Z')} flash={null} onCopyLink={() => undefined} />
    </QueryClientProvider>,
  )
}

beforeEach(() => {
  preMortems = []
  enabled = true
  posted = []
  useConfigStore.setState({ isConfigured: true, selectedProjectId: 'proj-1', hubUrl: 'http://hub', apiKey: 'k' })
  vi.stubGlobal(
    'fetch',
    vi.fn(async (url: string, options: RequestInit = {}) => {
      if (options.method === 'POST') {
        expect(url).toContain('/manager/jobs/pre-mortem/run')
        posted.push(JSON.parse(String(options.body)))
        return respond(202, { started: true })
      }
      if (url.includes('/manager/jobs/pre-mortem/pre-mortems')) {
        expect(url).toContain(`?path=${encodeURIComponent(PATH)}`)
        return respond(200, { pre_mortems: preMortems })
      }
      if (url.includes('/manager/jobs')) {
        const jobs = managerJobsRoute.jobs.map((job) => (job.key === 'pre-mortem' ? { ...job, enabled } : job))
        return respond(200, { jobs })
      }
      return respond(404, { detail: 'not here' })
    }),
  )
})

afterEach(() => {
  vi.unstubAllGlobals()
})

describe('the Pre-mortem section on a spec page (FR-11)', () => {
  it('shows the written findings and the last failure, and the button posts the path', async () => {
    preMortems = [failed, written]
    show()
    const newest = await screen.findByTestId('premortem-newest')
    expect(within(newest).getByTestId('premortem-finding')).toHaveTextContent('Under load the route took 900ms.')
    expect(within(newest).getByTestId('premortem-finding')).toHaveTextContent('FR-1')
    expect(newest).toHaveTextContent('The acceptance criteria were written')
    expect(screen.getByTestId('premortem-failed')).toHaveTextContent('the CLI is not installed')

    await userEvent.click(await screen.findByRole('button', { name: 'Run the requirements pass' }))
    await waitFor(() => expect(posted).toEqual([{ path: PATH, pass: 'requirements' }]))
  })

  it('shows each pass under its own heading and the run control offers both passes', async () => {
    const buildWritten: PreMortem = {
      ...written,
      id: 'evt-build',
      pass: 'build',
      findings: [{ story: 'The task edited a file no task named.', requirement: 'FR-2', cites: [] }],
    }
    preMortems = [buildWritten, written]
    show()
    const passes = await screen.findAllByTestId('premortem-pass')
    expect(passes.map((p) => p.getAttribute('data-pass'))).toEqual(['requirements', 'build'])
    expect(within(passes[0]).getByRole('heading', { name: /Requirements pass/ })).toBeInTheDocument()
    expect(within(passes[0]).getByTestId('premortem-finding')).toHaveTextContent('Under load the route took 900ms.')
    expect(within(passes[1]).getByRole('heading', { name: /Build pass/ })).toBeInTheDocument()
    expect(within(passes[1]).getByTestId('premortem-finding')).toHaveTextContent('The task edited a file no task named.')
    expect(within(passes[1]).queryByText('Under load the route took 900ms.')).toBeNull()

    await userEvent.click(screen.getByRole('button', { name: 'Run the build pass' }))
    await waitFor(() => expect(posted).toEqual([{ path: PATH, pass: 'build' }]))
  })

  it('counts findings across the passes without answers, and the lede reads once', async () => {
    const two: PreMortem = { ...written, id: 'evt-w2', findings: [written.findings[0], written.findings[0]] }
    const build: PreMortem = { ...written, id: 'evt-b', pass: 'build', findings: [written.findings[0]] }
    preMortems = [build, two]
    show()
    await screen.findAllByTestId('premortem-pass')
    expect(screen.getByText('3')).toBeInTheDocument()

    preMortems = [{ ...two, findings: two.findings.map((f) => ({ ...f, answer: null })) }]
    show()
    const lede = await screen.findByText(/only its Run button runs it again/)
    expect(lede.textContent).not.toMatch(/runs on its own once; Each/)
    expect(lede.textContent).toMatch(/Each pass runs on its own once; after that/)
  })

  it('shows the refusal of a build pass with no task files', async () => {
    const reason = "None of this document's tasks declares files, so a build pass has nothing to read."
    const base = globalThis.fetch as unknown as (url: string, options?: RequestInit) => Promise<Response>
    vi.stubGlobal('fetch', vi.fn(async (url: string, options: RequestInit = {}) =>
      options.method === 'POST' ? respond(409, { detail: { code: 'no_task_files', reason } }) : base(url, options)))
    show()
    await userEvent.click(await screen.findByRole('button', { name: 'Run the build pass' }))
    expect(await screen.findByTestId('premortem-refusal')).toHaveTextContent(reason)
  })

  it('withholds the button and says where to switch it on while the job is off', async () => {
    enabled = false
    show()
    expect(await screen.findByTestId('premortem-off')).toHaveTextContent('The Pre-mortem job is off in this project.')
    expect(screen.queryByRole('button', { name: 'Run the build pass' })).toBeNull()
  })
})

describe("a finding's failure kind on the page (specs-catch-missing-refresh-paths-and-under-specified-drives-before-the-build, FR-5)", () => {
  it('shows the kind a finding names, and none for a finding without one or from an older firing', async () => {
    const kinded: PreMortem = {
      ...written,
      id: 'evt-kinded',
      findings: [
        { story: 'The new argument was guessed.', requirement: 'FR-2', cites: [], kind: 3 },
        { story: 'Nothing in the checklist.', requirement: null, cites: [], kind: null },
      ],
    }
    // The older firing predates the kinds: its finding carries no `kind` at all.
    preMortems = [kinded, { ...written, id: 'evt-older', at: '2026-11-22T20:00:00+00:00' }]
    show()
    const newest = await screen.findByTestId('premortem-newest')
    const [named, none] = within(newest).getAllByTestId('premortem-finding')
    expect(within(named).getByTestId('premortem-kind')).toHaveTextContent('Kind 3 · New name not stated')
    expect(within(none).queryByTestId('premortem-kind')).toBeNull()

    await userEvent.click(within(screen.getByTestId('premortem-earlier')).getByRole('button'))
    const older = within(screen.getByTestId('premortem-earlier')).getByTestId('premortem-finding')
    expect(older).toHaveTextContent('Under load the route took 900ms.')
    expect(older).toHaveTextContent('FR-1')
    expect(within(older).queryByTestId('premortem-kind')).toBeNull()
  })
})
