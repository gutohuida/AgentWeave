import { useEffect, useState } from 'react'
import { useInfiniteQuery, useMutation, useQueries, useQuery, useQueryClient } from '@tanstack/react-query'
import { ApiError, deleteJson, fetchWithAuth, getJson, postJson, putJson } from './client'
import { useConfigStore } from '@/store/configStore'

/** `a-vault-the-operator-fills-with-text-and-agents-can-read`: the project's knowledge vault. The
 *  records are files the Hub reads on every request (`hub/hub/vault.py`), so the map is always
 *  what is on disk, a colleague's pulled entries included. */

export const VAULT_TYPES = ['transcript', 'document', 'rules', 'example', 'note'] as const
export type VaultType = (typeof VAULT_TYPES)[number]
export type VaultVisibility = 'tracked' | 'private'

/** One entry as `GET /vault/map` lists it, newest first. */
export interface VaultEntry {
  id: string
  name: string
  /** One of `VAULT_TYPES` for entries this Hub wrote; a colleague's newer Hub may write others. */
  type: string
  visibility: VaultVisibility
  created_at: string
  /** The machine holding a private entry's text; null for a tracked one. */
  holder: string | null
  /** False for a private entry whose text is on another machine. */
  available: boolean
  /** The text's first lines, cut at 300 characters; null when the text is not here. For a fact,
   *  its claim. */
  opening: string | null
  /** Absent on a Hub that predates facts, whose entries are all sources. */
  kind?: 'source' | 'fact'
  /** A fact's: the sources it cites. */
  sources?: string[]
  /** A source's: `text/plain` for pasted text, else the PDF or image it was uploaded as. Absent on
   *  a Hub that predates files, whose sources are all text. */
  media_type?: string
  /** A source's: the day it was said, `YYYY-MM-DD`, when the operator gave one. */
  dated?: string | null
  /** A source's: the agent whose run added it by path (`vault_add`); null for the operator's own
   *  uploads. Absent on a Hub that predates adding by path. */
  added_by?: string | null
  /** A fact's, derived by the Hub from its contradictions: an open one cites it. Absent on a Hub
   *  that predates contradictions. */
  disputed?: boolean
  /** A fact's: the later-dated side of an open contradiction, which the Hub presumes holds. */
  presumed?: boolean
  /** A fact's: the `decision` source of a resolved contradiction that set it aside, or the
   *  corrected fact (`fct-`) a report replaced it with. */
  superseded_by?: string | null
  /** How many times agents read the entry (`vault_read` at offset 0). Absent on a Hub that predates
   *  counts, which the page treats as nothing to show. */
  fetches?: number
  /** When an agent last read it; null when none has. */
  last_fetched_at?: string | null
  /** The agents that read it (`the-vault-names-who-read-an-entry`), most recent first; empty when
   *  none is known. Reads counted before the Hub recorded readers are in `fetches` only, so the
   *  readers' counts may sum to less. Absent on a Hub that predates readers. */
  readers?: VaultReaderCount[]
  /** A fact's: its source changed after it was drawn and has not been distilled since. */
  stale?: boolean
  /** A fact's: when a distillation did not draw it again; it is kept, marked superseded. */
  superseded_at?: string | null
  /** True for an archived source or fact, read by id; the map does not list those. */
  archived?: boolean
  archived_at?: string | null
}

/** One recorded change to a source (`changes` on a read of the entry), oldest first. */
export interface VaultChange {
  action: 'edit' | 'replace' | 'archive' | 'restore'
  at: string
  by: { kind: 'operator' } | { kind: 'agent'; agent: string; run_id: string | null }
  detail?: string
}

/** One agent's reads of one vault entry. */
export interface VaultReaderCount {
  agent: string
  count: number
  last_read_at: string
}

/** Where a fact's quote sits in its source, 1-based lines found by the Hub, not the model. */
export interface VaultCitation {
  source: string
  quote: string
  line_start: number
  line_end: number
}

