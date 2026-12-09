// mock state: every value in this file is hand-written for the UI polish mock
// (spec/changes/ui-polish-pr-checks-profile-status-spec-panel-loading-new-thread-defaults-build-count).
// No recorded fixture has a pull request with CI checks, or profiles in each of these states.
import type { AgentSummary } from '@/api/agents'
import type { BuildPullRequest, CiRead } from '@/api/pullRequests'
import type { ProfileState } from '@/components/overview/ProfileStatus'
import { MOCK_NOW } from './fixtures'

const ago = (minutes: number) => new Date(MOCK_NOW.getTime() - minutes * 60_000).toISOString()
const run = (id: number) => `https://github.com/gutohuida/AgentWeave/actions/runs/1204${id}/job/3381${id}`

/** Mixed states: two failed (one this pull request's doing, one failing on main too), two
 *  pending (one GitHub gave no link for), three passed, in the order GitHub listed them. */
export const CI_MIXED: CiRead = {
  state: 'failed',
  head_sha: '4f2c9a1e7b3d5a60c1e8f9b2a7d4c3e1f0a9b8c7',
  last_asked_at: ago(4),
  error: null,
  checks: [
    { name: 'cli-tests (3.11)', state: 'passed', url: run(1) },
    { name: 'hub-tests', state: 'failed', url: run(2), main_result: 'passed' },
    { name: 'ui-lint', state: 'pending', url: run(3) },
    { name: 'lint-and-types', state: 'failed', url: run(4), main_result: 'failed' },
    { name: 'docs-build', state: 'pending', url: null },
    { name: 'hub-image', state: 'passed', url: run(6) },
    { name: 'ui-build', state: 'passed', url: run(7) },
  ],
}

export const CI_PASSED: CiRead = {
  state: 'passed',
  head_sha: '9a1b2c3d4e5f60718293a4b5c6d7e8f9a0b1c2d3',
  last_asked_at: ago(1),
  error: null,
  checks: CI_MIXED.checks.map((c) => ({ name: c.name, url: c.url, state: 'passed' as const })),
}

export const CI_ASK_FAILED: CiRead = {
  state: 'pending',
  head_sha: '4f2c9a1e7b3d5a60c1e8f9b2a7d4c3e1f0a9b8c7',
  last_asked_at: ago(26),
  error: 'API rate limit exceeded for installation ID 51234789.',
  checks: CI_MIXED.checks.slice(0, 3).map((c) => ({ ...c, state: 'pending' as const, main_result: undefined })),
}

export const PULL_REQUEST: BuildPullRequest = {
  number: 412,
  url: 'https://github.com/gutohuida/AgentWeave/pull/412',
  state: 'ready',
  last_asked_at: ago(4),
  error: null,
  ci: CI_MIXED,
}

/** Six profiles, one per state the Overview shows, and a long "doing" line. */
export interface PolishProfile {
  agent: AgentSummary
  state: ProfileState
  doing: string
  usd: number | null
  /** The Hub's queue read for it: QA is held by the hop budget. */
  queueReason: string | null
  /** Its runner cannot launch, and why. */
  cannotRun?: string
}

const agent = (name: string, color: number, extra: Partial<AgentSummary>): AgentSummary => ({
  name,
  status: 'idle',
  message_count: 0,
  active_task_count: 0,
  color_index: color,
  runner_id: 'runner-claude',
  charter_id: 'charter-default',
  can_accept_evidence: false,
  can_read_checkpoints: false,
  can_recall: false,
  ...extra,
} as AgentSummary)

export const PROFILES: PolishProfile[] = [
  {
    agent: agent('Architect', 1, { status: 'running', can_accept_evidence: true, can_read_checkpoints: true, can_recall: true }),
    state: 'running',
    doing: 'Working on “UI polish: PR checks, profile status, spec panel loading, new thread defaults and the build count in the left panel”',
    usd: 41.27,
    queueReason: null,
  },
  {
    agent: agent('QA', 2, { status: 'idle', can_accept_evidence: true }),
    state: 'waiting',
    doing: 'Waiting for your answer',
    usd: 12.08,
    queueReason: 'hop budget exhausted',
  },
  {
    agent: agent('mender', 3, { status: 'stalled', charter_id: null }),
    state: 'stalled',
    doing: 'Stalled: its turn stopped making progress 9 minutes ago',
    usd: 3.4,
    queueReason: null,
  },
  {
    agent: agent('Codex', 4, { status: 'idle' }),
    state: 'error',
    doing: 'Its last turn failed 12 minutes ago: the runner exited with code 1',
    usd: null,
    queueReason: null,
    cannotRun: 'codex is not on PATH for the Hub process',
  },
  {
    agent: agent('Developer', 0, { status: 'idle', can_read_checkpoints: true }),
    state: 'idle',
    doing: 'Last active 3 hours ago',
    usd: 28.9,
    queueReason: null,
  },
  {
    agent: agent('Kimi', 5, { status: 'idle', runner_id: null, runner: 'native' }),
    state: 'no-runner',
    doing: 'No runner yet, so it cannot start a turn',
    usd: 0,
    queueReason: null,
  },
]
