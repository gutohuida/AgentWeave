import * as React from 'react'
import type { SettingsProposal } from '@/api/settingsProposals'
import { Button } from '@/components/ui/button'
import { Icon } from '@/components/common/Icon'
import { countOpen } from './settingsProposalModel'
import '@/styles/settings-proposals.css'

/** Overview's settings proposals (FR-14): every open proposal in the project, newest first as the
 *  route returns them, including those made outside any conversation, each the same card the
 *  conversation shows with the same controls. One the operator just decided here stays, showing
 *  how it ended, until the list is read again. Nothing open renders nothing: the badge already says
 *  there is nothing to do. A failed read says so; it is never shown as "none".
 *
 *  `renderCard` draws one proposal as a `SettingsProposalCard` with `place="overview"`: its
 *  container holds that card's draft, so each proposal keeps its own edits. */
export function SettingsProposalList({
  proposals,
  renderCard,
  error = null,
  onRetry,
}: {
  proposals: SettingsProposal[]
  renderCard: (proposal: SettingsProposal) => React.ReactNode
  error?: string | null
  onRetry?: () => void
}) {
  const titleId = React.useId()
  if (error) {
    return (
      <p className="aw-sprop-list-error" role="alert" data-testid="settings-proposals-error">
        <Icon name="error" size={14} />
        <span>Could not read the settings proposals: {error}</span>
        {onRetry ? (
          <Button variant="ghost" size="xs" onClick={onRetry}>
            Try again
          </Button>
        ) : null}
      </p>
    )
  }
  if (proposals.length === 0) return null
  const open = countOpen(proposals)
  return (
    <section className="aw-sprop-list" aria-labelledby={titleId} data-testid="settings-proposals">
      <h2 id={titleId} className="aw-sprop-list-title">
        Settings proposals
        <span className="aw-sprop-list-count" data-tabular>
          {open === 0 ? 'none open' : `${open} open`}
        </span>
      </h2>
      {proposals.map((proposal) => (
        <div key={proposal.id} className="aw-sprop-list-item">
          {renderCard(proposal)}
        </div>
      ))}
    </section>
  )
}
