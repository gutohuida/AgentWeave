import * as React from 'react'
import { readableApiError } from '@/api/client'
import {
  fileKindOf,
  isFact,
  isNoVault,
  useArchiveVaultSource,
  useArchivedVaultSources,
  useCloseVaultReport,
  useEditVaultSource,
  useReplaceVaultFile,
  useRestoreVaultSource,
  useReviewVaultReport,
  useDistilVaultSource,
  useResolveContradiction,
  useRetireVaultLesson,
  useChangeVaultIndex,
  useUpdateVaultSettings,
  useVaultIndex,
  useUploadVaultFile,
  useUploadVaultSource,
  useVaultContradictions,
  useVaultEntry,
  useVaultFactRecords,
  useVaultFactUses,
  useVaultFile,
  useVaultLessons,
  useVaultMap,
  useVaultReports,
  useVaultSettings,
  useVaultTextSearch,
  vaultFileMediaType,
  vaultFileRefusal,
  type VaultContradiction,
  type VaultEntry,
  type VaultEntryPage,
  type VaultIndexSize,
  type VaultSettings,
  type VaultType,
} from '@/api/vault'
import { Icon } from '@/components/common/Icon'
import { toast } from '@/lib/toast'
import type { VaultAddInput, VaultAddResult } from './VaultAddDialog'
import { VaultLibrary } from './VaultLibrary'
import { VaultIndexView, type VaultIndexRead, type VaultIndexResult } from './VaultIndexView'
import { VaultDistillationStatus } from './VaultDistillationStatus'
import type { FactUses, TextSearch } from './VaultOverview'
import type { LessonsData } from './VaultLessons'
import type { VaultLessonFilter } from '@/lib/navigation'
import type { VaultFact } from './VaultReader'
import { hasTrackedFile } from './vaultKinds'
import '@/styles/vault.css'
import { LoadingThread } from '@/components/common/LoadingThread'

/**
 * The Vault tab: the library (`VaultLibrary`) fed from the Hub
 * (`a-vault-the-operator-fills-with-text-and-agents-can-read`).
 *
 * A Hub that predates the vault answers its routes 404. The bundle reaches the operator's app on
 * reload, possibly before their server restarts, so that reads as a state rather than an error;
 * so does a 404 from the newer contradiction and report routes, which only drops their views.
 *
 * After an add or an extraction the map, the contradictions and the reports are re-read every
 * few seconds for a few minutes, because the manager writes facts, and checks them, in the
 * background.
 */
const WATCH_MS = 3 * 60 * 1000
const WATCH_EVERY_MS = 3000

// Shown until the settings arrive, and if they cannot be read; the storage dialog says why.
const NO_SETTINGS: VaultSettings = { private_location: null, effective_private_location: '', default_visibility: 'tracked' }

// The search inside documents is asked once typing pauses; until then Documents says it is searching.
const SEARCH_PAUSE_MS = 250

