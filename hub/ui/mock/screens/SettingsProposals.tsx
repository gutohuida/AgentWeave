import * as React from 'react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import type { TimelineEntry } from '@/api/agentChat'
import type { SettingsProposal, SettingsProposalRefusal } from '@/api/settingsProposals'
import { AgentTimeline } from '@/components/agents/AgentTimeline'
import { SettingsProposalCard } from '@/components/settings-proposals/SettingsProposalCard'
import { SettingsProposalList } from '@/components/settings-proposals/SettingsProposalList'
import { EMPTY_DRAFT, type ProposalDraft } from '@/components/settings-proposals/settingsProposalModel'
import { Button } from '@/components/ui/button'
import { toast } from '@/lib/toast'
import { agents } from '../fixtures'
import type { ScreenProps } from '../routes'
import {
  APPLIED,
  CHANGED,
  DISCARDED,
  EDITED,
  EDITED_DRAFT,
  FRESH,
  PROPOSALS_NOW,
  REFUSALS,
  REFUSED,
  decideApply,
  discarded,
  liveConversationProposal,
  mockApply,
  mockDiscard,
  resetProposals,
  useLiveProposals,
  type ApplyOutcome,
} from '../settingsProposalsMock'

const queryClient = new QueryClient({ defaultOptions: { queries: { retry: false } } })
const NOW = PROPOSALS_NOW

function Caption({ children }: { children: React.ReactNode }) {
  return (
    <p className="mb-1.5 mt-0 text-[11px] font-medium uppercase tracking-wide" style={{ color: 'var(--text-3)' }}>
      {children}
    </p>
  )
}

/** What a container holds for one card in one view: its draft, the last refusal and the request in
 *  flight. `decide` is where Apply and Discard go: the shared store, or a card of its own. */
function useCardState(initial: { draft?: ProposalDraft; refusals?: SettingsProposalRefusal[] | null } = {}) {
  const [draft, setDraft] = React.useState<ProposalDraft>(initial.draft ?? EMPTY_DRAFT)
  const [refusals, setRefusals] = React.useState<SettingsProposalRefusal[] | null>(initial.refusals ?? null)
  return { draft, setDraft, refusals, setRefusals }
}

function report(outcome: ApplyOutcome, setRefusals: (r: SettingsProposalRefusal[] | null) => void) {
  if (outcome.ok) {
    setRefusals(null)
    const n = outcome.proposal.entries.filter((e) => e.applied_value !== null).length
    toast({ title: n === 1 ? '1 setting saved' : `${n} settings saved`, tone: 'success' })
  } else if ('refusals' in outcome) {
    setRefusals(outcome.refusals)
  } else {
    // 409 proposal_not_open: the card already shows how it ended; say it once, never as an error.
    setRefusals(null)
    toast({ title: `This proposal was already ${outcome.notOpen.status}` })
  }
}

/** A card in one of the five states, acting on its own copy. */
function StateCard({ proposal: start, draft, refusals }: { proposal: SettingsProposal; draft?: ProposalDraft; refusals?: SettingsProposalRefusal[] }) {
  const [proposal, setProposal] = React.useState(start)
  const s = useCardState({ draft, refusals })
  return (
    <SettingsProposalCard
      proposal={proposal}
      draft={s.draft}
      onDraftChange={(d) => {
        s.setDraft(d)
        s.setRefusals(null)
      }}
      refusals={s.refusals}
      onApply={(entries) => {
        const outcome = decideApply(proposal, entries)
        if (outcome.ok) setProposal(outcome.proposal)
        report(outcome, s.setRefusals)
      }}
      onDiscard={() => setProposal(discarded(proposal))}
      place="conversation"
      now={NOW}
    />
  )
}

/** A card on the shared store: what the conversation and Overview show of the same proposal. */
function LiveCard({ proposal, place, onOpenConversation }: { proposal: SettingsProposal; place: 'conversation' | 'overview'; onOpenConversation?: () => void }) {
  const s = useCardState()
  return (
    <SettingsProposalCard
      proposal={proposal}
      draft={s.draft}
      onDraftChange={(d) => {
        s.setDraft(d)
        s.setRefusals(null)
      }}
      refusals={s.refusals}
      onApply={(entries) => report(mockApply(proposal.id, entries), s.setRefusals)}
      onDiscard={() => {
        mockDiscard(proposal.id)
        toast({ title: 'Proposal discarded; no setting changed' })
      }}
      place={place}
      onOpenConversation={onOpenConversation}
      now={NOW}
    />
  )
}

const DEVELOPER = { ...(agents.find((a) => a.name === 'Developer') ?? agents[0]!), name: 'Developer' }
const RUN = FRESH.run_id!

