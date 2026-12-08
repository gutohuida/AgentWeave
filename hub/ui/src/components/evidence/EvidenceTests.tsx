import { Icon } from '@/components/common/Icon'
import { StatePill, type Tone } from '@/components/common/StatePill'
import type { EvidencePiece, EvidenceProbe, EvidenceProbeResult, EvidenceTest } from '@/api/spec'

/**
 * The tests a piece of evidence names and what the fails-on-base probe found of them on the old
 * code (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, FR-1, FR-6).
 *
 * Each test shows its mark and, once probed, its outcome; a test whose outcome is not the one its
 * mark expects is flagged, in words and an icon as well as colour, and listed first. The route
 * already orders the probe's results flagged first, then as recorded; that order is kept. A piece
 * naming no tests shows nothing here.
 */

const EXPECT_LABEL: Record<string, string> = {
  fails_first: 'should fail on the old code',
  guard: 'guard · should pass on the old code',
}

const OUTCOME_LABEL: Record<string, string> = {
  failed: 'failed at its assertion',
  errored: 'errored',
  passed: 'passed',
  not_run: 'was not run',
}

/** Why a piece was not probed, in the operator's words (FR-5). */
const REASON_LABEL: Record<string, string> = {
  no_tests: 'It names no tests.',
  no_rerun_check: 'No check of this project can run single tests.',
  id_not_passable: 'A test id could not be passed to the check.',
  did_not_finish: 'The probe did not finish.',
}

function short(sha: string | null | undefined): string {
  return sha ? sha.slice(0, 8) : ''
}

/** One row per named test: the probe's results where it has them, in the route's order, then any
 *  named test the probe recorded nothing for. */
function rows(tests: EvidenceTest[], probe: EvidenceProbe | null | undefined): Array<EvidenceTest & { result?: EvidenceProbeResult }> {
  const results = probe?.results ?? []
  const seen = new Set(results.map((result) => result.id))
  return [
    ...results.map((result) => ({ id: result.id, expect: result.expect, result })),
    ...tests.filter((test) => !seen.has(test.id)),
  ]
}

function ProbeLine({ probe }: { probe: EvidenceProbe | null | undefined }) {
  if (!probe) return <p className="aw-tl-meta">This Hub does not report the probe.</p>
  if (probe.state === 'running') {
    return (
      <span>
        <StatePill tone="blue" live testId="evidence-probe-state">
          Running on the old code
        </StatePill>
      </span>
    )
  }
  if (probe.state === 'probed') {
    return (
      <p className="aw-tl-meta" data-testid="evidence-probe-state">
        Run on the old code{probe.base_commit ? ` at ${short(probe.base_commit)}` : ''}
        {probe.check ? ` by the check ${probe.check}` : ''}
        {probe.detail ? ` · ${probe.detail}` : ''}
      </p>
    )
  }
  const reason = probe.reason ? REASON_LABEL[probe.reason] ?? probe.reason : 'Not probed yet.'
  return (
    <p className="aw-tl-meta" data-testid="evidence-probe-state">
      Not run on the old code. {reason}
      {probe.detail ? ` ${probe.detail.charAt(0).toUpperCase()}${probe.detail.slice(1)}.` : ''}
    </p>
  )
}

export function EvidenceTests({ piece }: { piece: EvidencePiece }) {
  const tests = piece.tests ?? []
  if (tests.length === 0) return null
  const list = rows(tests, piece.probe)
  const flaggedCount = list.filter((row) => row.result?.flagged).length
  return (
    <div className="aw-proof" data-testid={`evidence-tests-${piece.id}`}>
      <section>
        <span className="aw-proof-label">
          Tests · on the old code
          {flaggedCount > 0 ? ` · ${flaggedCount} not as expected` : ''}
        </span>
        <ProbeLine probe={piece.probe} />
        <ul className="aw-evidence-tests" aria-label="Named tests">
          {list.map((row) => {
            const flagged = Boolean(row.result?.flagged)
            const tone: Tone = !row.result ? 'neutral' : flagged ? 'red' : 'green'
            return (
              <li
                key={row.id}
                className={`aw-review-line aw-evidence-test tone-${flagged ? 'red' : 'neutral'}`}
                data-testid="evidence-test"
                data-test-id={row.id}
                data-expect={row.expect}
                data-flagged={flagged ? 'true' : 'false'}
              >
                <Icon
                  name={!row.result ? 'remove_circle' : flagged ? 'warning' : 'check'}
                  size={12}
                  aria-hidden="true"
                />
                {/* Three lines, each free to wrap: the id, the mark, the outcome. A pill on the mark's
                    line set the section's min-content past a narrow proof box (QA, 960px). */}
                <span className="aw-evidence-test-body">
                  <code className="aw-evidence-test-id">{row.id}</code>
                  <span>{EXPECT_LABEL[row.expect] ?? row.expect}</span>
                  {row.result ? (
                    <span>
                      <StatePill tone={tone}>
                        {flagged ? 'Not as expected: ' : ''}
                        {OUTCOME_LABEL[row.result.outcome] ?? row.result.outcome}
                      </StatePill>
                    </span>
                  ) : null}
                </span>
              </li>
            )
          })}
        </ul>
      </section>
    </div>
  )
}
