/**
 * PR landing in the app (`a-build-lands-as-one-pull-request`, FR-1, FR-11, FR-13): the Build dialog
 * offers 'A pull request' only where the project has it on; the build card and a task show the PR's
 * link, state, last-asked time and GitHub's error; 'main is behind GitHub' offers Update and says
 * why when it cannot.
 */
import { cleanup, render, screen, waitFor } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { BuildPlanDialog } from '@/components/spec/BuildPlanDialog'
import { MainSyncNotice, PullRequestLine } from '@/components/spec/PullRequestLine'
import { useConfigStore } from '@/store/configStore'
import { BuildView } from '@/components/builds/BuildView'
import { NO_ADDRESS, type BuildRead } from '@/components/builds/buildViewModel'

const posts: string[] = []
let main: Record<string, unknown> | null = null

vi.mock('@/api/client', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/client')>()
  return {
    ...actual,
    getJson: vi.fn(async () => ({ sync: main })),
    postJson: vi.fn(async (path: string) => {
      posts.push(path)
      if (path.endsWith('/main/sync')) return { sync: { ...main, state: 'behind', reason: 'main is checked out with uncommitted changes' } }
      return { pull_request: null, main }
    }),
  }
})

beforeEach(() => {
  posts.length = 0
  main = null
  useConfigStore.setState({
    apiKey: 'aw_live_TESTKEY',
    hubUrl: 'http://hub.test',
    selectedProjectId: 'proj-test',
    isConfigured: true,
    bootstrapState: 'ready',
  })
})
afterEach(cleanup)

function wrap(node: React.ReactNode) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  return render(<QueryClientProvider client={client}>{node}</QueryClientProvider>)
}

function dialog(pullRequestLanding: boolean) {
  return (
    <BuildPlanDialog
      open
      onOpenChange={() => {}}
      title="Demo"
      approve={false}
      recommended={undefined}
      tasks={[]}
      agents={[]}
      now={new Date('2026-11-07T00:00:00Z')}
      pullRequestLanding={pullRequestLanding}
      onConfirm={() => {}}
    />
  )
}

describe('the Build dialog', () => {
  it('offers only main and nowhere where PR landing is off', () => {
    wrap(dialog(false))
    expect(screen.queryByText('A pull request')).toBeNull()
    expect(screen.getByText('The main branch')).toBeTruthy()
    expect(screen.getByText('Nowhere')).toBeTruthy()
  })

  it('offers a pull request where it is on', () => {
    wrap(dialog(true))
    expect(screen.getByText('A pull request')).toBeTruthy()
  })
})

describe('the pull request line', () => {
  it('shows link, state and last-asked time, and checks now', async () => {
    wrap(
      <PullRequestLine
        buildId="build-1"
        pullRequest={{ number: 7, url: 'https://github.com/o/r/pull/7', state: 'draft', last_asked_at: '2026-11-07T00:00:00Z', error: null }}
      />,
    )
    expect(screen.getByTestId('build-pull-request-link').getAttribute('href')).toBe('https://github.com/o/r/pull/7')
    expect(screen.getByTestId('build-pull-request-state').textContent).toBe('Draft')
    expect(screen.getByTestId('build-pull-request-asked').textContent).toMatch(/asked GitHub/)
    expect(screen.queryByTestId('build-pull-request-error')).toBeNull()
    await userEvent.click(screen.getByTestId('build-pull-request-check'))
    await waitFor(() => expect(posts[0]).toContain('/builds/build-1/pull-request/check?wait=true'))
  })

  it("shows GitHub's error, and no check button on a task", () => {
    wrap(
      <PullRequestLine
        pullRequest={{ number: 7, url: 'https://github.com/o/r/pull/7', state: 'draft', last_asked_at: null, error: 'remote: protected branch' }}
      />,
    )
    expect(screen.getByTestId('build-pull-request-error').textContent).toContain('remote: protected branch')
    expect(screen.queryByTestId('build-pull-request-check')).toBeNull()
  })
})

describe('CI on the build card (the-pr-s-ci-is-the-full-check, FR-9)', () => {
  const pr = {
    number: 7,
    url: 'https://github.com/o/r/pull/7',
    state: 'draft' as const,
    last_asked_at: '2026-11-07T00:00:00Z',
    error: null,
    ci: {
      state: 'pending' as const,
      head_sha: 'abcdef1234567',
      last_asked_at: '2026-11-07T00:01:00Z',
      error: null,
      checks: [
        { name: 'unit', state: 'pending' as const, url: 'https://github.com/o/r/runs/1' },
        { name: 'lint', state: 'pending' as const, url: 'https://github.com/o/r/runs/2' },
      ],
    },
  }

  it('lists each counted check as pending with its link, and the last ask', () => {
    wrap(<PullRequestLine buildId="build-1" pullRequest={pr} />)
    expect(screen.getByTestId('build-ci-state').textContent).toBe('Checks running')
    const items = screen.getAllByTestId('build-ci-check')
    expect(items.map((li) => li.textContent)).toEqual(['Pendingunit', 'Pendinglint'])
    expect(items[0].querySelector('a')?.getAttribute('href')).toBe('https://github.com/o/r/runs/1')
    expect(screen.getByTestId('build-ci-asked').textContent).toMatch(/asked GitHub/)
  })

  it("shows a failed ask with GitHub's error and a check failing on main too", () => {
    wrap(
      <PullRequestLine
        buildId="build-1"
        pullRequest={{
          ...pr,
          ci: {
            ...pr.ci,
            state: 'failing_on_main',
            error: 'HTTP 502',
            checks: [{ name: 'unit', state: 'failed', url: null, main_result: 'failed' }],
          },
        }}
      />,
    )
    expect(screen.getByTestId('build-ci-state').textContent).toBe('Failing on main too')
    expect(screen.getByTestId('build-ci-check').textContent).toContain('Fails on main too')
    expect(screen.getByTestId('build-ci-error').textContent).toContain('HTTP 502')
  })

  it('shows nothing where CI was never read', () => {
    wrap(<PullRequestLine buildId="build-1" pullRequest={{ ...pr, ci: null }} />)
    expect(screen.queryByTestId('build-ci')).toBeNull()
  })
})

