/**
 * F1218: a GitHub check name may contain a comma (a matrix job is `test (ubuntu-latest, 3.11)`).
 * The CI check names field took a comma-separated list and saved that name as two names GitHub
 * never reports, so CI on the build's PR read pending however it ended. The field now takes one
 * name per line, and a name with a comma is saved whole.
 */
import { cleanup, fireEvent, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { LandingSettings } from '@/components/settings/GeneralSettings'
import type { GeneralSettingsProps } from '@/components/settings/GeneralSettings'
import type { ProjectSettings } from '@/api/projects'
import { checkNamesOf } from '@/lib/checkNames'

afterEach(cleanup)

const MATRIX = 'test (ubuntu-latest, 3.11)'

function renderLanding(settings: Partial<ProjectSettings>) {
  const onChange = vi.fn()
  const props = {
    settings: { pr_landing: true, pr_ci_full_check: true, ...settings } as ProjectSettings,
    runnerOptions: [],
    modelOptions: [],
    permissionModes: [],
    folder: 'C:/p',
    folderAvailable: true,
    onChange,
    onDeleteProject: vi.fn(),
  } as GeneralSettingsProps
  render(<LandingSettings {...props} />)
  return { onChange, field: screen.getByLabelText('CI check names') as HTMLTextAreaElement }
}

describe('CI check names (F1218)', () => {
  it('saves a name containing a comma as one name, one name per line', () => {
    const { onChange, field } = renderLanding({ pr_ci_check_names: [] })
    fireEvent.change(field, { target: { value: `hub-test\n${MATRIX}\n` } })
    fireEvent.blur(field)
    expect(onChange).toHaveBeenCalledTimes(1)
    expect(onChange.mock.calls[0][0]).toEqual({ pr_ci_check_names: ['hub-test', MATRIX] })
  })

  it('shows the stored names one per line, so saving them unchanged keeps them whole', () => {
    const { onChange, field } = renderLanding({ pr_ci_check_names: ['hub-test', MATRIX] })
    expect(field.value).toBe(`hub-test\n${MATRIX}`)
    fireEvent.blur(field)
    expect(onChange).not.toHaveBeenCalled()
  })

  it('drops blank lines, surrounding spaces and a repeated name', () => {
    expect(checkNamesOf(`  hub-test \r\n\n${MATRIX}\nhub-test\n`)).toEqual(['hub-test', MATRIX])
  })
})
