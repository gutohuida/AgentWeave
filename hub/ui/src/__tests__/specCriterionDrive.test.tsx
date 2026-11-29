import { describe, expect, it } from 'vitest'
import { render, screen } from '@testing-library/react'
import { driveOf } from '@/components/spec/page/adapt'
import { CriterionDrive } from '@/components/spec/page/SpecDocumentBody'

/**
 * An acceptance drive's criterion row on the spec page shows where the drive runs, what it does
 * when it cannot, and the stages it samples, beside the criterion's check
 * (`specs-catch-missing-refresh-paths-and-under-specified-drives-before-the-build`, FR-3, FR-4).
 * The criterion is in the shape the stored payload holds it: the Hub drops a field left unset.
 */

const plain = { key: 'c1', requirement: 'r1', given: 'g', when: 'w', then: 't', how_to_check: 'a test' }

describe("a criterion's drive fields on the spec page", () => {
  it('shows all five fields as written', () => {
    const drive = driveOf({
      ...plain,
      drive: true,
      runs_on: 'a throwaway Hub on a reserved port',
      if_cannot_run: 'report_cannot_satisfy, no retry',
      stages: [{ name: 'working', min_seconds: 4 }, { name: 'brief' }, { name: 'odd', min_seconds: '3' }],
      sample_every_seconds: 1,
    })
    expect(drive).toBeDefined()
    render(<CriterionDrive drive={drive!} />)
    expect(screen.getByTestId('criterion-drive')).toHaveTextContent("This is the acceptance drive's check")
    expect(screen.getByTestId('criterion-runs-on')).toHaveTextContent('a throwaway Hub on a reserved port')
    expect(screen.getByTestId('criterion-if-cannot-run')).toHaveTextContent('report_cannot_satisfy, no retry')
    expect(screen.getByTestId('criterion-stages')).toHaveTextContent('working (at least 4 s), brief (no minimum), odd (at least 3 s)')
    expect(screen.getByTestId('criterion-sample-every')).toHaveTextContent('1 s')
  })

  it('shows only the fields a criterion states', () => {
    const drive = driveOf({ ...plain, drive: true, runs_on: '   ' })
    render(<CriterionDrive drive={drive!} />)
    expect(screen.getByTestId('criterion-drive')).toBeInTheDocument()
    expect(screen.queryByTestId('criterion-runs-on')).toBeNull()
    expect(screen.queryByTestId('criterion-if-cannot-run')).toBeNull()
    expect(screen.queryByTestId('criterion-stages')).toBeNull()
  })

  it('leaves a criterion without them as it was', () => {
    expect(driveOf(plain)).toBeUndefined()
    expect(driveOf({ ...plain, drive: false })).toBeUndefined()
  })
})
