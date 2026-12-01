import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { fireEvent, render, screen } from '@testing-library/react'
import type { ReactNode } from 'react'
import { describe, expect, it, vi } from 'vitest'
import { AgentCopilotGroup } from '@/components/agents/settings/AgentSettingsPages'
import { ComposerModelControls } from '@/components/agents/ComposerModelControls'
import type { AgentSummary } from '@/api/agents'
import type { ModelCatalogResponse } from '@/api/modelCatalog'

// `copilot-runs-through-its-sdk-with-a-context-window-you-choose`, D3/D4 (FR-4, FR-5): the profile's
// default window and the conversation's window, offered on an SDK runner only.

const CATALOG: ModelCatalogResponse = {
  providers: [
    {
      provider: 'copilot',
      label: 'GitHub Copilot',
      models: [{ id: 'auto', label: 'Auto', aliases: [], context_window: null, default: true }],
      controls: [
        {
          id: 'context_tier',
          label: 'Context window',
          kind: 'enum',
          values: [
            { id: 'default', label: 'Standard' },
            { id: 'long_context', label: 'Long' },
          ],
          default: 'long_context',
          apply: { style: 'none', template: '' },
        },
      ],
    },
  ],
}

vi.mock('@/api/modelCatalog', async (importOriginal) => {
  const actual = await importOriginal<typeof import('@/api/modelCatalog')>()
  return { ...actual, useModelCatalog: () => ({ data: CATALOG }) }
})

function wrapper({ children }: { children: ReactNode }) {
  return <QueryClientProvider client={new QueryClient()}>{children}</QueryClientProvider>
}

const agent = (config?: AgentSummary['config']): AgentSummary => ({
  name: 'cp',
  status: 'idle',
  message_count: 0,
  active_task_count: 0,
  lifecycle: 'open',
  config,
})

describe('the profile default window', () => {
  const group = (transport: 'acp' | 'sdk', config?: AgentSummary['config'], onContextWindow = vi.fn()) =>
    render(
      <AgentCopilotGroup
        agent={agent(config)}
        transport={transport}
        onReviewAgents={vi.fn()}
        onGithubMcp={vi.fn()}
        onContextWindow={onContextWindow}
      />,
    )

  it('shows Long as the default of a profile that never set one, on an SDK runner', () => {
    group('sdk')
    expect(screen.getByRole('radio', { name: 'Long' })).toHaveAttribute('aria-checked', 'true')
    expect(screen.getByRole('radio', { name: 'Standard' })).toHaveAttribute('aria-checked', 'false')
  })

  it('saves Standard when the operator chooses it', () => {
    const onContextWindow = vi.fn()
    group('sdk', undefined, onContextWindow)
    fireEvent.click(screen.getByRole('radio', { name: 'Standard' }))
    expect(onContextWindow).toHaveBeenCalledWith('default', expect.any(String))
  })

  it('shows the stored Standard window', () => {
    group('sdk', { copilot_context_window: 'default' })
    expect(screen.getByRole('radio', { name: 'Standard' })).toHaveAttribute('aria-checked', 'true')
  })

  it('is not offered on an ACP runner', () => {
    group('acp')
    expect(screen.queryByText('Default context window')).not.toBeInTheDocument()
  })
})

describe('the conversation window', () => {
  const controls = (props: {
    runnerTransport: 'acp' | 'sdk'
    profileContextWindow?: 'default' | 'long_context'
    effectiveControls?: Record<string, string>
    onChangeControl?: (id: string, value: string) => void
  }) =>
    render(
      <ComposerModelControls
        runner="copilot"
        runnerTransport={props.runnerTransport}
        profileContextWindow={props.profileContextWindow}
        effectiveModel={null}
        effectiveControls={props.effectiveControls ?? {}}
        onChangeModel={vi.fn()}
        onChangeControl={props.onChangeControl ?? vi.fn()}
      />,
      { wrapper },
    )

  it('offers the window on an SDK runner, showing the profile default before any change', () => {
    controls({ runnerTransport: 'sdk' })
    expect(screen.getByTitle(/^Context window:/)).toHaveTextContent('Long')
  })

  it('shows the profile default when that is Standard', () => {
    controls({ runnerTransport: 'sdk', profileContextWindow: 'default' })
    expect(screen.getByTitle(/^Context window:/)).toHaveTextContent('Standard')
  })

  it("shows the conversation's own choice over the profile's", () => {
    controls({ runnerTransport: 'sdk', effectiveControls: { context_tier: 'default' } })
    expect(screen.getByTitle(/^Context window:/)).toHaveTextContent('Standard')
  })

  it('sends the chosen window', () => {
    const onChangeControl = vi.fn()
    controls({ runnerTransport: 'sdk', onChangeControl })
    fireEvent.click(screen.getByTitle(/^Context window:/))
    fireEvent.click(screen.getByRole('option', { name: 'Standard' }))
    expect(onChangeControl).toHaveBeenCalledWith('context_tier', 'default')
  })

  it('offers no window on an ACP runner', () => {
    controls({ runnerTransport: 'acp' })
    expect(screen.queryByTitle(/^Context window:/)).not.toBeInTheDocument()
  })
})
