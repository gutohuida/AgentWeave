/** Whose fault a send-back was, in the operator's words (`every-send-back-says-whose-fault-it-was`).
 *  The Hub stores short names; none of them is shown on screen as it is stored. */
export const FAULT_SIDE_OPTIONS: { value: string; label: string; hint: string }[] = [
  { value: 'work', label: 'The builder’s work', hint: 'The change itself was wrong or incomplete.' },
  { value: 'spec', label: 'The specification', hint: 'What it was built against was unclear or wrong.' },
  { value: 'harness', label: 'The checks or tools', hint: 'Checks, tools or the environment failed it.' },
  { value: 'merge', label: 'A conflict with other work', hint: 'Main moved under the work.' },
  { value: 'paperwork', label: 'Evidence or records only', hint: 'The work is right; the paperwork was not.' },
]

const SIDE_LABEL: Record<string, string> = {
  work: 'Builder’s fault',
  spec: 'Specification’s fault',
  harness: 'Checks or tools’ fault',
  merge: 'Conflict with other work',
  paperwork: 'Paperwork only',
  pending: 'Not yet decided',
}

const DECIDER_LABEL: Record<string, string> = {
  rule: 'the Hub’s rule',
  reviewer: 'the reviewer',
  classifier: 'the classifier',
  operator: 'you',
  backfill: 'the backfill',
  builder: 'the builder',
}

export function sideLabel(side: string): string {
  return SIDE_LABEL[side] ?? 'Not yet decided'
}

export function deciderLabel(decidedBy: string): string {
  return DECIDER_LABEL[decidedBy] ?? 'someone'
}
