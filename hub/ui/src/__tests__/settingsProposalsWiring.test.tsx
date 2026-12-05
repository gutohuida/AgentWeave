import * as React from 'react'
import { act, cleanup, fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, beforeEach, describe, expect, it, vi } from 'vitest'
import type { AgentSummary } from '@/api/agents'
import type { TimelineEntry } from '@/api/agentChat'
import { useOpenSettingsProposalCount, type SettingsProposal, type SettingsProposalEntry } from '@/api/settingsProposals'
import { AgentTimeline } from '@/components/agents/AgentTimeline'
import { TopBar } from '@/components/layout/TopBar'
import {
  ConversationSettingsProposal,
  LiveSettingsProposal,
  OverviewSettingsProposals,
} from '@/components/settings-proposals/LiveSettingsProposal'
import { splitProposalEntries } from '@/components/settings-proposals/settingsProposalModel'
import { __resetSSEStateForTest, useSSE } from '@/hooks/useSSE'
import { useConfigStore } from '@/store/configStore'

/** The settings-proposal object wired into the app
 *  (`agents-propose-settings-changes-the-operator-edits-and-applies`, task `ui`): the card in its
 *  conversation (FR-5), its rows (FR-6, FR-7), editing and removing (FR-15), Overview's list and the
 *  two views kept in step (FR-14, D6), and the top bar's badge (FR-16, D8). The Hub is a fetch
 *  stand-in answering the D4 routes in their shapes; the conversation's entries are in the order the
 *  chat route returns them (oldest first, `agent_chat.py` `get_chat_history`, pinned by
 *  `test_settings_proposals_in_conversation.py`). */

vi.mock('@/components/common/Icon', () => ({
  Icon: ({ name }: { name: string }) => <span data-testid="icon" data-name={name} />,
}))

const PID = 'proj-test'
const BASE = `http://hub.test/api/v1/projects/${PID}/settings-proposals`
const T = (minute: number) => `2026-12-04T10:${String(minute).padStart(2, '0')}:00Z`

function row(setting: string, label: string, group: string, extra: Partial<SettingsProposalEntry>): SettingsProposalEntry {
  return {
    setting,
    label,
    group,
    value_type: 'number',
    options: null,
    nullable: false,
    purpose: '',
    value_at_proposal: null,
    proposed_value: null,
    current_value: null,
    changed_since_proposal: false,
    applied: false,
    applied_value: null,
    ...extra,
  }
}

const TIMEOUT = row('project.checks.ui-lint.timeout_seconds', 'Timeout (seconds)', 'Checks ▸ ui-lint', {
  purpose: 'It timed out six times under load this week.',
  value_at_proposal: 120,
  proposed_value: 300,
  current_value: 120,
})
const GENERATED = row('project.generated_files', 'Generated files', 'Project ▸ Landing', {
  value_type: 'list',
  nullable: true,
  purpose: 'The bundle conflicts on every landing.',
  proposed_value: ['dist/**'],
})

function proposal(id: string, extra: Partial<SettingsProposal> = {}): SettingsProposal {
  return {
    id,
    source: 'agent',
    from_agent: 'Developer',
    run_id: 'run-1',
    conversation_id: 'conv-1',
    summary: 'Give the lint check room',
    status: 'open',
    created_at: T(2),
    decided_by: null,
    decided_at: null,
    entries: [TIMEOUT, GENERATED],
    ...extra,
  }
}

// ── The Hub: the D4 routes over an in-memory list. ──

let server: SettingsProposal[] = []
let applied: Array<{ id: string; body: unknown }> = []
let stream: ReadableStreamDefaultController<Uint8Array> | null = null

function json(body: unknown, status = 200) {
  return new Response(JSON.stringify(body), { status, headers: { 'Content-Type': 'application/json' } })
}

function decide(id: string, status: 'applied' | 'discarded', entries?: Array<{ setting: string; value: unknown }>) {
  const found = server.find((p) => p.id === id)!
  if (found.status !== 'open') return json({ detail: { code: 'proposal_not_open', proposal: found } }, 409)
  const saved = new Map((entries ?? []).map((e) => [e.setting, e.value]))
  const next: SettingsProposal = {
    ...found,
    status,
    decided_by: 'operator',
    decided_at: T(30),
    entries: found.entries.map((e) =>
      saved.has(e.setting) ? { ...e, applied: true, applied_value: saved.get(e.setting) as never, current_value: saved.get(e.setting) as never } : e,
    ),
  }
  server = server.map((p) => (p.id === id ? next : p))
  return json(next)
}