/** One page of an entry's text (`GET /vault/entries/{id}?offset=`). */
export interface VaultEntryPage extends VaultEntry {
  content: string | null
  /** Where the next page starts; null when this page reaches the end. */
  next_offset: number | null
  /** Why there is no text, for an entry held elsewhere. */
  note: string | null
  /** A fact's claim and citations, when its record is on this machine. */
  claim?: string
  citations?: VaultCitation[]
  /** A source's: the version of its text, which an edit names. */
  version?: string | null
  /** A source's recorded changes, oldest first. */
  changes?: VaultChange[]
  /** A lesson item's whole block (`type: 'lesson'`); other sources answer `lesson: true|false`. */
  lesson?: VaultLessonBlock | boolean
}

export function isFact(entry: VaultEntry): boolean {
  return entry.kind === 'fact'
}

/** What an uploaded file is, by the media types `POST /vault/files` accepts. */
export type VaultFileKind = 'pdf' | 'image'

const FILE_EXTENSIONS: Record<string, string> = {
  pdf: 'application/pdf',
  png: 'image/png',
  jpg: 'image/jpeg',
  jpeg: 'image/jpeg',
  gif: 'image/gif',
  webp: 'image/webp',
}
/** The plain-text extensions the vault takes; the Hub's `vault_intake.TEXT_EXTENSIONS`, so the drop
 *  door refuses what the by-path door refuses. */
const TEXT_EXTENSIONS = [
  'md', 'markdown', 'txt', 'text', 'rst', 'vtt', 'srt', 'csv', 'tsv', 'json', 'yaml', 'yml', 'xml', 'html', 'htm', 'log',
]
const ACCEPTED = [...TEXT_EXTENSIONS, ...Object.keys(FILE_EXTENSIONS)].map((e) => `.${e}`).join(', ')

/** Why the vault will not take a file that is neither PDF/image nor plain text; null when it will. */
export function vaultFileRefusal(file: Pick<File, 'name' | 'type'>): string | null {
  if (vaultFileMediaType(file)) return null
  const dot = file.name.lastIndexOf('.')
  const extension = dot > 0 ? file.name.slice(dot + 1).toLowerCase() : ''
  if (TEXT_EXTENSIONS.includes(extension)) return null
  return `A ${extension ? `.${extension}` : 'no extension'} file is not a vault source; the vault takes ${ACCEPTED}.`
}

export const VAULT_FILE_ACCEPT = '.pdf,.png,.jpg,.jpeg,.gif,.webp'

/** The accepted media type of a file the operator chose, from its type or, failing that, its
 *  extension; null for anything else, which is read as text. */
export function vaultFileMediaType(file: Pick<File, 'name' | 'type'>): string | null {
  const known = Object.values(FILE_EXTENSIONS)
  if (known.includes(file.type)) return file.type
  const extension = file.name.split('.').pop()?.toLowerCase() ?? ''
  return FILE_EXTENSIONS[extension] ?? null
}

export function fileKindOf(mediaType: string | undefined): VaultFileKind | null {
  if (mediaType === 'application/pdf') return 'pdf'
  if (mediaType && Object.values(FILE_EXTENSIONS).includes(mediaType)) return 'image'
  return null
}

export interface VaultSettings {
  /** Null: the Hub's own folder, `effective_private_location`. */
  private_location: string | null
  effective_private_location: string
  default_visibility: VaultVisibility
}

export interface VaultSourceInput {
  name: string
  type: VaultType
  content: string
  visibility: VaultVisibility
  /** When it was said, `YYYY-MM-DD`; left out when unknown. */
  dated?: string
}

/** One side of a contradiction, with the claim and date the Hub found for it. */
export interface ContradictionSide {
  id: string
  /** Null when the fact's record is held on another machine, or the fact is gone. */
  claim: string | null
  source: string | null
  date: string | null
  presumed: boolean
  /** The fact is no longer in the vault: deleted, or replaced by a re-distil (F617). */
  missing?: boolean
}

/** One contradiction as `GET /vault/contradictions` lists it, open ones first. */
export interface VaultContradiction {
  id: string
  facts: [string, string]
  presumed: string | null
  explanation?: string
  /** Null for a private contradiction held on another machine, which cannot be resolved here. */
  status: 'open' | 'resolved' | null
  visibility?: VaultVisibility
  holder?: string | null
  resolution: { stands: string | null; note: string; decision: string; resolved_at: string } | null
  sides: ContradictionSide[]
}

