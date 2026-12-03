import { describe, expect, it, beforeEach } from 'vitest'
import { act, fireEvent, render, screen } from '@testing-library/react'
import { ContextUsageIndicator } from '@/components/context/ContextUsageIndicator'
import { UsageWindowsPanel } from '@/components/accounting/UsageWindowsPanel'
import { useUsagePanelDismissal } from '@/api/usageWindows'
import {
  USAGE_PANEL_DISMISSED_KEY,
  type UsageWindowsReading,
} from '@/components/accounting/usageWindows'
import { ConversationBar } from '@/components/conversation/ConversationBar'
import type { AgentSummary } from '@/api/agents'
import type { AgentConversation } from '@/api/agentChat'

const reading = (observed: string, five: number, seven: number, fiveReset = '2099-01-01T00:00:00Z'): UsageWindowsReading => ({
  observed_at: observed,
  source_project_id: 'p1',
  five_hour: { utilization: five, resets_at: fiveReset },
  seven_day: { utilization: seven, resets_at: '2099-01-02T00:00:00Z' },
})
const context = { status: 'ok', context_tokens: 100, limit_tokens: 1000, percent: 10 }

describe('usage windows on the context gauge', () => {
  it('shows both bars with percentages for a subscription conversation', () => {
    render(<ContextUsageIndicator value={context} usageWindows={reading('t1', 0.03, 0.47)} now={new Date('2026-01-01T00:00:00Z')} />)
    const bars = screen.getByTestId('usage-windows')
    expect(bars.textContent).toContain('3%')
    expect(bars.textContent).toContain('47%')
  })

  it('shows none when the caller passes none (Codex, API key)', () => {
    render(<ContextUsageIndicator value={context} />)
    expect(screen.queryByTestId('usage-windows')).toBeNull()
  })

  it('ConversationBar passes bars only for subscription or overage billing', () => {
    const agent = { name: 'a', status: 'idle' } as AgentSummary
    const make = (billing: AgentConversation['claude_billing']) =>
      ({ id: 'c', claude_billing: billing, context_usage: context }) as unknown as AgentConversation
    const props = {
      agent, title: 't', isRunning: false, elapsedSeconds: null, diagnosticsHidden: false,
      onToggleDiagnostics: () => {}, onFoldAll: () => {},
      usageWindows: reading('t1', 0.03, 0.47), now: new Date('2026-01-01T00:00:00Z'),
    }
    const a = render(<ConversationBar {...props} conversation={make('api_key')} />)
    expect(screen.queryByTestId('usage-windows')).toBeNull()
    a.unmount()
    const b = render(<ConversationBar {...props} conversation={make('subscription')} />)
    expect(screen.queryByTestId('usage-windows')).not.toBeNull()
    b.unmount()
    render(<ConversationBar {...props} conversation={make('overage')} />)
    expect(screen.queryByTestId('usage-windows')).not.toBeNull()
  })
})

describe('the Overview panel lifecycle', () => {
  beforeEach(() => window.localStorage.clear())

  function Host({ r, now }: { r: UsageWindowsReading | null; now: Date }) {
    const { closed, close } = useUsagePanelDismissal(r)
    return r && !closed ? <UsageWindowsPanel reading={r} now={now} onClose={close} /> : <span data-testid="hidden" />
  }
  const now = new Date('2026-01-01T00:00:00Z')

  it('absent, shown, closed, absent, shown again on a newer reading, without a reload', () => {
    const view = render(<Host r={null} now={now} />)
    expect(screen.queryByTestId('usage-windows-panel')).toBeNull()
    view.rerender(<Host r={reading('t1', 0.1, 0.2)} now={now} />)
    expect(screen.getByTestId('usage-windows-panel')).toBeTruthy()
    fireEvent.click(screen.getByLabelText('Close Claude usage'))
    expect(screen.queryByTestId('usage-windows-panel')).toBeNull()
    expect(window.localStorage.getItem(USAGE_PANEL_DISMISSED_KEY)).toBe('t1')
    view.rerender(<Host r={reading('t1', 0.1, 0.2)} now={now} />)
    expect(screen.queryByTestId('usage-windows-panel')).toBeNull()
    view.rerender(<Host r={reading('t2', 0.1, 0.2)} now={now} />)
    expect(screen.getByTestId('usage-windows-panel')).toBeTruthy()
  })

  it('reads 0% for a window whose reset has passed and keeps the other', () => {
    const r = reading('t1', 0.8, 0.5, '2026-01-01T15:00:00Z')
    const view = render(<Host r={r} now={new Date('2026-01-01T14:55:00Z')} />)
    expect(screen.getByTestId('usage-windows').textContent).toContain('80%')
    act(() => view.rerender(<Host r={r} now={new Date('2026-01-01T15:05:00Z')} />))
    const text = screen.getByTestId('usage-windows').textContent ?? ''
    expect(text).toContain('0%')
    expect(text).not.toContain('80%')
    expect(text).toContain('50%')
  })
})
