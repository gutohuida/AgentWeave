import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { render, screen } from '@testing-library/react'
import { describe, expect, it, vi } from 'vitest'
import { BuildView } from '@/components/builds/BuildView'
import { NO_ADDRESS, type BuildRead, type BuildRunRead, type BuildTaskRead } from '@/components/builds/buildViewModel'

const NOW = new Date('2026-11-29T11:05:00Z')
const QUIET = { quiet_seconds: 3600, quiet_since: '2026-11-29T10:00:00Z', raised_at: '2026-11-29T11:00:00Z' }

function run(id: string, over: Partial<BuildRunRead> = {}): BuildRunRead {
  return {
    id, role: 'build', agent: 'Coder', model: 'gpt-6', conversation_id: `conv-${id}`,
    started_at: '2026-11-29T09:30:00Z', ended_at: null, status: 'running', cost_state: 'measured',
    cost_usd_micros: null, tokens: null, moves: [], mend: null, quiet: QUIET, ...over,
  }
}

function read(taskRuns: BuildRunRead[], buildRuns: BuildRunRead[]): BuildRead {
  const t: BuildTaskRead = {
    id: 't-1', ref: 'T-1', title: 'Task one', status: 'in_progress', declared: true, builder: 'Coder',
    checker: 'QA', last_change_at: '2026-11-29T10:00:00Z', needs_operator: null, requirements: [],
    runs: taskRuns, send_backs: [],
  }
  return {
    build: { id: 'b-1', document_id: 'd-1', document_title: 'A build', document_path: null, state: 'running', level: 'reviewed', created_at: '2026-11-29T09:00:00Z', stopped_at: null, stop_reason: null, needs_operator: null, attention_dismissed: false },
    tasks: [t], build_runs: buildRuns, as_of: '2026-11-29T11:05:00Z',
  }
}

function show(r: BuildRead) {
  return render(
    <QueryClientProvider client={new QueryClient()}>
      <BuildView read={r} status="ready" now={NOW} address={NO_ADDRESS} onAddressChange={vi.fn()} onRetry={vi.fn()} onOpenDocument={vi.fn()} onOpenConversation={vi.fn()} />
    </QueryClientProvider>,
  )
}

describe('build view quiet notice', () => {
  it('shows on a task row and on the build’s own runs, in words, for a running quiet turn', () => {
    show(read([run('r1')], [run('r2', { role: 'build' })]))
    const notices = screen.getAllByTestId('build-quiet')
    expect(notices).toHaveLength(2)
    for (const n of notices) {
      expect(n.textContent).toContain('Coder is quiet:')
      expect(n.textContent).toContain('1h 5m')
      expect(n.textContent).toContain('still running')
    }
  })

  it('is gone when the turn is no longer quiet', () => {
    show(read([run('r1', { quiet: null })], [run('r2', { quiet: null })]))
    expect(screen.queryByTestId('build-quiet')).toBeNull()
  })

  it('is gone when the run has ended, even if a stale quiet is still on it', () => {
    show(read([run('r1', { status: 'stopped', ended_at: '2026-11-29T11:01:00Z' })], [run('r2', { status: 'completed', ended_at: '2026-11-29T11:01:00Z' })]))
    expect(screen.queryByTestId('build-quiet')).toBeNull()
  })
})