export interface ContradictionResolution {
  /** The fact that stands, or null for neither. */
  stands: string | null
  note: string
}

/** True when the Hub predates the vault. A committed bundle reaches the operator's app before its
 *  server restarts, so this is a state the tab has to read, not an error. */
export function isNoVault(error: unknown): boolean {
  return error instanceof ApiError && error.status === 404
}

/** `refetchMs`: poll while a distillation may still be writing facts; false otherwise. */
export function useVaultMap(refetchMs: number | false = false) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultEntry[]>({
    queryKey: ['project', projectId, 'vault', 'map'],
    queryFn: async () => (await getJson<{ entries: VaultEntry[] }>(`/api/v1/projects/${projectId}/vault/map`)).entries,
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
    refetchInterval: refetchMs,
  })
}

/** Ask the manager to distil one source again. 202: it runs in the background, and its facts
 *  reach the map when it finishes. 409 carries the reason it cannot run (the job is off, has no
 *  runner, or the text is on another machine). */
export function useDistilVaultSource() {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (sourceId: string) =>
      postJson<{ source: string; queued: boolean }>(`/api/v1/projects/${projectId}/vault/sources/${sourceId}/distil`, {}),
  })
}

export function useVaultSettings() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultSettings>({
    queryKey: ['project', projectId, 'vault', 'settings'],
    queryFn: () => getJson<VaultSettings>(`/api/v1/projects/${projectId}/vault/settings`),
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** An entry's text, a page at a time: `fetchNextPage` reads from the last page's `next_offset`. */
export function useVaultEntry(entryId: string | null) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useInfiniteQuery<VaultEntryPage>({
    queryKey: ['project', projectId, 'vault', 'entry', entryId],
    queryFn: ({ pageParam }) =>
      getJson<VaultEntryPage>(`/api/v1/projects/${projectId}/vault/entries/${entryId}?offset=${pageParam as number}`),
    initialPageParam: 0,
    getNextPageParam: (last) => last.next_offset ?? undefined,
    enabled: isConfigured && !!projectId && !!entryId,
  })
}

export function useUploadVaultSource() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (input: VaultSourceInput) => postJson<VaultEntry>(`/api/v1/projects/${projectId}/vault/sources`, input),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'map'] })
    },
  })
}

export interface VaultFileInput extends Omit<VaultSourceInput, 'content'> {
  file: File
  mediaType: string
}

/** Upload a PDF or image: the bytes are the body, the fields ride in the query (`POST /vault/files`). */
export function useUploadVaultFile() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: async ({ file, mediaType, name, type, visibility, dated }: VaultFileInput) => {
      const query = new URLSearchParams({ name, type, visibility, ...(dated ? { dated } : {}) })
      const res = await fetchWithAuth(`/api/v1/projects/${projectId}/vault/files?${query}`, {
        method: 'POST',
        body: file,
        headers: { 'Content-Type': mediaType },
      })
      return (await res.json()) as VaultEntry
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'map'] })
    },
  })
}

/** Change a text source's whole text, naming the version it was read at (`PUT /vault/sources/{id}/text`). */
export function useEditVaultSource() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: ({ sourceId, content, version }: { sourceId: string; content: string; version: string }) =>
      putJson<VaultEntry>(`/api/v1/projects/${projectId}/vault/sources/${sourceId}/text`, { content, version }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault'] })
    },
  })
}

/** Archive a source: it and its facts leave the map and the checks but stay readable by id
 *  (`POST /vault/sources/{id}/archive`). */
export function useArchiveVaultSource() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (sourceId: string) =>
      postJson<VaultEntry>(`/api/v1/projects/${projectId}/vault/sources/${sourceId}/archive`, {}),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault'] })
    },
  })
}

/** Restore an archived source (`POST /vault/sources/{id}/restore`). */
export function useRestoreVaultSource() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (sourceId: string) =>
      postJson<VaultEntry>(`/api/v1/projects/${projectId}/vault/sources/${sourceId}/restore`, {}),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault'] })
    },
  })
}

/** A lesson's state (`lessons-are-items-with-a-trigger-scope-and-life-cycle`, Contract). */
export const LESSON_STATES = ['candidate', 'promoted', 'rejected', 'retired'] as const
export type LessonState = (typeof LESSON_STATES)[number]

