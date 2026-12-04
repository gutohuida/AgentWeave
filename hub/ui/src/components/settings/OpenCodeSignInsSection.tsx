import { readableApiError } from '@/api/client'
import { useAddOpenCodeProvider, useOpenCodeSignIns, useRemoveOpenCodeProvider } from '@/api/opencode'
import { OpenCodeAccess } from '@/components/agents/pool/OpenCodeAccess'
import { SettingsLoading, SettingsNotice } from '@/components/ui/settings'
import { toast } from '@/lib/toast'

/** The project's OpenCode sign-ins on Project settings: reads the Hub's route (computed fresh when
 *  the page opens, D6) and saves an added or removed provider through it. */
export function OpenCodeSignInsSection({ projectId }: { projectId: string }) {
  const { data, error, isLoading, refetch } = useOpenCodeSignIns(projectId)
  const add = useAddOpenCodeProvider(projectId)
  const remove = useRemoveOpenCodeProvider(projectId)

  if (isLoading) return <SettingsLoading label="Loading OpenCode sign-ins" rows={2} />
  if (!data) {
    return (
      <SettingsNotice tone="warning" title="OpenCode sign-ins could not be read." testId="opencode-sign-ins-error" action={{ label: 'Retry', onClick: () => void refetch() }}>
        <p>{readableApiError(error, 'The Hub did not return a reason.')}</p>
      </SettingsNotice>
    )
  }
  const refusal = add.error ?? remove.error
  return (
    <OpenCodeAccess
      install={data.install}
      sources={data.sources}
      providers={data.providers}
      pending={add.isPending || remove.isPending}
      error={refusal ? readableApiError(refusal, 'The Hub did not return a reason.') : null}
      onAddProvider={(provider, envVar) => {
        remove.reset()
        add.mutate(
          { provider: provider.id, apiKeyVar: envVar },
          { onSuccess: () => toast({ title: `${provider.label} added to OpenCode sign-ins`, tone: 'success' }) },
        )
      }}
      onRemoveProvider={(source) => {
        add.reset()
        remove.mutate(source.id, { onSuccess: () => toast({ title: `${source.label} removed from OpenCode sign-ins`, tone: 'success' }) })
      }}
    />
  )
}
