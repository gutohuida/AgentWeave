import * as React from 'react'
import { useQueryClient } from '@tanstack/react-query'
import { localDayStart, type OverviewBody, type OverviewNeed } from '@/api/overview'
import { NeedsScreen } from '@/components/overview/NeedsScreen'
import { toast } from '@/lib/toast'
import { PROJECT_ID } from '../fixtures'

// mock state: one need of every kind as `GET /overview` returns them, ranked, with the Hub's
// dismissable flags. There is no Hub behind the mock, so each act is refused and says so on its row.
const at = (minutes: number) => new Date(Date.now() - minutes * 60_000).toISOString()
const need = (n: Partial<OverviewNeed> & Pick<OverviewNeed, 'id' | 'kind' | 'title' | 'action' | 'target'>): OverviewNeed => ({
  rank: 1,
  agent: null,
  waiting_since: at(30),
  dismissable: false,
  ...n,
})
const NEEDS: OverviewNeed[] = [
  need({ id: 'main', kind: 'main', title: 'master fails hub-tests after the last landing', action: 'Open checks', waiting_since: at(95), target: { type: 'check', id: null } }),
  need({ id: 'merge-task-1', kind: 'merge', agent: 'Developer', title: '“Port the lexer” was approved but did not land', action: 'Try again', waiting_since: at(80), target: { type: 'task', id: 'task-1' } }),
  need({ id: 'stall-st1', kind: 'stall', agent: 'QA', title: 'Checks have not judged this task for 2 hours', action: 'Open', waiting_since: at(70), dismissable: true, target: { type: 'task', id: 'task-2' } }),
  need({ id: 'stall-st2', kind: 'stall', title: 'The loop stopped picking up its queue', action: 'Open', waiting_since: at(65), dismissable: true, target: { type: 'none', id: null } }),
  need({ id: 'question-q1', kind: 'question', agent: 'Architect', title: 'Should the page keep the list order after a dismiss?', action: 'Answer', waiting_since: at(40), dismissable: true, target: { type: 'thread', id: 'q1', conversation_id: 'conv-1' } }),
  need({ id: 'review-task-3', kind: 'review', agent: 'Developer', title: 'Needs you page with dismiss', action: 'Review', waiting_since: at(30), target: { type: 'task', id: 'task-3' } }),
  need({ id: 'permission-p1', kind: 'permission', agent: 'Developer', title: 'Developer asks to use Bash', action: 'Allow or deny', waiting_since: at(12), dismissable: true, target: { type: 'permission', id: 'p1', conversation_id: 'conv-2' } }),
  need({ id: 'check-hub-tests', kind: 'check', title: 'hub-tests could not run', action: 'Open checks', waiting_since: at(9), target: { type: 'check', id: 'hub-tests' } }),
  need({ id: 'offer-spec/roadmap/spec.json#s2', kind: 'offer', agent: 'Architect', title: 'Draft the next slice: Overview tiles', action: 'Draft', waiting_since: null, dismissable: true, target: { type: 'spec', id: null, path: 'spec/roadmap/spec.json' } }),
  need({ id: 'reopening-b1', kind: 'reopening', title: 'Every Overview control was reopened after it finished', action: 'Open the build', waiting_since: at(5), dismissable: true, target: { type: 'build', id: 'b1' } }),
  need({ id: 'main_moved-n1', kind: 'main_moved', title: 'master moved outside the Hub', action: 'Mark seen', waiting_since: at(2), dismissable: true, target: { type: 'setting', id: 'n1' } }),
]

function body(empty: boolean): OverviewBody {
  return {
    generated_at: at(0),
    visit: null,
    needs: empty ? [] : NEEDS,
    running: [],
    finished: [],
    spend: { days: [], token_budget: null },
    main: { state: 'green', branch: 'master', held_landings: 0, fails_on_main: 0, flaky: 0, detail: null },
    builds: [],
    note: null,
    note_writing: false,
    note_last_attempt: null,
  }
}

/** The Needs you page fed every kind (`#tab/needs`; `?state=quiet` shows it empty). */
export default function Needs() {
  const empty = new URLSearchParams(window.location.hash.split('?')[1] ?? '').get('state') === 'quiet'
  const client = useQueryClient()
  React.useState(() => client.setQueryData(['project', PROJECT_ID, 'overview', localDayStart()], body(empty)))
  const say = (where: string) => toast({ title: `Would open ${where}` })
  return <NeedsScreen onNavigate={(page) => say(page)} onOpenConversation={(agent) => say(`${agent}'s thread`)} />
}