/** A lesson item's block, as the Hub keeps it in the lesson's meta (Contract). */
export interface VaultLessonBlock {
  state: LessonState
  trigger: { paths: string[]; capability: string | null; reason_classes: string[] }
  rule: string
  reason: string
  example: string | null
  /** Hub record ids: transitions, tasks, builds, check runs (`chk-`), sources and facts. */
  cites: string[]
  origin: {
    kind: 'retrospective' | 'send-back' | 'one-time-pass'
    build: string | null
    task: string | null
    transition: string | null
    source: string | null
  }
  /** Distinct builds it was recorded in, the origin build first. */
  repeats: Array<{ build: string; entry: string; at: string; reason?: string }>
  challenge: { verdict: 'reject' | 'stand'; reason: string; model: string; at: string } | null
  closed: { by: 'challenger' | 'operator' | 'revalidation'; at: string; reason: string } | null
  last_validated: string
}

/** One lesson as `GET /vault/lessons` lists it, newest first. */
export interface VaultLesson {
  id: string
  name: string
  created_at: string
  lesson: VaultLessonBlock
}

/** Every lesson item, in every state (`GET /vault/lessons`); the screen filters by state itself so
 *  each state's chip carries its count. */
export function useVaultLessons() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultLesson[]>({
    queryKey: ['project', projectId, 'vault', 'lessons'],
    queryFn: async () => (await getJson<{ lessons: VaultLesson[] }>(`/api/v1/projects/${projectId}/vault/lessons`)).lessons,
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** The operator retires a lesson with a reason (`POST /vault/lessons/{id}/retire`); 409 when it is
 *  already retired. */
export function useRetireVaultLesson() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: ({ lessonId, reason }: { lessonId: string; reason: string }) =>
      postJson<VaultLesson>(`/api/v1/projects/${projectId}/vault/lessons/${lessonId}/retire`, { reason }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault'] })
    },
  })
}

/** The archived sources, newest first; the map does not list them (`GET /vault/archived`).
 *  The client for the list-archived route. */
export type ArchivedVaultSources = { sources: VaultEntry[] }

export function useArchivedVaultSources() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<ArchivedVaultSources>({
    queryKey: ['project', projectId, 'vault', 'archived'],
    queryFn: () => getJson<ArchivedVaultSources>(`/api/v1/projects/${projectId}/vault/archived`),
    enabled: isConfigured && !!projectId,
  })
}

/** Replace a PDF or image source's file; the bytes are the body (`PUT /vault/sources/{id}/file`). */
export function useReplaceVaultFile() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: async ({ sourceId, file, mediaType }: { sourceId: string; file: File; mediaType: string }) => {
      const res = await fetchWithAuth(`/api/v1/projects/${projectId}/vault/sources/${sourceId}/file`, {
        method: 'PUT',
        body: file,
        headers: { 'Content-Type': mediaType },
      })
      return (await res.json()) as VaultEntry
    },
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault'] })
    },
  })
}

/** A file source's bytes as an object URL the page can show, fetched with the key because the Hub
 *  authenticates by header and a bare `src` cannot. A 404 is a Hub older than the bundle or a file
 *  that is gone: no URL and no error. A 409 is a private file held on another machine, which the
 *  entry's own note already explains. */
export function useVaultFile(entryId: string, enabled: boolean) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const query = useQuery<Blob | null>({
    queryKey: ['project', projectId, 'vault', 'file', entryId],
    queryFn: async () => {
      try {
        return await (await fetchWithAuth(`/api/v1/projects/${projectId}/vault/sources/${entryId}/file`)).blob()
      } catch (error) {
        if (error instanceof ApiError && (error.status === 404 || error.status === 409)) return null
        throw error
      }
    },
    enabled: enabled && isConfigured && !!projectId,
    staleTime: Infinity,
    retry: false,
  })
  const [url, setUrl] = useState<string | null>(null)
  useEffect(() => {
    if (!query.data) {
      setUrl(null)
      return
    }
    const made = URL.createObjectURL(query.data)
    setUrl(made)
    return () => URL.revokeObjectURL(made)
  }, [query.data])
  return { url, error: query.error }
}

