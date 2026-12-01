/**
 * `a-pull-request-build-lands-every-task-without-hand-repairs-and-says-truthfully-what-landed`,
 * FR-2 (setting-not-offered): push-time squash is retired, so the project's landing settings offer
 * no single-commit control -- not even for a project that still has it stored as on -- and the
 * settings search finds none.
 */
import { cleanup, render, screen } from '@testing-library/react'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { LandingSettings } from '@/components/settings/GeneralSettings'
import type { GeneralSettingsProps } from '@/components/settings/GeneralSettings'
import type { ProjectSettings } from '@/api/projects'

afterEach(cleanup)

describe('no push-time squash (FR-2)', () => {
  it('offers no single-commit control on the landing settings', () => {
    const props = {
      settings: { pr_landing: true, pr_single_commit: true } as unknown as ProjectSettings,
      runnerOptions: [],
      modelOptions: [],
      permissionModes: [],
      folder: 'C:/p',
      folderAvailable: true,
      onChange: vi.fn(),
      onDeleteProject: vi.fn(),
    } as GeneralSettingsProps
    render(<LandingSettings {...props} />)
    expect(screen.getByTestId('project-pr-landing')).toBeTruthy()
    expect(screen.queryByTestId('project-pr-single-commit')).toBeNull()
    expect(screen.queryByText(/one commit per build/i)).toBeNull()
    expect(screen.queryByText(/single commit/i)).toBeNull()
  })
})