async function hub(input: RequestInfo | URL, init?: RequestInit): Promise<Response> {
  const url = String(input)
  if (url.endsWith('/api/v1/events')) {
    return new Response(new ReadableStream<Uint8Array>({ start: (c) => void (stream = c) }), {
      status: 200,
      headers: { 'Content-Type': 'text/event-stream' },
    })
  }
  if (url === `${BASE}?status=all`) return json({ proposals: server })
  const action = url.match(/settings-proposals\/([^/]+)\/(apply|discard)$/)
  if (action && init?.method === 'POST') {
    const [, id, verb] = action
    if (verb === 'discard') return decide(id!, 'discarded')
    const body = JSON.parse(String(init.body)) as { entries: Array<{ setting: string; value: unknown }> }
    applied.push({ id: id!, body })
    return decide(id!, 'applied', body.entries)
  }
  return json([])
}

function emit(type: string, data: Record<string, unknown>) {
  stream!.enqueue(new TextEncoder().encode(`event: ${type}\ndata: ${JSON.stringify({ project_id: PID, ...data })}\n\n`))
}

const client = () => new QueryClient({ defaultOptions: { queries: { retry: false } } })
function View({ queryClient, children }: { queryClient: QueryClient; children: React.ReactNode }) {
  return <QueryClientProvider client={queryClient}>{children}</QueryClientProvider>
}
function Stream() {
  useSSE()
  return null
}

beforeEach(() => {
  __resetSSEStateForTest()
  server = []
  applied = []
  stream = null
  vi.stubGlobal('fetch', vi.fn(hub))
  useConfigStore.setState({ apiKey: 'aw_live_TESTKEY', hubUrl: 'http://hub.test', selectedProjectId: PID, isConfigured: true })
})

afterEach(() => {
  cleanup()
  __resetSSEStateForTest()
  vi.unstubAllGlobals()
})

const card = (id: string) => document.querySelector(`[data-testid=settings-proposal][data-proposal-id='${id}']`) as HTMLElement | null
const rowOf = (within_: HTMLElement, setting: string) =>
  within_.querySelector(`[data-testid=settings-proposal-row][data-setting='${setting}']`) as HTMLElement
const follows = (a: Node, b: Node) => Boolean(a.compareDocumentPosition(b) & Node.DOCUMENT_POSITION_FOLLOWING)

describe('object-in-conversation (FR-5)', () => {
  const agent: AgentSummary = { name: 'Developer', status: 'idle', message_count: 0, active_task_count: 0, runner: 'claude' }
  // Oldest first, as the chat route returns them: the proposal at its created_at, between the reply
  // of the turn that made it and the operator's next message.
  const ENTRIES: TimelineEntry[] = [
    { id: 'o1', kind: 'operator_input', content: 'Why does lint keep failing?', timestamp: T(0), delivery_state: 'delivered', run_id: 'run-1' },
    { id: 'a1', kind: 'agent_output', output_kind: 'text', content: 'It needs a longer timeout.', timestamp: T(1), delivery_state: 'delivered', run_id: 'run-1' },
    { id: 'sprop-1', kind: 'settings_proposal', content: 'Give the lint check room', timestamp: T(2), delivery_state: 'delivered', run_id: 'run-1', proposal_id: 'sprop-1' },
    { id: 'o2', kind: 'operator_input', content: 'Thanks, looking now.', timestamp: T(3), delivery_state: 'delivered', run_id: 'run-2' },
    { id: 'a2', kind: 'agent_output', output_kind: 'text', content: 'Anything else?', timestamp: T(4), delivery_state: 'delivered', run_id: 'run-2' },
  ]

  it('draws the proposal as one object between the messages around it, grouped by where each setting lives', async () => {
    server = [proposal('sprop-1')]
    const { messages, proposals } = splitProposalEntries(ENTRIES)
    expect(messages.map((e) => e.id)).toEqual(['o1', 'a1', 'o2', 'a2'])
    render(
      <View queryClient={client()}>
        <AgentTimeline
          agent={agent}
          entries={messages}
          roster={[]}
          runs={{}}
          isRunning={false}
          turnNotes={proposals.map((p) => ({ key: p.proposalId, runId: p.runId, node: <ConversationSettingsProposal proposalId={p.proposalId} /> }))}
        />
      </View>,
    )
    await waitFor(() => expect(card('sprop-1')).not.toBeNull())
    expect(document.querySelectorAll('[data-testid=settings-proposal]')).toHaveLength(1)
    const object = card('sprop-1')!
    expect(follows(screen.getByText('It needs a longer timeout.'), object)).toBe(true)
    expect(follows(object, screen.getByText('Thanks, looking now.'))).toBe(true)
    const groups = within(object).getAllByRole('region').map((g) => g.getAttribute('aria-label'))
    expect(groups).toEqual(['Checks ▸ ui-lint', 'Project ▸ Landing'])
    // Labels only: the raw address never reads as text.
    expect(object.textContent).not.toContain('project.checks.ui-lint.timeout_seconds')
  })
})