// mock state: the conversation around the proposal, written for the mock.
const ENTRIES: TimelineEntry[] = [
  {
    id: 'mock-sp-1',
    kind: 'operator_input',
    content: 'Why does the UI lint check keep failing on your branches? The code looks fine.',
    timestamp: new Date(NOW.getTime() - 20 * 60_000).toISOString(),
    delivery_state: 'delivered',
  },
  {
    id: 'mock-sp-2',
    kind: 'agent_output',
    output_kind: 'text',
    run_id: RUN,
    content:
      'It is not the code. The check is stopped at 120 seconds, and under load this week it needed up to 140. Most of the other send-backs were conflicts in the rebuilt UI bundle, which nobody should merge by hand. I have proposed three settings below; edit or remove any before you apply.',
    timestamp: new Date(NOW.getTime() - 14 * 60_000).toISOString(),
    delivery_state: 'delivered',
  },
  {
    id: 'mock-sp-3',
    kind: 'operator_input',
    content: 'Thanks, looking at it now.',
    timestamp: new Date(NOW.getTime() - 2 * 60_000).toISOString(),
    delivery_state: 'delivered',
  },
]

function ConversationSlice() {
  const proposals = useLiveProposals()
  const proposal = liveConversationProposal(proposals)
  // The card sits under the message of the turn that proposed it, among the messages (FR-5).
  const notes = [{ key: proposal.id, runId: RUN, node: <LiveCard proposal={proposal} place="conversation" /> }]
  return (
    <div style={{ background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius-md)', padding: '16px 16px 4px' }}>
      <div style={{ maxWidth: 820, margin: '0 auto' }}>
        <AgentTimeline agent={DEVELOPER} entries={ENTRIES} roster={agents} runs={{}} isRunning={false} turnNotes={notes} />
      </div>
    </div>
  )
}

function OverviewSlice({ go, width }: { go: ScreenProps['go']; width: number }) {
  const proposals = useLiveProposals()
  // Overview lists what is open; one that was open while this view was up stays, showing how it
  // ended, until the list is read again (a reload, or Reset here).
  const [seenOpen] = React.useState(() => new Set<string>())
  proposals.filter((p) => p.status === 'open').forEach((p) => seenOpen.add(p.id))
  const shown = proposals.filter((p) => p.status === 'open' || seenOpen.has(p.id))
  return (
    <div style={{ maxWidth: width, width: '100%', background: 'var(--bg)', border: '1px solid var(--border)', borderRadius: 'var(--radius-md)', padding: 16 }}>
      <SettingsProposalList
        proposals={shown}
        renderCard={(p) => (
          <LiveCard
            proposal={p}
            place="overview"
            onOpenConversation={p.conversation_id ? () => go({ kind: 'conversation', agent: p.from_agent ?? 'Developer', conversationId: p.conversation_id }) : undefined}
          />
        )}
      />
      {shown.length === 0 ? (
        <p className="m-0 text-[13px]" style={{ color: 'var(--text-2)' }}>
          No proposal is open, so Overview shows no section and the badge is gone.
        </p>
      ) : null}
    </div>
  )
}

/** The settings-proposal object (spec agents-propose-settings-changes-the-operator-edits-and-applies):
 *  the card in its five states, the card in a conversation, and Overview's list, which shares its
 *  proposals with the conversation and the top bar's Overview badge. */
export default function SettingsProposals({ go }: ScreenProps) {
  return (
    <QueryClientProvider client={queryClient}>
      <div style={{ display: 'flex', flexDirection: 'column', gap: 36, maxWidth: 1100, width: '100%', margin: '0 auto', padding: 24, height: '100%', overflowY: 'auto' }}>
        <section style={{ display: 'flex', flexDirection: 'column', gap: 20, flex: 'none' }} aria-labelledby="sp-states">
          <h2 id="sp-states" className="m-0 text-[15px] font-semibold">The proposal in each state</h2>
          <div style={{ maxWidth: 820, display: 'grid', gap: 24 }}>
            <div>
              <Caption>1. Fresh, as the agent made it</Caption>
              <StateCard proposal={FRESH} />
            </div>
            <div>
              <Caption>2. Edited, with a row removed</Caption>
              <StateCard proposal={EDITED} draft={EDITED_DRAFT} />
            </div>
            <div>
              <Caption>3. Apply refused: nothing saved, the setting named</Caption>
              <StateCard proposal={REFUSED} refusals={REFUSALS} />
            </div>
            <div>
              <Caption>4. Applied</Caption>
              <StateCard proposal={APPLIED} />
            </div>
            <div>
              <Caption>5. The value changed since it was proposed</Caption>
              <StateCard proposal={CHANGED} />
            </div>
            <div>
              <Caption>And: discarded, from the Hub’s manager</Caption>
              <StateCard proposal={DISCARDED} />
            </div>
          </div>
        </section>

        <section style={{ display: 'flex', flexDirection: 'column', gap: 16, flex: 'none' }} aria-labelledby="sp-live">
          <div style={{ display: 'flex', alignItems: 'center', gap: 12 }}>
            <h2 id="sp-live" className="m-0 text-[15px] font-semibold">
              One proposal, two places: act in either and the other follows, with the Overview badge
            </h2>
            <Button variant="outline" size="xs" onClick={resetProposals}>
              Reset
            </Button>
          </div>
          <div>
            <Caption>In the conversation, under the message of the turn that proposed it</Caption>
            <ConversationSlice />
          </div>
          <div>
            <Caption>On Overview, above the Dashboard and Briefing tabs</Caption>
            <OverviewSlice go={go} width={1100} />
          </div>
          <div>
            <Caption>The same list at a narrow width (360px)</Caption>
            <OverviewSlice go={go} width={360} />
          </div>
        </section>
      </div>
    </QueryClientProvider>
  )
}