export function VaultScreen({
  lessons: lessonFilter = null,
  onLessons,
  onOpenManager,
}: {
  /** The Lessons filter and its state, from the address; null on any other filter. */
  lessons?: VaultLessonFilter | null
  /** Moves the address to the Lessons filter at a state, or off it (null). */
  onLessons?: (next: VaultLessonFilter | null) => void
  onOpenManager?: () => void
} = {}) {
  const [watching, setWatching] = React.useState(0)
  const every = watching ? WATCH_EVERY_MS : false
  const map = useVaultMap(every)
  const settings = useVaultSettings()
  const contradictions = useVaultContradictions(every)
  const reports = useVaultReports(every)
  const factUses = useVaultFactUses()
  const lessonsQuery = useVaultLessons()
  const indexQuery = useVaultIndex()
  const changeIndex = useChangeVaultIndex()
  const retireLesson = useRetireVaultLesson()
  // What is typed, and what was typed when typing last paused: the text search asks for the latter,
  // keyed by it, so an earlier word's answer lands under its own key and never replaces this one's.
  const [query, setQuery] = React.useState('')
  const [asked, setAsked] = React.useState('')
  React.useEffect(() => {
    const timer = setTimeout(() => setAsked(query.trim()), SEARCH_PAUSE_MS)
    return () => clearTimeout(timer)
  }, [query])
  const textSearch = useVaultTextSearch(asked)
  const [selectedId, setSelectedId] = React.useState<string | null>(null)
  const [focusFactId, setFocusFactId] = React.useState<string | null>(null)
  // The source being read for facts, and how many facts it had when that started.
  const [extracting, setExtracting] = React.useState<{ id: string; facts: number } | null>(null)

  // Each watch restarts the clock: a later extraction gets its own few minutes.
  React.useEffect(() => {
    if (!watching) return
    const timer = setTimeout(() => {
      setWatching(0)
      setExtracting(null)
    }, WATCH_MS)
    return () => clearTimeout(timer)
  }, [watching])
  const watch = () => setWatching((count) => count + 1)

  const entries = React.useMemo(() => map.data ?? [], [map.data])
  const selected = entries.find((entry) => entry.id === selectedId) ?? null
  const factsOf = React.useCallback(
    (id: string) => entries.filter((entry) => isFact(entry) && (entry.sources ?? []).includes(id)),
    [entries],
  )
  const mapFacts = React.useMemo(() => (selected && !isFact(selected) ? factsOf(selected.id) : []), [selected, factsOf])
  const records = useVaultFactRecords(mapFacts.map((fact) => fact.id))
  const facts: VaultFact[] = mapFacts.map((fact, i) => {
    const record = records[i]?.data
    return record ? { ...fact, claim: record.claim, citations: record.citations } : fact
  })

  // Facts arrived for the source being extracted: it is done.
  const extractingFacts = extracting ? factsOf(extracting.id).length : 0
  React.useEffect(() => {
    if (extracting && extractingFacts > extracting.facts) {
      setExtracting(null)
      toast({ title: 'Facts extracted', description: 'Each one cites the lines it rests on.', tone: 'success' })
    }
  }, [extracting, extractingFacts])

  const pages = useVaultEntry(selected?.id ?? null)
  const loaded = pages.data?.pages ?? []
  const first = loaded[0]
  const page: VaultEntryPage | null = first
    ? { ...first, content: first.content === null ? null : loaded.map((p) => p.content ?? '').join('') }
    : null
  const fileKind = selected ? fileKindOf(selected.media_type) : null
  const file = useVaultFile(selected?.id ?? '', Boolean(selected && fileKind && (selected.available || hasTrackedFile(selected))))

  const upload = useUploadVaultSource()
  const uploadFile = useUploadVaultFile()
  const distil = useDistilVaultSource()
  const resolve = useResolveContradiction()
  const closeReport = useCloseVaultReport()
  const reviewReport = useReviewVaultReport()
  const updateSettings = useUpdateVaultSettings()
  const archivedSources = useArchivedVaultSources()
  const editSource = useEditVaultSource()
  const replaceFile = useReplaceVaultFile()
  const archiveSource = useArchiveVaultSource()
  const restoreSource = useRestoreVaultSource()

  if (isNoVault(map.error) || isNoVault(settings.error)) {
    return (
      <div className="vault-state" data-testid="vault-none">
        <Icon name="library" size={20} />
        <p>This Hub has no vault yet. It arrives when the Hub is restarted on a version that has one.</p>
      </div>
    )
  }
  if (map.error) {
    return (
      <div className="vault-state" role="alert">
        <Icon name="alert_triangle" size={20} />
        <p>{readableApiError(map.error, "Could not read this project's vault.")}</p>
      </div>
    )
  }
  if (!map.data) {
    return (
      <div className="vault-state">
        <LoadingThread label="Loading the vault" />
      </div>
    )
  }

  // A Hub that predates the facts' uses answers 404: the library is shown as it was, not an
  // Overview that cannot say which facts matter.
  const uses: FactUses | undefined = isNoVault(factUses.error)
    ? undefined
    : factUses.error
      ? { state: 'error', message: readableApiError(factUses.error, 'Could not read which facts the specs name.') }
      : factUses.data
        ? { state: 'ready', uses: factUses.data.uses }
        : { state: 'loading' }

  // A Hub that predates lesson items answers 404: no Lessons filter. A failed read is said, never
  // shown as an empty list (P19).
  const lessons: LessonsData | undefined = isNoVault(lessonsQuery.error)
    ? undefined
    : lessonsQuery.error
      ? {
          state: 'error',
          message: readableApiError(lessonsQuery.error, "Could not read this project's lessons."),
          retry: () => void lessonsQuery.refetch(),
        }
      : lessonsQuery.data
        ? { state: 'ready', lessons: lessonsQuery.data }
        : { state: 'loading' }

  // A Hub that predates the index answers 404: no Agents' index view. A failed read is said, never
  // shown as an empty list. Each change answers with the refusal's own words, and the read is
  // fetched again so the view shows what the next turn carries.
  const indexRead: VaultIndexRead = indexQuery.error
    ? { state: 'error', message: readableApiError(indexQuery.error, 'The Hub could not read it.') }
    : indexQuery.data
      ? { state: 'ready', index: indexQuery.data }
      : { state: 'loading' }
  const act = async (change: Parameters<typeof changeIndex.mutateAsync>[0], fallback: string): VaultIndexResult => {
    try {
      return { index: await changeIndex.mutateAsync(change) }
    } catch (error) {
      return { error: readableApiError(error, fallback) }
    }
  }
  const index = isNoVault(indexQuery.error) ? undefined : (
    <VaultIndexView
      read={indexRead}
      onRetry={() => void indexQuery.refetch()}
      onOpen={(id) => open(id)}
      onPin={(entryId) => act({ op: 'pin', entryId }, 'Could not pin that lesson.')}
      onUnpin={(entryId) => act({ op: 'unpin', entryId }, 'Could not unpin that lesson.')}
      onKeepOut={(entryId) => act({ op: 'keep_out', entryId }, 'Could not keep that lesson out.')}
      onLetBackIn={(entryId) => act({ op: 'let_back_in', entryId }, 'Could not let that lesson back in.')}
      onSize={(size: VaultIndexSize) => act({ op: 'size', size }, 'Could not change the size.')}
    />
  )

  const typed = query.trim()
  const text: TextSearch | undefined = !typed
    ? undefined
    : typed.length < 2
      ? // The Hub searches text from two characters; one is matched against names and claims only.
        { state: 'ready', hits: [] }
      : typed !== asked || textSearch.isPending
        ? { state: 'searching' }
        : textSearch.error
          ? {
              state: 'error',
              message: isNoVault(textSearch.error)
                ? 'This Hub cannot search inside documents yet.'
                : readableApiError(textSearch.error, 'Could not search inside documents.'),
            }
          : { state: 'ready', hits: textSearch.data ?? [] }

  /** Open a source, or a fact: under its source with it marked, or on its own when its source is
   *  not in the map. */
  const open = (id: string | null) => {
    const fact = id ? entries.find((entry) => entry.id === id && isFact(entry)) : undefined
    const source = fact ? (fact.sources ?? []).find((s) => entries.some((e) => e.id === s && !isFact(e))) : undefined
    setSelectedId(source ?? id)
    setFocusFactId(source ? (fact?.id ?? null) : null)
  }

  // A side's source is shown by name, never by id.
  const named = (list: VaultContradiction[]): VaultContradiction[] =>
    list.map((c) => ({
      ...c,
      sides: c.sides.map((side) => ({
        ...side,
        source: side.source ? (entries.find((e) => e.id === side.source)?.name ?? null) : null,
      })),
    }))

  const notices = [
    contradictions.error && !isNoVault(contradictions.error)
      ? readableApiError(contradictions.error, "Could not read this project's contradictions.")
      : null,
    reports.error && !isNoVault(reports.error) ? readableApiError(reports.error, "Could not read this project's reports.") : null,
    archivedSources.error && !isNoVault(archivedSources.error)
      ? readableApiError(archivedSources.error, "Could not read this project's archived sources.")
      : null,
  ].filter((n): n is string => Boolean(n))

  /** A change is saved at once; when the Hub says the facts are stale or are being drawn again, the
   *  toast carries its sentence and the map is watched for the new facts. */
  const changed = (title: string, answer: { note?: string; stale?: boolean }) => {
    watch()
    toast({ title, description: answer.note, tone: answer.stale ? 'neutral' : 'success' })
  }

  const edit = async (id: string, content: string, version: string): Promise<{ error: string } | void> => {
    try {
      changed('Saved', await editSource.mutateAsync({ sourceId: id, content, version }))
    } catch (error) {
      return { error: readableApiError(error, 'Could not save that change.') }
    }
  }

  const replace = async (id: string, file: File): Promise<{ error: string } | void> => {
    const mediaType = vaultFileMediaType(file)
    if (!mediaType) return { error: 'Replace a PDF or image with a PDF or image.' }
    try {
      changed('File replaced', await replaceFile.mutateAsync({ sourceId: id, file, mediaType }))
    } catch (error) {
      return { error: readableApiError(error, 'Could not replace that file.') }
    }
  }

  const archive = async (id: string): Promise<{ error: string } | void> => {
    try {
      await archiveSource.mutateAsync(id)
      setSelectedId(null)
      toast({ title: 'Archived', description: 'Profiles no longer see it. Restore it from the archived list.', tone: 'success' })
    } catch (error) {
      return { error: readableApiError(error, 'Could not archive that source.') }
    }
  }

  const restore = async (id: string): Promise<{ error: string } | void> => {
    try {
      await restoreSource.mutateAsync(id)
      toast({ title: 'Restored', tone: 'success' })
    } catch (error) {
      return { error: readableApiError(error, 'Could not restore that source.') }
    }
  }

  const add = async (input: VaultAddInput): Promise<VaultAddResult | void> => {
    if (input.kind === 'text') {
      try {
        const entry = await upload.mutateAsync({
          name: input.name,
          type: input.type as VaultType,
          content: input.content,
          visibility: input.visibility,
          ...(input.dated ? { dated: input.dated } : {}),
        })
        open(entry.id)
        watch()
        toast({ title: `Added “${entry.name}”`, tone: 'success', description: 'Profiles see it in their next run.' })
      } catch (error) {
        return { error: readableApiError(error, 'Could not add that source.') }
      }
      return
    }
    const added: VaultEntry[] = []
    const refused: Array<{ file: File; reason: string }> = []
    for (const one of input.files) {
      const path = (one as File & { webkitRelativePath?: string }).webkitRelativePath || one.name
      // The folder path stays in the name, so the library can group by it.
      const name = path.replace(/\.[^./]+$/, '')
      const mediaType = vaultFileMediaType(one)
      const unsupported = vaultFileRefusal(one)
      if (unsupported) {
        refused.push({ file: one, reason: unsupported })
        continue
      }
      const type = (input.typeChosen ? input.type : mediaType ? 'document' : 'transcript') as VaultType
      const fields = { name, type, visibility: input.visibility, ...(input.dated ? { dated: input.dated } : {}) }
      try {
        if (mediaType) {
          added.push(await uploadFile.mutateAsync({ ...fields, file: one, mediaType }))
        } else {
          let content: string
          try {
            content = await one.text()
          } catch {
            refused.push({ file: one, reason: 'it could not be read as text' })
            continue
          }
          added.push(await upload.mutateAsync({ ...fields, content }))
        }
      } catch (error) {
        refused.push({ file: one, reason: readableApiError(error, 'the Hub refused it') })
      }
    }
    if (added.length) {
      open(added[added.length - 1]!.id)
      watch()
      toast({
        title: added.length === 1 ? `Added “${added[0]!.name}”` : `Added ${added.length} files`,
        tone: 'success',
        description: 'Profiles see them in their next run.',
      })
    }
    if (refused.length) {
      return {
        error:
          refused.length === 1
            ? `${refused[0]!.file.name}: ${refused[0]!.reason}`
            : `${refused.length} files were not added: ${refused.map((r) => `${r.file.name} (${r.reason})`).join('; ')}`,
        keep: refused.map((r) => r.file),
      }
    }
  }

  return (
    <VaultLibrary
      status={<VaultDistillationStatus />}
      uses={uses}
      index={index ? { view: index } : undefined}
      textSearch={text}
      onQueryChange={setQuery}
      entries={entries}
      settings={settings.data ?? NO_SETTINGS}
      settingsError={settings.error ? readableApiError(settings.error, "Could not read the vault's settings.") : null}
      selectedId={selectedId}
      onSelect={open}
      page={page}
      facts={facts}
      contradictions={named(contradictions.data ?? [])}
      reports={reports.data ?? []}
      notices={notices}
      extractingId={distil.isPending ? distil.variables : (extracting?.id ?? null)}
      onAdd={add}
      archived={archivedSources.data?.sources ?? []}
      onEdit={edit}
      onReplaceFile={replace}
      onArchive={archive}
      onRestore={restore}
      onExtractFacts={(id) =>
        distil.mutate(id, {
          onSuccess: () => {
            setExtracting({ id, facts: factsOf(id).length })
            watch()
            toast({
              title: 'Extracting facts in the background',
              description: 'They appear under the source as they are written.',
            })
          },
          onError: (error) =>
            toast({ title: 'Could not extract facts', description: readableApiError(error, 'The Hub refused.'), tone: 'error' }),
        })
      }
      onResolve={async (id, stands, note) => {
        try {
          await resolve.mutateAsync({ id, stands, note })
          toast({ title: stands ? 'Recorded which fact holds' : 'Recorded that neither holds', description: 'Saved as a decision in the vault.', tone: 'success' })
        } catch (error) {
          return { error: readableApiError(error, 'Could not record that decision.') }
        }
      }}
      onCloseReport={async (id, note) => {
        try {
          await closeReport.mutateAsync({ id, note })
          toast({ title: 'Report closed', tone: 'success' })
        } catch (error) {
          return { error: readableApiError(error, 'Could not close that report.') }
        }
      }}
      onReviewReport={async (id) => {
        try {
          await reviewReport.mutateAsync(id)
          // The answer lands when the review finishes: keep re-reading, as after an upload (F842).
          watch()
        } catch (error) {
          return { error: readableApiError(error, 'Could not look into this report.') }
        }
      }}
      lessons={lessons}
      lessonFilter={lessonFilter}
      onLessonFilter={onLessons}
      onOpenManager={onOpenManager}
      onRetireLesson={async (id, reason) => {
        try {
          await retireLesson.mutateAsync({ lessonId: id, reason })
        } catch (error) {
          return { error: readableApiError(error, 'Could not retire that lesson.') }
        }
      }}
      onSaveSettings={async (next) => {
        const current = settings.data
        // Only what changed: the two are independent settings.
        const change = {
          ...(current?.default_visibility !== next.default_visibility ? { default_visibility: next.default_visibility } : {}),
          ...((current?.private_location ?? null) !== next.private_location ? { private_location: next.private_location } : {}),
        }
        if (!Object.keys(change).length) return
        try {
          await updateSettings.mutateAsync(change)
          toast({ title: 'Vault storage saved', tone: 'success' })
        } catch (error) {
          return { error: readableApiError(error, 'Could not save that change.') }
        }
      }}
      reader={{
        hasMore: pages.hasNextPage,
        loadingMore: pages.isFetchingNextPage,
        onLoadMore: () => void pages.fetchNextPage(),
        error: pages.error ? readableApiError(pages.error, 'Could not read this entry.') : null,
        fileError: file.error ? readableApiError(file.error, 'Could not load this file.') : null,
        file: file.url && fileKind ? { kind: fileKind, url: file.url } : null,
        focusFactId,
      }}
      now={new Date()}
    />
  )
}