describe('rows (FR-6, FR-7)', () => {
  function renderCard(p: SettingsProposal) {
    render(
      <View queryClient={client()}>
        <LiveSettingsProposal proposal={p} place="conversation" />
      </View>,
    )
    return rowOf(card(p.id)!, TIMEOUT.setting)
  }

  it('row-fields: shows the current value, the proposed value and the purpose', () => {
    const r = renderCard(proposal('sprop-1', { entries: [TIMEOUT] }))
    expect(r.querySelector('.aw-sprop-now')!.textContent).toContain('120')
    expect(within(r).getByRole('textbox', { name: 'Proposed Timeout (seconds)' })).toHaveProperty('value', '300')
    expect(r.textContent).toContain('It timed out six times under load this week.')
  })

  it('changed-since-shown: says it changed since the proposal and shows both values', () => {
    const r = renderCard(proposal('sprop-1', { entries: [{ ...TIMEOUT, current_value: 180, changed_since_proposal: true }] }))
    expect(r.querySelector('.aw-sprop-now')!.textContent).toContain('180')
    expect(r.textContent).toContain('Changed since proposed: it was 120 when Developer proposed this, and is 180 now.')
    expect(within(r).getByRole('textbox', { name: 'Proposed Timeout (seconds)' })).toHaveProperty('value', '300')
  })
})

describe('edit-remove-no-add (FR-15)', () => {
  it('applies exactly the rows left, as edited, offers no way to add, and cannot apply an empty proposal', async () => {
    server = [proposal('sprop-1'), proposal('sprop-2', { created_at: T(5) })]
    render(
      <View queryClient={client()}>
        <LiveSettingsProposal proposal={server[0]!} place="conversation" />
        <LiveSettingsProposal proposal={server[1]!} place="conversation" />
      </View>,
    )
    const first = card('sprop-1')!
    fireEvent.change(within(first).getByRole('textbox', { name: 'Proposed Timeout (seconds)' }), { target: { value: '240' } })
    fireEvent.click(within(first).getByRole('button', { name: 'Remove Generated files from the proposal' }))
    expect(within(first).queryByRole('button', { name: /add/i })).toBeNull()
    fireEvent.click(within(first).getByRole('button', { name: 'Apply settings proposal' }))
    await waitFor(() => expect(applied).toHaveLength(1))
    expect(applied[0]).toEqual({ id: 'sprop-1', body: { entries: [{ setting: TIMEOUT.setting, value: 240 }] } })

    const second = card('sprop-2')!
    fireEvent.click(within(second).getByRole('button', { name: 'Remove Timeout (seconds) from the proposal' }))
    fireEvent.click(within(second).getByRole('button', { name: 'Remove Generated files from the proposal' }))
    expect(within(second).getByRole('button', { name: 'Apply settings proposal' })).toHaveProperty('disabled', true)
    expect(within(second).queryByRole('button', { name: /add/i })).toBeNull()
  })
})

