import type { VaultIndex, VaultIndexLine, VaultIndexSize } from '@/api/vault'

/** The words and rules of the agents' index view (`VaultIndexView`). */

export const INDEX_SIZES: ReadonlyArray<{ value: VaultIndexSize; lessons: number; label: string }> = [
  { value: 'small', lessons: 3, label: 'Small' },
  { value: 'medium', lessons: 7, label: 'Medium' },
  { value: 'large', lessons: 16, label: 'Large' },
]

/** The line every turn ends its section with. */
export const INDEX_TOOL_LINE = 'Search the vault with vault_search, read an entry with vault_read, browse it with vault_map.'

export const SCORE_MEANS =
  'Counts the builds in which builders named this lesson in approved work, plus the builds it repeated in. Older use counts half every 30 days.'

/** The section as a turn carries it, line for line. */
export function renderTurnSection(index: VaultIndex): string {
  const lines = [...index.pinned, ...index.ranked].map((l) => `- ${turnLine(l)}`)
  return ['### Knowledge vault', ...lines, `- ${INDEX_TOOL_LINE}`].join('\n')
}

export function turnLine(l: VaultIndexLine): string {
  return `${l.line} (${l.entry_id})`
}