const base = {
  branch: 'master',
  remote: 'origin',
  local: 'a1',
  remote_tip: 'b2',
  local_only: 0,
  remote_only: 0,
  reason: null,
  conflicting_files: [],
  last_synced_at: null,
}

describe('main against the remote', () => {
  it('is silent while main is equal', async () => {
    main = { ...base, state: 'equal' }
    wrap(<MainSyncNotice />)
    await new Promise((r) => setTimeout(r, 20))
    expect(screen.queryByTestId('main-sync')).toBeNull()
  })

  it('says main is split, with the commits each side lacks and the reason', async () => {
    main = {
      ...base,
      state: 'split',
      local_only: 2,
      remote_only: 1,
      reason: 'the two mains conflict',
      conflicting_files: ['a.txt'],
    }
    wrap(<MainSyncNotice />)
    const notice = await screen.findByTestId('main-sync')
    expect(notice.textContent).toContain('master is split from origin')
    expect(notice.textContent).toContain('2 commits here that origin lacks')
    expect(notice.textContent).toContain('1 commit on origin that this main lacks')
    expect(notice.textContent).toContain('the two mains conflict')
    expect(notice.textContent).toContain('a.txt')
  })

  it('shows no commit counts for a remote it cannot reach, and Sync now posts', async () => {
    main = { ...base, state: 'unreachable', reason: 'could not resolve host' }
    wrap(<MainSyncNotice />)
    const notice = await screen.findByTestId('main-sync')
    expect(notice.textContent).toContain('cannot reach origin')
    expect(screen.queryByTestId('main-sync-counts')).toBeNull()
    await userEvent.click(screen.getByTestId('main-sync-now'))
    await waitFor(() => expect(posts[0]).toContain('/main/sync'))
  })
})

describe('the build view of a pull-request build', () => {
  // Opening the build from the side panel asks GitHub, as the spec page's build strip does (FR-9):
  // before, only the spec page asked, so a PR merged after its CI concluded stayed "draft".
  const header = {
    id: 'build-1',
    document_id: 'doc-1',
    document_title: 'A build',
    document_path: null,
    state: 'running' as const,
    level: 'reviewed',
    created_at: '2026-11-17T08:00:00Z',
    stopped_at: null,
    stop_reason: null,
    needs_operator: null,
    attention_dismissed: false,
  }
  const pullRequest = { number: 24, url: 'https://github.com/o/r/pull/24', state: 'draft' as const, last_asked_at: '2026-12-01T16:14:49Z', error: null }

  function view(build: BuildRead['build']) {
    const read: BuildRead = { build, tasks: [], build_runs: [], as_of: '2026-12-01T17:00:00Z' }
    return wrap(
      <BuildView read={read} status="ready" now={new Date('2026-12-01T17:00:00Z')} address={NO_ADDRESS} onAddressChange={() => {}} onRetry={() => {}} onOpenDocument={() => {}} onOpenConversation={() => {}} />,
    )
  }

  it('asks GitHub in the background on open and shows the PR with check now', async () => {
    view({ ...header, landing: 'pull_request', pull_request: pullRequest })
    await waitFor(() => expect(posts).toContain('/api/v1/projects/proj-test/project/builds/build-1/pull-request/check?wait=false'))
    expect(screen.getByTestId('build-pull-request-state').textContent).toBe('Draft')
    expect(screen.getByTestId('build-pull-request-link').textContent).toBe('Pull request #24')
    await userEvent.click(screen.getByTestId('build-pull-request-check'))
    await waitFor(() => expect(posts).toContain('/api/v1/projects/proj-test/project/builds/build-1/pull-request/check?wait=true'))
  })

  it('asks nothing and shows no PR for a build landing on main', async () => {
    view({ ...header, landing: 'main', pull_request: null })
    await screen.findByTestId('build-view')
    expect(posts.filter((path) => path.includes('/pull-request/check'))).toEqual([])
    expect(screen.queryByTestId('build-pull-request')).toBeNull()
  })

  it('asks nothing about a finished build, and still shows its PR', async () => {
    view({ ...header, state: 'finished', landing: 'pull_request', pull_request: { ...pullRequest, state: 'merged' } })
    await screen.findByTestId('build-view')
    expect(posts.filter((path) => path.endsWith('wait=false'))).toEqual([])
    expect(screen.getByTestId('build-pull-request-state').textContent).toBe('Merged')
  })
})
