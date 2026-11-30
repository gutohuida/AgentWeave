/**
 * The Build dialog keeps the operator's choices across a refetch (AW-291): react-query hands the
 * dialog new-but-equal `recommended`, `tasks` and `agents` objects on every refetch a stream event
 * triggers, and a choice made while the dialog is open must survive them. Closing and reopening
 * shows the recommendation again.
 */
import { cleanup, render, screen } from '@testing-library/react'
import userEvent from '@testing-library/user-event'
import { afterEach, describe, expect, it } from 'vitest'
import { BuildPlanDialog } from '@/components/spec/BuildPlanDialog'
import type { SpecRecommendedBuild } from '@/api/spec'

afterEach(cleanup)

function recommendation(): SpecRecommendedBuild {
  return {
    mode: 'flow',
    agent: 'dev',
    reviewer: 'qa',
    tester: null,
    cron: '*/10 * * * *',
    stop_when_queue_empties: true,
    stop_at: null,
    driver: 'flow',
    level: 'reviewed',
    builders: [],
    reviewers: [],
    lead: null,
    budget_cap_usd: null,
    landing: 'main',
    builder: 'dev',
    checker: 'qa',
    task_builders: { 'alpha-key': 'dev' },
    task_checkers: { 'alpha-key': 'qa' },
    task_reasons: {},
    reasons: {},
  }
}

/** A fresh set of props each call, equal in value, as each refetch produces. */
function dialog(open: boolean) {
  return (
    <BuildPlanDialog
      open={open}
      onOpenChange={() => {}}
      title="Demo"
      approve={false}
      recommended={recommendation()}
      tasks={[{ key: 'alpha-key', title: 'Alpha thing' }]}
      agents={[{ name: 'dev' }, { name: 'qa' }, { name: 'ops' }]}
      now={new Date('2026-11-28T00:00:00Z')}
      pullRequestLanding
      onConfirm={() => {}}
    />
  )
}

const builderTrigger = () => screen.getByRole('button', { name: 'Alpha thing: builder' })
const landing = (label: string) => screen.getByRole('radio', { name: label })

async function changeChoices() {
  await userEvent.click(builderTrigger())
  await userEvent.click(screen.getByRole('menuitemradio', { name: /^ops/ }))
  await userEvent.click(landing('Nowhere'))
  expect(builderTrigger().textContent).toContain('ops')
  expect(landing('Nowhere').getAttribute('aria-checked')).toBe('true')
}

describe('the Build dialog on a refetch', () => {
  it("keeps a changed builder and landing when equal props arrive as new objects", async () => {
    const view = render(dialog(true))
    await changeChoices()

    view.rerender(dialog(true))
    view.rerender(dialog(true))

    expect(builderTrigger().textContent).toContain('ops')
    expect(landing('Nowhere').getAttribute('aria-checked')).toBe('true')
    expect(landing('The main branch').getAttribute('aria-checked')).toBe('false')
  })

  it('shows the recommendation again after closing and reopening', async () => {
    const view = render(dialog(true))
    await changeChoices()

    view.rerender(dialog(false))
    view.rerender(dialog(true))

    expect(builderTrigger().textContent).toContain('dev')
    expect(landing('The main branch').getAttribute('aria-checked')).toBe('true')
  })
})
