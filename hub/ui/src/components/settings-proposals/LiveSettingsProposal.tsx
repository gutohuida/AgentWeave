import * as React from 'react'
import { readableApiError } from '@/api/client'
import {
  useDecideSettingsProposal,
  useSettingsProposals,
  type SettingsProposal,
  type SettingsProposalOutcome,
  type SettingsProposalRefusal,
} from '@/api/settingsProposals'
import { toast } from '@/lib/toast'
import { SettingsProposalCard } from './SettingsProposalCard'
import { SettingsProposalList } from './SettingsProposalList'
import { EMPTY_DRAFT, type ProposalDraft } from './settingsProposalModel'

/** A settings proposal on the Hub: one view's draft, the last refusal and the request in flight,
 *  around the card the mock reviewed. The conversation and Overview each hold one of these for the
 *  same proposal, so each keeps its own draft (D4) while both read the proposal from one query, and
 *  a decision in either reaches the other through it (D6). */
export function LiveSettingsProposal({
  proposal,
  place,
  onOpenConversation,
}: {
  proposal: SettingsProposal
  place: 'conversation' | 'overview'
  onOpenConversation?: () => void
}) {
  const [draft, setDraft] = React.useState<ProposalDraft>(EMPTY_DRAFT)
  const [refusals, setRefusals] = React.useState<SettingsProposalRefusal[] | null>(null)
  const [error, setError] = React.useState<string | null>(null)
  const { apply, discard } = useDecideSettingsProposal()
  const pending = apply.isPending ? 'apply' : discard.isPending ? 'discard' : null

  const report = (outcome: SettingsProposalOutcome, action: 'apply' | 'discard') => {
    setRefusals(outcome.kind === 'refused' ? outcome.refusals : null)
    setError(outcome.kind === 'failed' ? outcome.message : null)
    if (outcome.kind === 'notOpen') {
      // Decided elsewhere first: the card now shows how it ended, with who and when.
      toast({ title: `This proposal was already ${outcome.proposal.status}` })
    } else if (outcome.kind === 'done' && action === 'apply') {
      const saved = outcome.proposal.entries.filter((e) => e.applied).length
      toast({ title: saved === 1 ? '1 setting saved' : `${saved} settings saved`, tone: 'success' })
      outcome.warnings.forEach((warning) => toast({ title: warning }))
    } else if (outcome.kind === 'done') {
      toast({ title: 'Proposal discarded; no setting changed' })
    }
  }

  return (
    <SettingsProposalCard
      proposal={proposal}
      draft={draft}
      onDraftChange={(next) => {
        setDraft(next)
        setRefusals(null)
        setError(null)
      }}
      onApply={(entries) => apply.mutate({ id: proposal.id, entries }, { onSuccess: (o) => report(o, 'apply') })}
      onDiscard={() => discard.mutate({ id: proposal.id }, { onSuccess: (o) => report(o, 'discard') })}
      pending={pending}
      refusals={refusals}
      error={error}
      place={place}
      onOpenConversation={onOpenConversation}
      now={new Date()}
    />
  )
}

/** The proposal a conversation's `settings_proposal` entry names, read from the project's list
 *  (D5). Until the list is read it takes no room; a failed read is said where the card would be. */
export function ConversationSettingsProposal({ proposalId }: { proposalId: string }) {
  const { data, error, isLoading } = useSettingsProposals()
  const proposal = data?.find((p) => p.id === proposalId)
  if (proposal) return <LiveSettingsProposal proposal={proposal} place="conversation" />
  if (isLoading) return null
  return (
    <p className="aw-sprop-list-error" role="alert" data-testid="settings-proposal-missing">
      {error ? 'Could not read the settings proposal made here.' : 'The settings proposal made here could not be found.'}
    </p>
  )
}

/** Overview's open proposals (FR-14). One decided while this view is up stays, showing how it
 *  ended, until the list is read afresh (the next visit), so a discard here or Apply in the
 *  conversation is seen to happen rather than the row vanishing. */
export function OverviewSettingsProposals({
  onOpenConversation,
}: {
  onOpenConversation: (agent: string, conversationId: string) => void
}) {
  const { data = [], error, refetch } = useSettingsProposals()
  const [seenOpen] = React.useState(() => new Set<string>())
  data.filter((p) => p.status === 'open').forEach((p) => seenOpen.add(p.id))
  const shown = data.filter((p) => p.status === 'open' || seenOpen.has(p.id))
  return (
    <SettingsProposalList
      proposals={shown}
      error={error ? readableApiError(error, 'the Hub did not answer.') : null}
      onRetry={() => void refetch()}
      renderCard={(p) => (
        <LiveSettingsProposal
          proposal={p}
          place="overview"
          onOpenConversation={
            p.conversation_id && p.from_agent ? () => onOpenConversation(p.from_agent!, p.conversation_id!) : undefined
          }
        />
      )}
    />
  )
}
