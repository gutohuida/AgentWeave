import { describe, it, expect } from 'vitest'
// @ts-expect-error Vitest runs in Node; the browser bundle never includes this test.
import { readFileSync } from 'node:fs'

// At a 960px window the build view sits in a ~410px container beside the Spec tab's list. Its
// five totals stood in one row, leaving the Cost tile a 57.6px dd: a partial spend figure's
// headline ("33.3K tokens") shrank to 0px beside its "partial" mark. In the task row the cost
// figure overflowed its column onto the send-backs count, reading "033.3K tokens" (SSEHS-8's
// narrow pass, FR-13). jsdom computes no layout, so this reads the rules that decide it; the
// browser measurement is in testbed/spend-units-drive/SSEHS-9.
const css = readFileSync('src/styles/builds.css', 'utf8')

/** The body of the `@container (max-width: <px>)` block. */
function containerBlock(px: number): string {
  const start = css.indexOf(`@container (max-width: ${px}px) {`)
  if (start < 0) return ''
  let depth = 0
  for (let i = css.indexOf('{', start); i < css.length; i++) {
    if (css[i] === '{') depth++
    else if (css[i] === '}' && --depth === 0) return css.slice(css.indexOf('{', start) + 1, i)
  }
  return ''
}

function rule(source: string, selector: string): string {
  const escaped = selector.replace(/[.*+?^${}()|[\]\\]/g, '\\$&')
  const match = source.match(new RegExp(`(?:^|\\n)\\s*${escaped}\\s*\\{([^}]*)\\}`))
  return match ? match[1] : ''
}

describe('a build view spend figure keeps its room when the view is narrow', () => {
  it('wraps the totals so the Cost tile is wider than one fifth of the view', () => {
    const narrow = containerBlock(920)
    expect(rule(narrow, '.aw-bv-figures')).toMatch(/grid-template-columns:\s*repeat\(6,/)
    expect(rule(narrow, '.aw-bv-figure')).toMatch(/grid-column:\s*span 2/)
    expect(rule(narrow, '.aw-bv-figure:nth-child(2)')).toMatch(/grid-column:\s*span 4/)
  })

  it('holds a row figure inside its own column instead of painting over the one beside it', () => {
    const cell = rule(css, '.aw-bv-row > .aw-bv-num')
    expect(cell).toMatch(/max-width:\s*100%/)
    expect(cell).toMatch(/min-width:\s*0/)
    expect(cell).toMatch(/overflow:\s*clip/)
  })

  it('gives the cost two columns on the narrowest row and starts the send-backs count at its label', () => {
    const narrowest = containerBlock(600)
    expect(rule(narrowest, '.aw-bv-row')).toMatch(/'\.\s+runs sb cost cost changed'/)
    expect(narrowest).toMatch(/\.aw-bv-row > :nth-child\(7\)[^{]*\{\s*justify-self:\s*start/)
  })
})
