import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { quietOfRuns, quietWords } from '@/lib/quiet'
import { OverviewView } from '@/components/overview/OverviewView'

const SINCE = '2026-11-29T10:00:00Z'
const NOW = new Date('2026-11-29T11:05:00Z')
const run = (quiet: boolean) => ({
  run_id: 'run-1',
  conversation_id: null,
  task_id: null,
  started_at: SINCE,
  quiet: quiet
    ? { run_id: 'run-1', agent: 'Coder', task_id: null, build_id: null, quiet_seconds: 3600, quiet_since: SINCE, raised_at: SINCE }
    : null,
})

describe('quiet notice', () => {
  it('says how long the turn has been quiet, and that it is still running', () => {
    expect(quietWords({ quiet_since: SINCE }, NOW)).toContain('1h 5m')
    expect(quietWords({ quiet_since: SINCE }, NOW)).toContain('still running')
  })

  it('is absent while no running turn is quiet, and gone once the notice is cleared', () => {
    expect(quietOfRuns([run(false)], NOW)).toBeUndefined()
    expect(quietOfRuns(undefined, NOW)).toBeUndefined()
    expect(quietOfRuns([run(true)], NOW)?.text).toContain('Nothing from the harness')
  })

  it('shows on the agent card with the word Quiet, not colour alone', () => {
    const base = { name: 'Coder', state: 'running' as const, doing: 'Working', usd: null, onOpen: () => {} }
    const view = (quiet?: { text: string }) => (
      <OverviewView needs={[]} running={[]} finished={[]} agents={[{ ...base, quiet }]} spend={{ usd: 0, tokens: 0, period: 'so far' }} onOpenLedger={() => {}} now={NOW} />
    )
    const { rerender } = render(view({ text: 'Nothing from the harness for 1h 5m.' }))
    expect(screen.getByTestId('agent-quiet-Coder').textContent).toContain('Quiet:')
    rerender(view(undefined))
    expect(screen.queryByTestId('agent-quiet-Coder')).toBeNull()
  })
})
