/** The CI check names typed into the project's settings, one per line (F1218). A GitHub check
 *  name may itself contain a comma (a matrix job is `test (ubuntu-latest, 3.11)`), so only a line
 *  break separates two names; blank lines and surrounding spaces are dropped, and a name listed
 *  twice is kept once. */
export function checkNamesOf(text: string): string[] {
  const names = text
    .split(/\r?\n/)
    .map((name) => name.trim())
    .filter(Boolean)
  return [...new Set(names)]
}
