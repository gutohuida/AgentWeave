/**
 * `the-pull-request-host-is-one-interface`, FR-4 and FR-11: the build's pull-request line names the
 * host the read carries, and the project's landing settings hold the host control beside the PR
 * landing switch.
 */
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { QueryClient, QueryClientProvider } from '@tanstack/react-query'
import { afterEach, describe, expect, it, vi } from 'vitest'
import { PullRequestLine } from '@/components/spec/PullRequestLine'
import { LandingSettings } from '@/components/settings/GeneralSettings'
import type { GeneralSettingsProps } from '@/components/settings/GeneralSettings'
import type { ProjectSettings } from '@/api/projects'
import type { BuildPullRequest } from '@/api/pullRequests'

afterEach(cleanup)

function line(pullRequest: BuildPullRequest) {
  const client = new QueryClient({ defaultOptions: { queries: { retry: false } } })
  render(
    <QueryClientProvider client={client}>
      <PullRequestLine pullRequest={pullRequest} buildId="build-1" />
    </QueryClientProvider>,
  )
}

const base = { number: 7, url: 'https://h.test/7', state: 'draft', error: null } as const

describe('the pull-request line names the selected host (text-names-the-host)', () => {
  for (const host of [
    { key: 'example', name: 'Example Host' },
    { key: 'github', name: 'GitHub' },
  ]) {
    it(`reads ${host.name} before and after the Hub has asked`, () => {
      line({ ...base, host, last_asked_at: null, error: 'boom' } as BuildPullRequest)
      expect(screen.getByTestId('build-pull-request-asked').textContent).toBe(`${host.name} not asked yet`)
      expect(screen.getByTestId('build-pull-request-error').textContent).toBe(`${host.name} said: boom`)
      cleanup()
      line({ ...base, host, last_asked_at: '2026-12-01T10:00:00Z' } as BuildPullRequest)
      expect(screen.getByTestId('build-pull-request-asked').textContent).toMatch(new RegExp(`^asked ${host.name} `))
    })
  }
})

describe('the pull-request host setting (setting-beside-pr-landing)', () => {
  it('sits beside the PR landing switch and saves github', async () => {
    const onChange = vi.fn()
    const props = {
      settings: { pr_landing: true, pr_host: 'auto' } as unknown as ProjectSettings,
      runnerOptions: [],
      modelOptions: [],
      permissionModes: [],
      folder: 'C:/p',
      folderAvailable: true,
      onChange,
      onDeleteProject: vi.fn(),
    } as GeneralSettingsProps
    render(<LandingSettings {...props} />)
    expect(screen.getByTestId('project-pr-landing')).toBeTruthy()
    await userEvent.click(screen.getByRole('button', { name: /Pull-request host/ }))
    await userEvent.click(screen.getByText('GitHub'))
    expect(onChange).toHaveBeenCalledWith({ pr_host: 'github' }, 'Pull-request host: GitHub')
  })
})
