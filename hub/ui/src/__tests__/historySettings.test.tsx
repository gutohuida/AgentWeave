/**
 * Project settings → History (`history-stays-bounded`, FR-12, FR-14, FR-10): each kind's figures,
 * a shortened window previewed before it is saved, and the delete dialog naming the archive.
 */
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import { cleanup, fireEvent, render, screen, waitFor } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { ReactNode } from 'react'
import { HistorySection } from '@/components/settings/sections/HistorySection'
import { DeleteProjectDialog } from '@/components/environment/DeleteProjectDialog'
import { useConfigStore } from '@/store/configStore'

vi.mock('@/api/projects', () => ({ useDeleteProject: () => ({ mutate: vi.fn(), reset: vi.fn(), isPending: false, error: null }) }))

const fetchMock = vi.fn()
const wrapper = ({ children }: { children: ReactNode }) => (
  <QueryClientProvider client={new QueryClient({ defaultOptions: { queries: { retry: false } } })}>{children}</QueryClientProvider>
)

const kind = (name: string, extra = {}) => ({
  kind: name, window_days: 30, window_days_default: 30, window_days_chosen: false,
  action: 'delete', action_default: 'delete', action_chosen: false,
  rows: 120, approx_mb: 2.5, oldest_at: '2026-10-20T10:00:00', measured_at: '2026-11-29T01:00:00',
  archive_state: 'unused', archive_stopped_reason: null, ...extra,
})
const settings = {
  kinds: [kind('traces', { action: 'archive', archive_state: 'active' }), kind('test_results'), kind('agent_output'), kind('event_log', { archive_state: 'stopped', archive_stopped_reason: 'disk is full' })],
  archive: { path: 'C:/hub/archive/proj-a.db', folder: 'C:/hub/archive', folder_default: true, exists: true, size_mb: 4.2, previous_path: null },
}
const puts = () => fetchMock.mock.calls.filter(([, init]) => (init as RequestInit | undefined)?.method === 'PUT').map(([url, init]) => [url, JSON.parse(String((init as RequestInit).body))])

beforeEach(() => {
  vi.stubGlobal('fetch', fetchMock)
  useConfigStore.setState({ apiKey: 'aw_live_test', hubUrl: 'http://hub.test', isConfigured: true, selectedProjectId: 'proj-a' })
  fetchMock.mockImplementation(async (url: string, init?: RequestInit) => {
    if (url.includes('/history/preview')) return { ok: true, status: 200, json: async () => ({ kind: 'traces', window_days: 5, rows: 42, approx_mb: 1.5, action: 'archive' }) }
    if (init?.method === 'PUT') return { ok: true, status: 200, json: async () => ({}) }
    return { ok: true, status: 200, json: async () => settings }
  })
})
afterEach(() => {
  cleanup()
  fetchMock.mockReset()
  vi.unstubAllGlobals()
})

describe('History settings', () => {
  it('shows rows, size, window, action and archive state for each of the four kinds', async () => {
    render(<HistorySection />, { wrapper })
    expect(await screen.findByText('Test results')).toBeInTheDocument()
    for (const name of ['Traces', 'Test results', 'Run output', 'Event log']) expect(screen.getByText(name)).toBeInTheDocument()
    expect(screen.getAllByText(/120 rows/).length).toBeGreaterThanOrEqual(4)
    expect(screen.getByText(/Archive stopped: disk is full/)).toBeInTheDocument()
    expect(screen.getByText(/C:\/hub\/archive\/proj-a\.db — 4\.2 MB/)).toBeInTheDocument()
  })

  it('previews a shorter window, saves nothing on cancel and confirm_removal on confirm', async () => {
    render(<HistorySection />, { wrapper })
    const input = await screen.findByLabelText(/Keep for/, { selector: '#history-window-traces' })
    fireEvent.change(input, { target: { value: '5' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    expect(await screen.findByTestId('history-preview-figures')).toHaveTextContent('42 rows')
    expect(screen.getByTestId('history-preview-figures')).toHaveTextContent('archived')
    fireEvent.click(screen.getByText('Cancel'))
    await waitFor(() => expect(screen.queryByTestId('history-preview-figures')).toBeNull())
    expect(puts()).toEqual([])

    const again = screen.getByLabelText(/Keep for/, { selector: '#history-window-traces' }) as HTMLInputElement
    expect(again.value).toBe('30')
    fireEvent.change(again, { target: { value: '5' } })
    fireEvent.keyDown(again, { key: 'Enter' })
    fireEvent.click(await screen.findByTestId('history-confirm'))
    await waitFor(() => expect(puts()).toHaveLength(1))
    expect(puts()[0]![1]).toEqual({ window_days: 5, confirm_removal: true })
  })

  it('saves a longer window without a preview', async () => {
    render(<HistorySection />, { wrapper })
    const input = await screen.findByLabelText(/Keep for/, { selector: '#history-window-traces' })
    fireEvent.change(input, { target: { value: '60' } })
    fireEvent.keyDown(input, { key: 'Enter' })
    await waitFor(() => expect(puts()).toHaveLength(1))
    expect(puts()[0]![1]).toEqual({ window_days: 60 })
    expect(screen.queryByTestId('history-preview-figures')).toBeNull()
  })
})

describe('DeleteProjectDialog archive line', () => {
  const project = { id: 'proj-a', name: 'Website', working_directory: 'C:/w', path_display: 'C:/w', directory_state: 'available', last_opened_at: null, last_seen_at: null, hop_budget: 12, turn_delivery_cap: 8, agent_budget: 4, token_budget: 1, allow_agent_jobs: false, agents: [] }
  it('names the archive path when there is one, and says nothing when there is not', () => {
    const { rerender } = render(<DeleteProjectDialog project={project} onClose={vi.fn()} onDeleted={vi.fn()} archivePath="C:/hub/archive/proj-a.db" />)
    expect(screen.getByTestId('delete-archive-line')).toHaveTextContent('C:/hub/archive/proj-a.db')
    rerender(<DeleteProjectDialog project={project} onClose={vi.fn()} onDeleted={vi.fn()} />)
    expect(screen.queryByTestId('delete-archive-line')).toBeNull()
  })
})