describe('overview-lists-and-acts (FR-14, D6)', () => {
  it('lists both, and a discard on Overview reaches the conversation open in another view without a reload', async () => {
    server = [proposal('sprop-conv'), proposal('sprop-hub', { source: 'manager', from_agent: null, run_id: null, conversation_id: null, created_at: T(1) })]
    const overview = client()
    const conversation = client()
    render(
      <>
        <View queryClient={overview}>
          <div data-testid="overview">
            <OverviewSettingsProposals onOpenConversation={() => {}} />
          </div>
        </View>
        <View queryClient={conversation}>
          <Stream />
          <div data-testid="conversation">
            <ConversationSettingsProposal proposalId="sprop-conv" />
          </div>
        </View>
      </>,
    )
    const inOverview = within(screen.getByTestId('overview'))
    await waitFor(() => expect(inOverview.getAllByTestId('settings-proposal')).toHaveLength(2))
    await waitFor(() => expect(stream).not.toBeNull())
    const convCard = () => within(screen.getByTestId('conversation')).getByTestId('settings-proposal')
    await waitFor(() => expect(convCard().dataset.status).toBe('open'))

    const onOverview = inOverview.getAllByTestId('settings-proposal').find((c) => c.dataset.proposalId === 'sprop-conv')!
    fireEvent.click(within(onOverview).getByRole('button', { name: 'Discard settings proposal' }))
    await waitFor(() => expect(server.find((p) => p.id === 'sprop-conv')!.status).toBe('discarded'))
    // Overview keeps showing the one it just decided, as discarded; the other stays open.
    await waitFor(() => expect(inOverview.getAllByTestId('settings-proposal').map((c) => c.dataset.status)).toEqual(['discarded', 'open']))

    // The conversation view hears of it from the stream, without a reload.
    act(() => emit('settings_proposal_decided', { id: 'sprop-conv', status: 'discarded' }))
    await waitFor(() => expect(convCard().dataset.status).toBe('discarded'), { timeout: 4000 })
    expect(convCard().textContent).toContain('Discarded by you')
  })

  it('an Apply on a card that has not heard of the discard is refused as no longer open and shows discarded', async () => {
    server = [proposal('sprop-conv')]
    render(
      <View queryClient={client()}>
        <ConversationSettingsProposal proposalId="sprop-conv" />
      </View>,
    )
    await waitFor(() => expect(card('sprop-conv')).not.toBeNull())
    // Discarded on Overview in another window; this card was loaded before.
    server = server.map((p) => ({ ...p, status: 'discarded' as const, decided_by: 'operator', decided_at: T(20) }))
    fireEvent.click(within(card('sprop-conv')!).getByRole('button', { name: 'Apply settings proposal' }))
    await waitFor(() => expect(card('sprop-conv')!.dataset.status).toBe('discarded'))
    expect(within(card('sprop-conv')!).queryByRole('alert')).toBeNull()
    expect(card('sprop-conv')!.textContent).toContain('Discarded by you')
  })
})

describe('badge-counts-open (FR-16)', () => {
  function Navigation() {
    const open = useOpenSettingsProposalCount()
    return (
      <TopBar
        project={{ id: PID, name: 'Test', path: '' }}
        projects={[{ id: PID, name: 'Test', path: '' }]}
        tabs={['overview', 'tasks']}
        active="overview"
        counts={{ overview: open }}
        onSelectTab={() => {}}
        onSelectProject={() => {}}
        onAddProject={() => {}}
        onOpenSetup={() => {}}
        onOpenPalette={() => {}}
        onOpenSettings={() => {}}
        mode="light"
        onToggleMode={() => {}}
      />
    )
  }
  const badge = () => screen.getByTestId('project-tab-overview').querySelector('.aw-topbar-tab-count')?.textContent ?? null

  it('reads 2 with two open and one applied, 1 after a discard, and nothing with none open', async () => {
    server = [proposal('sprop-a'), proposal('sprop-b'), proposal('sprop-c', { status: 'applied', decided_by: 'operator', decided_at: T(9) })]
    const queryClient = client()
    render(
      <View queryClient={queryClient}>
        <Navigation />
        <div data-testid="overview">
          <OverviewSettingsProposals onOpenConversation={() => {}} />
        </div>
      </View>,
    )
    await waitFor(() => expect(badge()).toBe('2'))
    fireEvent.click(within(card('sprop-a')!).getByRole('button', { name: 'Discard settings proposal' }))
    await waitFor(() => expect(badge()).toBe('1'))
    fireEvent.click(within(card('sprop-b')!).getByRole('button', { name: 'Discard settings proposal' }))
    await waitFor(() => expect(badge()).toBeNull())
  })
})