export function useUpdateVaultSettings() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (input: Partial<Pick<VaultSettings, 'private_location' | 'default_visibility'>>) =>
      putJson<VaultSettings>(`/api/v1/projects/${projectId}/vault/settings`, input),
    onSuccess: (settings) => {
      queryClient.setQueryData(['project', projectId, 'vault', 'settings'], settings)
      // Which private entries are readable here depends on the location.
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'map'] })
    },
  })
}

/** The contradictions the distillation's check recorded. A 404 is a Hub that predates them, which
 *  the tab reads as no section. `refetchMs` polls while a check may still be running. */
export function useVaultContradictions(refetchMs: number | false = false) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultContradiction[]>({
    queryKey: ['project', projectId, 'vault', 'contradictions'],
    queryFn: async () =>
      (await getJson<{ contradictions: VaultContradiction[] }>(`/api/v1/projects/${projectId}/vault/contradictions`))
        .contradictions,
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
    refetchInterval: refetchMs,
  })
}

export function useResolveContradiction() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: ({ id, ...body }: ContradictionResolution & { id: string }) =>
      postJson<VaultContradiction>(`/api/v1/projects/${projectId}/vault/contradictions/${id}/resolve`, body),
    onSuccess: () => {
      // The decision is a new source, and the facts' marks follow from the resolution.
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'contradictions'] })
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'map'] })
    },
  })
}

/** One report as `GET /vault/reports` lists it, open ones first: a working agent's message that an
 *  entry is wrong, and what the manager did with it (`a-working-agent-tells-the-manager-an-entry-is-wrong`). */
export interface VaultReport {
  id: string
  entry: string
  entry_kind: 'source' | 'fact'
  entry_name: string
  message: string
  reporter: { agent: string; run_id: string | null }
  /** `referred` is the one waiting for the operator. */
  status: 'pending' | 'corrected' | 'answered' | 'referred' | 'closed'
  answer: string | null
  /** The corrected fact a `corrected` report wrote, with its claim. */
  replaced_by: string | null
  replaced_by_claim: string | null
  close: { note: string; closed_at: string } | null
}

/** The reports agents filed. A 404 is a Hub that predates them, which the tab reads as no section.
 *  `refetchMs` polls while a manager job may still be answering one. */
export function useVaultReports(refetchMs: number | false = false) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultReport[]>({
    queryKey: ['project', projectId, 'vault', 'reports'],
    queryFn: async () =>
      (await getJson<{ reports: VaultReport[] }>(`/api/v1/projects/${projectId}/vault/reports`)).reports,
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
    refetchInterval: refetchMs,
  })
}

/** Look into a pending report again (F801). 202: it runs in the background and the report leaves
 *  `pending` when it finishes. 409 carries the reason it cannot run (the job is off or has no
 *  runner). */
export function useReviewVaultReport() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (id: string) =>
      postJson<{ report: string; queued: boolean }>(`/api/v1/projects/${projectId}/vault/reports/${id}/review`, {}),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'reports'] })
    },
  })
}

export function useCloseVaultReport() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: ({ id, note }: { id: string; note: string }) =>
      postJson<VaultReport>(`/api/v1/projects/${projectId}/vault/reports/${id}/close`, { note }),
    onSuccess: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'reports'] })
      // A closed report no longer marks its entry disputed.
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'map'] })
    },
  })
}

/** One warning on a spec requirement, as `GET /vault/warnings?path=` lists it
 *  (`a-requirement-is-checked-against-what-the-vault-recorded`). `kind` is a cited fact's state
 *  (`disputed`, `superseded`, `reported`, `missing`) or `conflict`, the spec-vault-check job's. */
export interface VaultWarning {
  key: string
  identifier: string
  index: number
  statement: string
  kind: string
  fact: string | null
  message: string
}

/** A document's warnings from the vault. A 404 is a Hub that predates them, or a document it does
 *  not know, which the panel reads as no warnings. */
export function useVaultWarnings(path: string) {
  return useVaultWarningsBody(path, (body) => body.warnings)
}

/** Whether the spec-vault-check job ever ran on the document (F946): an empty warnings list means
 *  "nothing contradicts" only when it did. A Hub older than the field answers true, as it did. */
