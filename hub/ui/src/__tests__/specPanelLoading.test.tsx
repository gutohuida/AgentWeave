import { describe, it, expect, vi, beforeEach, afterEach } from 'vitest'
import { render, screen, cleanup, fireEvent } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { useConfigStore } from '@/store/configStore'
import { SpecPanelContainer } from '@/components/spec/page/SpecPanelContainer'

/* Spec `ui-polish-pr-checks-…`, FR-5, criterion ac-spec-panel-loading: the spec list has loaded (with
 * index issues) and the facts reads have answered, but the document read is held pending. The panel
 * shows the close control, the LoadingThread and a document-shaped skeleton, and none of the facts. */

vi.mock('@/hooks/useSSE', () => ({
  useSSEConnectionState: () => 'open',
  useSSE: () => {},
  onSseReconnect: () => () => {},
  getBufferedEvents: () => [],
  cancelReconnect: () => {},
  __resetSSEStateForTest: () => {},
}))

const PATH = 'spec/changes/demo/spec.json'
const PROJECT = 'proj-test'

beforeEach(() => {
  cleanup()
  useConfigStore.setState({ apiKey: 'aw_live_TESTKEY', hubUrl: 'http://hub.test', selectedProjectId: PROJECT, isConfigured: true, bootstrapState: 'ready', mode: 'light' })
  // Every read the panel makes that is not seeded below never answers: the document read is pending.
  vi.stubGlobal('fetch', vi.fn(() => new Promise<Response>(() => undefined)))
})
afterEach(() => vi.unstubAllGlobals())

describe('the spec side panel while its document loads', () => {
  it('shows the thread and a skeleton, and no facts, until the read resolves', () => {
    const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false, staleTime: Infinity } } })
    queryClient.setQueryData(['project', PROJECT, 'specs'], {
      specs: [],
      home: null,
      manifest: null,
      missing: [],
      diagnostics: [{ code: 'index_stale', message: 'The index lists a document that moved.' }],
    })
    queryClient.setQueryData(['project', PROJECT, 'tasks', { spec_document_id: 'spdoc-demo' }], [])
    queryClient.setQueryData(['project', PROJECT, 'specDrift', PATH], { drift: [], unwatched: [] })
    queryClient.setQueryData(['project', PROJECT, 'vault', 'warnings', PATH], { warnings: [], checked: false })
    const onClose = vi.fn()
    const { container } = render(
      <QueryClientProvider client={queryClient}>
        <SpecPanelContainer path={PATH} onOpenDocument={vi.fn()} onClose={onClose} />
      </QueryClientProvider>,
    )
    expect(screen.getByRole('status', { name: /Loading specification document/ })).toBeInTheDocument()
    expect(container.querySelector('.aw-spl-skeleton')).toBeTruthy()
    expect(container.querySelectorAll('.aw-spl-req').length).toBeGreaterThan(0)
    expect(screen.queryByText(/Task ids/i)).toBeNull()
    expect(screen.queryByText(/drift/i)).toBeNull()
    expect(screen.queryByText(/vault/i)).toBeNull()
    expect(screen.queryByText(/index/i)).toBeNull()
    fireEvent.click(screen.getByTestId('spec-document-close'))
    expect(onClose).toHaveBeenCalled()
  })
})
