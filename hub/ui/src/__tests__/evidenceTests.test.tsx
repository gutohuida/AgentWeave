import { describe, it, expect, afterEach } from 'vitest'
import { render, screen, cleanup, within } from '@testing-library/react'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'

import { EvidenceProof } from '@/components/evidence/EvidenceProof'
import type { EvidencePiece } from '@/api/spec'

/* FR-1 and FR-6 of `evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`: the
 * evidence shows the tests it names with their marks, and the probe's outcomes, flagged first. The
 * fixtures are `spec._evidence_view`'s keys, `probe` as `requirement_evidence.probe_view` returns
 * it: results flagged first, then as recorded. The order is the route's, and the app keeps it. */

function piece(extra: Partial<EvidencePiece>): EvidencePiece {
  return {
    id: 'ev-1',
    summary: 'ran the tests',
    kind: 'test_result',
    locator: '',
    actor_kind: 'agent',
    actor: 'builder',
    run_id: 'run-b',
    task_id: 'task-1',
    review_state: 'awaiting',
    latest_review: null,
    produced_at: '2026-12-08T09:00:00+00:00',
    footprint: null,
    command: 'pytest -k feature',
    output: '3 passed',
    covers: 'full',
    requirement: { identifier: 'FR-1', statement: 'It works' },
    reviewer_record: null,
    ...extra,
  }
}

function show(value: EvidencePiece) {
  render(
    <QueryClientProvider client={new QueryClient()}>
      <EvidenceProof piece={value} open={false} />
    </QueryClientProvider>,
  )
}

function rows() {
  return screen.getAllByTestId('evidence-test').map((row) => ({
    id: row.getAttribute('data-test-id'),
    expect: row.getAttribute('data-expect'),
    flagged: row.getAttribute('data-flagged') === 'true',
    text: row.textContent ?? '',
  }))
}

afterEach(cleanup)

describe('evidence tests and probe', () => {
  it('shows the three named tests with marks fails-first, guard and fails-first (evidence-keeps-tests-and-marks)', () => {
    // As recorded with `[{id: a, expect: fails_first}, {id: b, expect: guard}, {id: c}]`: the Hub
    // stores the unmarked id as fails_first. Not probed yet.
    show(
      piece({
        tests: [
          { id: 'a', expect: 'fails_first' },
          { id: 'b', expect: 'guard' },
          { id: 'c', expect: 'fails_first' },
        ],
        probe: {
          state: 'not_probed',
          reason: null,
          detail: 'no hand-in has probed it since it was recorded',
          check: null,
          base_commit: null,
          results: [],
        },
      }),
    )
    expect(rows().map((r) => [r.id, r.expect])).toEqual([
      ['a', 'fails_first'],
      ['b', 'guard'],
      ['c', 'fails_first'],
    ])
    expect(rows()[0].text).toContain('should fail on the old code')
    expect(rows()[1].text).toContain('guard · should pass on the old code')
    expect(screen.getByTestId('evidence-probe-state').textContent).toContain('Not run on the old code. Not probed yet.')
  })

  it('shows nothing for evidence recorded without tests', () => {
    show(
      piece({
        tests: [],
        probe: { state: 'not_probed', reason: 'no_tests', detail: 'the evidence names no tests', check: null, base_commit: null, results: [] },
      }),
    )
    expect(screen.queryByTestId('evidence-tests-ev-1')).toBeNull()
    expect(screen.queryAllByTestId('evidence-test')).toHaveLength(0)
  })

  it('lists contradictions first and flagged, and the expected outcomes unflagged (contradictions-flagged-first)', () => {
    show(
      piece({
        tests: [
          { id: 'ff_failed', expect: 'fails_first' },
          { id: 'ff_passed', expect: 'fails_first' },
          { id: 'ff_errored', expect: 'fails_first' },
          { id: 'ff_not_run', expect: 'fails_first' },
          { id: 'g_passed', expect: 'guard' },
          { id: 'g_failed', expect: 'guard' },
          { id: 'g_errored', expect: 'guard' },
        ],
        probe: {
          state: 'probed',
          reason: null,
          detail: null,
          check: 'hub-tests',
          base_commit: 'abcdef1234567890',
          // probe_view's order: flagged first, each group as recorded.
          results: [
            { id: 'ff_passed', expect: 'fails_first', outcome: 'passed', flagged: true },
            { id: 'ff_errored', expect: 'fails_first', outcome: 'errored', flagged: true },
            { id: 'ff_not_run', expect: 'fails_first', outcome: 'not_run', flagged: true },
            { id: 'g_failed', expect: 'guard', outcome: 'failed', flagged: true },
            { id: 'g_errored', expect: 'guard', outcome: 'errored', flagged: true },
            { id: 'ff_failed', expect: 'fails_first', outcome: 'failed', flagged: false },
            { id: 'g_passed', expect: 'guard', outcome: 'passed', flagged: false },
          ],
        },
      }),
    )
    const shown = rows()
    expect(shown.map((r) => r.id)).toEqual(['ff_passed', 'ff_errored', 'ff_not_run', 'g_failed', 'g_errored', 'ff_failed', 'g_passed'])
    expect(shown.map((r) => r.flagged)).toEqual([true, true, true, true, true, false, false])
    // Flagged in words, not by colour alone; the expected outcomes still say what happened.
    expect(shown[0].text).toContain('Not as expected: passed')
    expect(shown[2].text).toContain('Not as expected: was not run')
    expect(shown[3].text).toContain('Not as expected: failed at its assertion')
    expect(shown[5].text).toContain('failed at its assertion')
    expect(shown[5].text).not.toContain('Not as expected')
    expect(shown[6].text).toContain('passed')
    expect(shown[6].text).not.toContain('Not as expected')
    const section = screen.getByTestId('evidence-tests-ev-1')
    expect(within(section).getByText(/5 not as expected/)).toBeTruthy()
    expect(screen.getByTestId('evidence-probe-state').textContent).toContain('at abcdef12 by the check hub-tests')
  })

  it('says why a piece was not probed', () => {
    show(
      piece({
        tests: [{ id: 'a', expect: 'fails_first' }],
        probe: { state: 'not_probed', reason: 'no_rerun_check', detail: null, check: null, base_commit: null, results: [] },
      }),
    )
    expect(screen.getByTestId('evidence-probe-state').textContent).toContain('No check of this project can run single tests.')
  })

  it('shows a running probe in words', () => {
    show(
      piece({
        tests: [{ id: 'a', expect: 'fails_first' }],
        probe: { state: 'running', reason: null, detail: null, check: 'hub-tests', base_commit: null, results: [] },
      }),
    )
    expect(screen.getByTestId('evidence-probe-state').textContent).toBe('Running on the old code')
  })
})