export function useVaultChecked(path: string) {
  return useVaultWarningsBody(path, (body) => body.checked !== false)
}

/** A fact the spec-vault check named as possibly backing a requirement (spec
 *  the-spec-process-uses-what-the-hub-already-knows, FR-9), as `GET /vault/warnings` answers it
 *  beside the warnings. Nobody reviewed it: it is never a fact the requirement lists, raises no
 *  warning and counts as no citation (FR-10). */
export interface SpecPossibleFact {
  /** The requirement's identifier (its key while it has none). */
  requirement: string
  fact: string
  claim: string
  /** The name of the fact's source, or null when its source is not in the vault. */
  source: string | null
}

/** A document's possible backing facts (spec the-spec-process-uses-what-the-hub-already-knows,
 *  FR-9, FR-10), answered beside its warnings and never among them. A Hub older than the field
 *  answers none. */
export function useSpecPossibleFacts(path: string) {
  return useVaultWarningsBody(path, (body) => body.possible_facts ?? [])
}

interface VaultWarningsBody {
  warnings: VaultWarning[]
  checked?: boolean
  possible_facts?: SpecPossibleFact[]
}

function useVaultWarningsBody<T>(path: string, select: (body: VaultWarningsBody) => T) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultWarningsBody, Error, T>({
    queryKey: ['project', projectId, 'vault', 'warnings', path],
    queryFn: () =>
      getJson<VaultWarningsBody>(`/api/v1/projects/${projectId}/vault/warnings?path=${encodeURIComponent(path)}`),
    select,
    enabled: isConfigured && !!projectId && !!path,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** Check a document against the vault again. 202: the job runs in the background and its conflicts
 *  reach the warnings when it finishes. 409 carries the reason it cannot run (the job is off or
 *  has no runner). */
export function useCheckVaultWarnings() {
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (path: string) =>
      postJson<{ document: string; queued: boolean }>(
        `/api/v1/projects/${projectId}/vault/warnings/check?path=${encodeURIComponent(path)}`,
        {},
      ),
  })
}

/** The records of the facts citing one source, for their claims and cited lines. One request per
 *  fact, cached apart from `useVaultEntry`'s pages. A fact whose record is not readable here (a
 *  404, a private fact on another machine) comes back undefined, and the map's line stands in. */
export function useVaultFactRecords(factIds: string[]) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQueries({
    queries: factIds.map((id) => ({
      queryKey: ['project', projectId, 'vault', 'fact', id],
      queryFn: () => getJson<VaultEntryPage>(`/api/v1/projects/${projectId}/vault/entries/${id}?offset=0`),
      enabled: isConfigured && !!projectId,
      retry: false,
    })),
  })
}

/** A spec requirement that names a fact: one citing it in its `facts`, or one the manager's
 *  spec-vault check judged to contradict it. `GET /vault/fact-uses`
 *  (spec a-vault-page-that-says-what-it-holds FR-3). */
export interface VaultSpecReference {
  /** The document's path, `spec/changes/<name>/spec.json`. */
  document: string
  title: string
  /** The requirement's identifier (`FR-3`); null where the document has not minted one. */
  requirement: string | null
  statement: string
}

/** A conflict the newest spec-vault-check firing of a document found, kept while its requirement
 *  still says what it was judged against and its fact still stands. */
export interface VaultSpecConflict extends VaultSpecReference {
  explanation: string
  checked_at?: string | null
}

/** What the project's specs do with one fact. A fact no spec names is not listed. */
export interface VaultFactUse {
  fact: string
  citations: VaultSpecReference[]
  conflicts: VaultSpecConflict[]
}

/** `GET /vault/fact-uses`: every fact a spec names, and the documents whose file could not be read,
 *  each with the reason, so a missing citation is never mistaken for "no spec uses this fact". */
export interface VaultFactUsesBody {
  uses: VaultFactUse[]
  unreadable: Array<{ document: string; reason: string }>
}

/** What the project's specs do with each fact. Conflicts are kept by the rule the warnings route
 *  applies, so this and a spec's warnings never disagree. 503 when the check's findings cannot be
 *  read. */
