import { useMutation, useQuery, useQueryClient } from '@tanstack/react-query'
import { deleteJson, getJson, postJson } from './client'
import { useConfigStore } from '@/store/configStore'
import type {
  OpenCodeInstall,
  OpenCodeProviderChoice,
  OpenCodeSource,
} from '@/components/agents/pool/OpenCodeAccess'

/** What `GET /projects/{id}/opencode/sign-ins` answers (`opencode-is-a-fourth-runner`, D6): computed
 *  fresh when asked, so the page shows what OpenCode and the environment hold now. */
export interface OpenCodeSignIns {
  install: OpenCodeInstall
  sources: OpenCodeSource[]
  providers: OpenCodeProviderChoice[]
}

interface WireSource {
  id: string
  label: string
  via: OpenCodeSource['via']
  models: number
  env_var?: string | null
  env_var_set?: boolean | null
}

interface WireSignIns {
  install: { state: 'ready'; version: string } | { state: 'missing' } | { state: 'old'; version: string; required: string }
  sources: WireSource[]
  providers: Array<{ id: string; label: string; env_var: string | null }>
}

/** A provider with no usual variable (302.AI in OpenCode 2.4.4) is answered `env_var: null`: it reads as
 *  an empty suggestion, so the operator names the variable themselves. */
export function fromWire(wire: WireSignIns): OpenCodeSignIns {
  return {
    install: wire.install,
    sources: wire.sources.map((s) => ({
      id: s.id,
      label: s.label,
      via: s.via,
      models: s.models,
      ...(s.env_var ? { envVar: s.env_var } : {}),
      ...(s.env_var_set != null ? { envVarSet: s.env_var_set } : {}),
    })),
    providers: wire.providers.map((p) => ({ id: p.id, label: p.label, envVar: p.env_var ?? '' })),
  }
}

export const openCodeSignInsKey = (projectId: string | null) => ['project', projectId, 'opencode-sign-ins'] as const

export function useOpenCodeSignIns(projectId: string | null, enabled = true) {
  const { isConfigured } = useConfigStore()
  return useQuery<OpenCodeSignIns>({
    queryKey: ['project', projectId, 'opencode-sign-ins'],
    queryFn: async () => fromWire(await getJson<WireSignIns>(`/api/v1/projects/${projectId}/opencode/sign-ins`, { background: true })),
    enabled: isConfigured && !!projectId && enabled,
    // The page opening is what refreshes it (D6): a sign-in made in OpenCode shows on the next open.
    staleTime: 0,
  })
}

export function useAddOpenCodeProvider(projectId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (input: { provider: string; apiKeyVar: string }) =>
      fromWire(await postJson<WireSignIns>(`/api/v1/projects/${projectId}/opencode/providers`, { provider: input.provider, api_key_var: input.apiKeyVar })),
    onSuccess: (saved) => {
      queryClient.setQueryData(openCodeSignInsKey(projectId), saved)
      void queryClient.invalidateQueries({ predicate: (query) => query.queryKey[0] === 'model-catalog' })
    },
  })
}

export function useRemoveOpenCodeProvider(projectId: string) {
  const queryClient = useQueryClient()
  return useMutation({
    mutationFn: async (provider: string) =>
      fromWire(await deleteJson<WireSignIns>(`/api/v1/projects/${projectId}/opencode/providers/${encodeURIComponent(provider)}`)),
    onSuccess: (saved) => {
      queryClient.setQueryData(openCodeSignInsKey(projectId), saved)
      void queryClient.invalidateQueries({ predicate: (query) => query.queryKey[0] === 'model-catalog' })
    },
  })
}
