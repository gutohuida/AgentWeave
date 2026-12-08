import { fireEvent, render, screen, waitFor, within } from '@testing-library/react'
import { beforeEach, describe, expect, it, vi } from 'vitest'
import type { VaultIndex } from '@/api/vault'
import { renderTurnSection } from '@/components/vault/vaultIndexModel'
import { VaultIndexView } from '@/components/vault/VaultIndexView'
import { useToastStore } from '@/lib/toast'

/** every-turn-carries-a-small-vault-index FR-3, FR-13, FR-17, FR-20, FR-21: the index view. */

const line = (id: string, rule: string) => ({ entry_id: id, line: `When editing x.py: ${rule}` })
const INDEX: VaultIndex = {
  size: 'small',
  capacity: 3,
  pinned: [line('src-pin', 'Pinned rule.')],
  ranked: [{ ...line('src-a', 'Ranked A.'), score: 3.5 }, { ...line('src-b', 'Ranked B.'), score: 2 }],
  did_not_fit: [{ ...line('src-c', 'Left out C.'), score: 1 }],
  held_out: [{ ...line('src-h', 'Held H.'), score: 4 }],
  room: 2,
}

function view(over: Partial<React.ComponentProps<typeof VaultIndexView>> = {}) {
  const ok = async () => ({ index: INDEX })
  const props = { onPin: vi.fn(ok), onUnpin: vi.fn(ok), onSize: vi.fn(ok), onKeepOut: vi.fn(ok), onLetBackIn: vi.fn(ok), ...over }
  render(<VaultIndexView read={{ state: 'ready', index: INDEX }} {...props} />)
  return props
}

describe('VaultIndexView', () => {
  beforeEach(() => useToastStore.setState({ items: [] }))

  it('shows the size choices with counts, the groups and the score tooltip', () => {
    view()
    expect(screen.getByText('Small · 3 lessons')).toBeTruthy()
    expect(screen.getByText('Medium · 7 lessons')).toBeTruthy()
    expect(screen.getByText('Large · 16 lessons')).toBeTruthy()
    expect(screen.getByTestId('vault-index-pinned').textContent).toContain('Pinned rule.')
    expect(screen.getByTestId('vault-index-ranked').textContent).toContain('3.5')
    expect(screen.getByTestId('vault-index-did-not-fit').textContent).toContain('Left out C.')
    expect(screen.getByTestId('vault-index-kept-out').textContent).toContain('Held H.')
    expect(screen.getByTestId('vault-index-score-src-a').textContent).toContain('approved work')
  })

  it('pins with the line as a turn carries it and the room left, and shows the route refusal', async () => {
    const onPin = vi.fn(async () => ({ error: 'The index is full: unpin one first.' }))
    view({ onPin })
    fireEvent.click(screen.getByTestId('vault-index-pin-src-c'))
    const dialog = await screen.findByTestId('vault-index-pin-dialog')
    expect(dialog.textContent).toContain('- When editing x.py: Left out C. (src-c)')
    expect(screen.getByTestId('vault-index-pin-room').textContent).toBe('2 more can be pinned.')
    fireEvent.click(screen.getByTestId('vault-index-pin-confirm'))
    await waitFor(() => expect(screen.getByTestId('vault-index-pin-refusal').textContent).toContain('index is full'))
    expect(onPin).toHaveBeenCalledWith('src-c')
  })

  it('unpins at once and keeps out at once with an Undo that lets it back in', async () => {
    const props = view()
    fireEvent.click(screen.getByTestId('vault-index-unpin-src-pin'))
    await waitFor(() => expect(props.onUnpin).toHaveBeenCalledWith('src-pin'))
    await waitFor(() => expect(useToastStore.getState().items.some((t) => t.title === 'Unpinned' && !t.action)).toBe(true))
    fireEvent.click(screen.getByTestId('vault-index-keep-out-src-a'))
    await waitFor(() => expect(props.onKeepOut).toHaveBeenCalledWith('src-a'))
    const toast = useToastStore.getState().items.find((t) => t.title === 'Kept out of the index')
    expect(toast?.action?.label).toBe('Undo')
    toast?.action?.onClick()
    expect(props.onLetBackIn).toHaveBeenCalledWith('src-a')
    fireEvent.click(screen.getByTestId('vault-index-let-in-src-h'))
    await waitFor(() => expect(props.onLetBackIn).toHaveBeenCalledWith('src-h'))
  })

  it('shows a keep-out refusal on its row and the size refusal', async () => {
    const props = view({
      onKeepOut: vi.fn(async () => ({ error: 'It is pinned: unpin it first.' })),
      onSize: vi.fn(async () => ({ error: 'Pins exceed that size.' })),
    })
    fireEvent.click(screen.getByTestId('vault-index-keep-out-src-b'))
    const row = screen.getByTestId('vault-index-row-src-b')
    await waitFor(() => expect(within(row).getByRole('alert').textContent).toContain('unpin it first'))
    fireEvent.click(screen.getByText('Medium · 7 lessons'))
    await waitFor(() => expect(screen.getByTestId('vault-index-size-refusal').textContent).toContain('Pins exceed'))
    expect(props.onSize).toHaveBeenCalledWith('medium')
  })

  it('names all three ways a lesson is promoted on day one', () => {
    const empty: VaultIndex = { size: 'medium', capacity: 7, pinned: [], ranked: [], did_not_fit: [], held_out: [], room: 7 }
    render(<VaultIndexView read={{ state: 'ready', index: empty }} onPin={vi.fn()} onUnpin={vi.fn()} onSize={vi.fn()} onKeepOut={vi.fn()} onLetBackIn={vi.fn()} />)
    const text = screen.getByTestId('vault-index-empty').textContent ?? ''
    expect(text).toContain('repeats in two builds')
    expect(text).toContain('a failed check backs it')
    expect(text).toContain('approved work in two builds')
  })

  it('renders the turn section line for line as vault.render_turn_index does', () => {
    // The same text is asserted in hub/tests/test_vault_turn_index.py.
    expect(renderTurnSection({ ...INDEX, pinned: [line('src-pin', 'P.')], ranked: [] })).toBe(
      [
        '### Knowledge vault',
        '- When editing x.py: P. (src-pin)',
        '- Search the vault with vault_search, read an entry with vault_read, browse it with vault_map.',
      ].join('\n'),
    )
  })

  it('shows a refused let-back-in from the Undo', async () => {
    const props = view({ onLetBackIn: vi.fn(async () => ({ error: 'Not kept out.' })) })
    fireEvent.click(screen.getByTestId('vault-index-keep-out-src-a'))
    await waitFor(() => expect(props.onKeepOut).toHaveBeenCalled())
    useToastStore.getState().items.find((t) => t.title === 'Kept out of the index')?.action?.onClick()
    await waitFor(() => expect(within(screen.getByTestId('vault-index-row-src-a')).getByRole('alert').textContent).toContain('Not kept out'))
  })
})