export function useVaultFactUses() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultFactUsesBody>({
    queryKey: ['project', projectId, 'vault', 'fact-uses'],
    queryFn: () => getJson<VaultFactUsesBody>(`/api/v1/projects/${projectId}/vault/fact-uses`),
    enabled: isConfigured && !!projectId,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** A source whose text holds the searched word: how many lines do, and the first of them, in
 *  order. `GET /vault/search?q=` (spec a-vault-page-that-says-what-it-holds). */
export interface VaultTextHit {
  source: string
  total: number
  lines: Array<{ line: number; text: string }>
}

/** Sources whose text holds `query`, newest first. Asked only from two characters; the Hub refuses
 *  fewer with 400. Archived sources and text held on another machine are not searched. */
export function useVaultTextSearch(query: string) {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  const typed = query.trim()
  return useQuery<VaultTextHit[]>({
    queryKey: ['project', projectId, 'vault', 'search', typed],
    queryFn: async () =>
      (
        await getJson<{ hits: VaultTextHit[] }>(
          `/api/v1/projects/${projectId}/vault/search?q=${encodeURIComponent(typed)}`,
        )
      ).hits,
    enabled: isConfigured && !!projectId && typed.length >= 2,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** How many lessons every turn's vault index holds (spec every-turn-carries-a-small-vault-index). */
export type VaultIndexSize = 'small' | 'medium' | 'large'

/** A lesson in the index: its line as turns carry it, without the entry id the turn appends. */
export interface VaultIndexLine {
  entry_id: string
  line: string
}

/** `GET /vault/index`, and the answer of every change to it: `POST /vault/index/pins`,
 *  `DELETE /vault/index/pins/{id}`, `POST /vault/index/holds`, `DELETE /vault/index/holds/{id}` and
 *  `PUT /vault/index/size`. `ranked`, `did_not_fit` and `held_out` are in score order, highest
 *  first; `held_out` are the promoted lessons the operator keeps out of every turn's index; `room`
 *  is how many more pins fit. */
export interface VaultIndex {
  size: VaultIndexSize
  capacity: number
  pinned: VaultIndexLine[]
  ranked: Array<VaultIndexLine & { score: number }>
  did_not_fit: Array<VaultIndexLine & { score: number }>
  held_out: Array<VaultIndexLine & { score: number }>
  room: number
}

/** The index as the next turn will carry it. Read afresh each time the screen opens: it moves with
 *  every build, not only with the operator's changes. */
export function useVaultIndex() {
  const { isConfigured, selectedProjectId: projectId } = useConfigStore()
  return useQuery<VaultIndex>({
    queryKey: ['project', projectId, 'vault', 'index'],
    queryFn: () => getJson<VaultIndex>(`/api/v1/projects/${projectId}/vault/index`),
    enabled: isConfigured && !!projectId,
    staleTime: 0,
    retry: (count, error) => !isNoVault(error) && count < 2,
  })
}

/** One change to the index; the answer is the index after it, and the cached read is refetched so
 *  the view shows what the next turn carries. */
export type VaultIndexChange =
  | { op: 'pin' | 'keep_out'; entryId: string }
  | { op: 'unpin' | 'let_back_in'; entryId: string }
  | { op: 'size'; size: VaultIndexSize }

export function useChangeVaultIndex() {
  const queryClient = useQueryClient()
  const projectId = useConfigStore((state) => state.selectedProjectId)
  return useMutation({
    mutationFn: (change: VaultIndexChange): Promise<VaultIndex> => {
      const base = `/api/v1/projects/${projectId}/vault/index`
      switch (change.op) {
        case 'pin':
          return postJson<VaultIndex>(`${base}/pins`, { entry_id: change.entryId })
        case 'unpin':
          return deleteJson<VaultIndex>(`${base}/pins/${change.entryId}`)
        case 'keep_out':
          return postJson<VaultIndex>(`${base}/holds`, { entry_id: change.entryId })
        case 'let_back_in':
          return deleteJson<VaultIndex>(`${base}/holds/${change.entryId}`)
        case 'size':
          return putJson<VaultIndex>(`${base}/size`, { size: change.size })
      }
    },
    onSettled: () => {
      void queryClient.invalidateQueries({ queryKey: ['project', projectId, 'vault', 'index'] })
    },
  })
}
