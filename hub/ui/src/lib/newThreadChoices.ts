// What the new conversation screen remembers per project: the agent, the composer's overrides
// (model, effort, permissions) and whether Explore is armed for the unsent message. The typed text
// is not here: it stays in the per-agent draft store (composerDrafts.ts), and the remembered agent
// decides which of those drafts shows, so the two cannot disagree about who is on screen.
// Same bounded persistence as composerDrafts.ts: unreadable storage reads as nothing remembered,
// and a write failure is swallowed so the screen keeps working without it.

const STORAGE_KEY = 'aw.newThread.choices.v1'

export interface NewThreadChoices {
  agent: string | null
  overrides: Record<string, string>
  explore: boolean
}

const NOTHING: NewThreadChoices = { agent: null, overrides: {}, explore: false }

function readAll(): Record<string, unknown> {
  try {
    const raw = localStorage.getItem(STORAGE_KEY)
    if (!raw) return {}
    const parsed = JSON.parse(raw) as unknown
    if (typeof parsed !== 'object' || parsed === null || Array.isArray(parsed)) return {}
    return parsed as Record<string, unknown>
  } catch {
    return {}
  }
}

function stringMap(value: unknown): Record<string, string> {
  if (typeof value !== 'object' || value === null || Array.isArray(value)) return {}
  return Object.fromEntries(
    Object.entries(value as Record<string, unknown>).filter(
      (entry): entry is [string, string] => typeof entry[1] === 'string',
    ),
  )
}

export function getNewThreadChoices(projectId: string): NewThreadChoices {
  const stored = readAll()[projectId]
  if (typeof stored !== 'object' || stored === null) return NOTHING
  const record = stored as Record<string, unknown>
  return {
    agent: typeof record.agent === 'string' && record.agent ? record.agent : null,
    overrides: stringMap(record.overrides),
    explore: record.explore === true,
  }
}

export function setNewThreadChoices(projectId: string, choices: NewThreadChoices): void {
  const all = readAll()
  all[projectId] = choices
  try {
    localStorage.setItem(STORAGE_KEY, JSON.stringify(all))
  } catch {
    // Best-effort, as for drafts.
  }
}
