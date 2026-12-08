import { Icon } from '@/components/common/Icon'
import { StatePill } from '@/components/common/StatePill'
import { DiffView } from '@/components/common/DiffView'
import type { StoryReview } from '@/api/tasks'
import { useEvidenceDiff, type EvidencePiece } from '@/api/spec'
import { LoadingThread } from '@/components/common/LoadingThread'
import { EvidenceTests } from '@/components/evidence/EvidenceTests'

/**
 * What it takes to judge a piece of evidence (slices task-story and evidence-browser): its reviews,
 * quiet when accepted and called out when rejected, and its proof, the requirement's wording beside
 * the command, output and coverage, with the diff of the work fetched only once it is opened.
 */

function short(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 8) : ''
}

export function EvidenceReviews({ reviews }: { reviews: StoryReview[] }) {
  if (reviews.length === 0) return null
  return (
    <ul className="grid gap-1.5" style={{ listStyle: 'none', margin: 0, padding: 0 }}>
      {reviews.map((review, index) => {
        const who = review.actor_kind === 'operator' ? 'you' : review.actor
        // An acceptance is the expected end and reads quietly; a rejection is what someone has to
        // act on, so it is the one that gets a callout. A held piece (K) was not named as failing
        // when the task was sent back: not wrong, so never shown as a rejection.
        if (review.decision === 'held') {
          return (
            <li key={index} className="aw-review-line tone-neutral" data-testid="evidence-review-held">
              <Icon name="pause" size={12} aria-hidden="true" />
              <span>
                Held by <strong>{who}</strong>
                {review.reason ? <> — {review.reason}</> : null} · not rejected; recorded again at the
                next commit
              </span>
            </li>
          )
        }
        return review.decision === 'accepted' ? (
          <li key={index} className="aw-review-line tone-green">
            <Icon name="check" size={12} aria-hidden="true" />
            <span>
              Accepted by <strong>{who}</strong>
              {review.reason ? <> — {review.reason}</> : null}
            </span>
          </li>
        ) : (
          <li key={index} className="aw-callout tone-red">
            <strong>Rejected by {who}</strong>
            {review.reason ? <> — {review.reason}</> : null}
          </li>
        )
      })}
    </ul>
  )
}

/** The reviewer's own reproduction, beside the author's proof above, attributed to it (FR-3). */
function ReviewerRecord({ piece }: { piece: EvidencePiece }) {
  const record = piece.reviewer_record
  if (!record) return null
  const who = record.actor_kind === 'operator' ? 'you' : record.actor
  const moved =
    record.commit && record.anchored_from_commit && record.commit !== record.anchored_from_commit
  return (
    <section className="aw-proof" data-testid={`evidence-reviewer-record-${piece.id}`}>
      <span className="aw-proof-label">Reproduced by {who}</span>
      {record.summary ? <p className="aw-proof-statement">{record.summary}</p> : null}
      {record.covers ? (
        <span>
          <StatePill tone={record.covers === 'partial' ? 'amber' : 'green'}>
            {record.covers === 'partial' ? 'covers part of it' : 'covers all of it'}
          </StatePill>
        </span>
      ) : null}
      {record.command ? <div className="aw-command">{record.command}</div> : null}
      {record.output ? <pre className="aw-output">{record.output}</pre> : null}
      {record.commit ? (
        <div className="aw-tl-meta">
          at {short(record.commit)}
          {moved ? ` · re-anchored from the author's ${short(record.anchored_from_commit)}` : ''}
        </div>
      ) : null}
    </section>
  )
}

export function EvidenceProof({ piece, open }: { piece: EvidencePiece; open: boolean }) {
  const diff = useEvidenceDiff(piece.id, open && !!piece.footprint?.commit_sha)
  const requirement = piece.requirement
  return (
    <div className="grid gap-2" data-testid={`evidence-proof-${piece.id}`}>
      <div className="aw-proof">
        <section>
          <span className="aw-proof-label">
            Requirement {requirement?.identifier ? <code>{requirement.identifier}</code> : null}
          </span>
          <p className="aw-proof-statement">
            {requirement?.statement ?? 'The requirement’s wording could not be read.'}
          </p>
          {piece.covers === 'partial' ? (
            <span>
              <StatePill tone="amber">covers part of it</StatePill>
            </span>
          ) : piece.covers === 'full' ? (
            <span>
              <StatePill tone="green">covers all of it</StatePill>
            </span>
          ) : null}
        </section>
        <section>
          <span className="aw-proof-label">Proof · {piece.kind.replace(/_/g, ' ')}</span>
          {piece.command ? <div className="aw-command">{piece.command}</div> : null}
          {piece.output ? (
            <pre className="aw-output" data-testid={`evidence-output-${piece.id}`}>
              {piece.output}
            </pre>
          ) : (
            <p className="aw-tl-meta">No output was recorded with this piece.</p>
          )}
          {piece.locator ? <div className="aw-tl-meta">at {piece.locator}</div> : null}
          {piece.footprint?.commit_sha ? (
            <div className="aw-tl-meta">
              {short(piece.footprint.commit_sha)}
              {piece.footprint.branch ? ` on ${piece.footprint.branch}` : ''}
            </div>
          ) : null}
        </section>
      </div>
      <EvidenceTests piece={piece} />
      <ReviewerRecord piece={piece} />
      {piece.footprint?.commit_sha ? (
        diff.isLoading ? (
          <LoadingThread label="Loading the diff" size="inline" />
        ) : diff.isError ? (
          <p className="aw-tl-meta">The diff of this work could not be read.</p>
        ) : diff.data && diff.data.files.length > 0 ? (
          <>
            <DiffView files={diff.data.files} testId={`evidence-diff-${piece.id}`} />
            {diff.data.truncated ? (
              <p className="aw-tl-meta">The diff is larger than shown; the rest was cut.</p>
            ) : null}
          </>
        ) : diff.data?.reason ? (
          <p className="aw-tl-meta">{diff.data.reason}</p>
        ) : null
      ) : null}
    </div>
  )
}
