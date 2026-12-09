"""The vault note on what the project's data means, and its traps.

`ask-any-agent-for-a-dashboard-and-get-one-that-stays`, FR-8: every project's vault holds it
before any dashboard tool is first called, including projects registered before this shipped,
and it is never overwritten once agents have added to it. It is seeded at Hub startup for every
registered project and whenever a project is opened or created, under one fixed id
(`NOTE_ID`), so the dashboard tools' guidance can name it and a second seeding finds it there.
The text below is only the starting point: agents append what they learn with `vault_append`.

It is a private source at the project's private vault location, with no stub under `knowledge/`
(`vault.seed_source`): seeding never writes into the project's folder, so opening a folder still
writes only `.agentweave/` and a new project's first commit stays clean.
"""

from __future__ import annotations

import asyncio
import logging
from pathlib import Path
from typing import Any, Dict, Optional, Tuple

from sqlalchemy import select
from sqlalchemy.ext.asyncio import AsyncSession

from . import vault

logger = logging.getLogger(__name__)

#: The same in every project: `src-` and the first 12 hex digits of
#: sha256("agentweave:what-the-data-means").
NOTE_ID = "src-27723331ae1d"
NOTE_NAME = "What the project's data means, and its traps"

#: How the dashboard tools' guidance names the note.
GUIDANCE = (
    f'Before writing a query, read the vault note `{NOTE_ID}` ("{NOTE_NAME}") with '
    "`vault_read`: it says what the data means and its traps. When you find another trap, add it "
    "with `vault_append`."
)

#: The vault's use funnel per entry (`agents-can-search-and-navigate-the-vault` FR-10): how often a
#: search showed it, how often the same run read it afterwards, how many requirements cite it. The
#: note quotes it, and the tests run it as quoted.
FUNNEL_QUERY = """with shown as (  -- one row per entry per search that showed it
  select s.id as search_id, s.run_id, s.at, j.value as entry_id
  from vault_searches s, json_each(s.shown_ids) j),
cited as (  -- active requirements citing each fact
  select j.value as entry_id, count(distinct q.id) as n
  from spec_requirements q, json_each(q.facts) j
  where q.state = 'active'
  group by j.value)
select sh.entry_id as "Entry",
       count(distinct sh.search_id) as "Shown",
       count(distinct r.id) as "Read after search",
       coalesce(c.n, 0) as "Cited by requirements"
from shown sh
left join vault_reads r
  on r.run_id = sh.run_id and r.entry_id = sh.entry_id and r.at > sh.at
left join cited c on c.entry_id = sh.entry_id
group by sh.entry_id
order by 2 desc, 1
limit 50"""

#: The funnel per spec document (`spec-turns-get-the-vault-entries-their-document-needs` FR-7):
#: searches made in runs of the document's conversations, entries they showed, how many of those
#: a later read in the same run followed, and facts its active requirements cite. The note quotes
#: it, and the tests run it as quoted.
DOCUMENT_FUNNEL_SECTION = "Worked query: the vault funnel per spec document"
DOCUMENT_FUNNEL_QUERY = """with shown as (  -- one row per entry per search; a search has one run, a run one conversation
  select s.id as search_id, s.run_id, s.at, j.value as entry_id, c.spec_document_id as document_id
  from vault_searches s
  join runs r on r.id = s.run_id
  join conversations c on c.id = r.conversation_id
  join json_each(s.shown_ids) j
  where c.spec_document_id is not null),  -- a conversation naming no document counts for none
per_doc as (
  select document_id,
         count(distinct search_id) as searches,
         count(*) as shown,
         sum(exists (select 1 from vault_reads v
                     where v.run_id = shown.run_id and v.entry_id = shown.entry_id
                       and v.at > shown.at)) as read_after
  from shown
  group by document_id),
cited as (  -- distinct facts the document's active requirements cite
  select q.document_id, count(distinct j.value) as n
  from spec_requirements q, json_each(q.facts) j
  where q.state = 'active'
  group by q.document_id)
select d.path as "Document",
       coalesce(p.searches, 0) as "Searches",
       coalesce(p.shown, 0) as "Shown",
       coalesce(p.read_after, 0) as "Read after search",
       coalesce(c.n, 0) as "Cited facts"
from spec_documents d
left join per_doc p on p.document_id = d.id
left join cited c on c.document_id = d.id
order by 2 desc, 1
limit 50"""

#: The pushed-lesson funnel (`each-task-s-briefing-carries-the-few-items-that-matter`, FR-10): per
#: lesson and role, how many runs it was pushed to, how many of those read it, how many named it,
#: for one period. The trap quotes it, and the tests run it as quoted.
#: The send-backs-per-model-by-reason query, too long for its trap (the compact reference carries
#: every trap and must fit one tool result).
SEND_BACKS_BY_REASON_SECTION = "Worked query: send-backs per model by reason"
PUSHED_LESSONS_TRAP = "Pushed lessons: pushed, read and named"
#: Every turn's vault index (`every-turn-carries-a-small-vault-index`, FR-9).
VAULT_INDEX_TRAP = "The vault index each run was shown"
#: The cited facts a briefing listed (`builders-and-reviewers-get-the-facts-their-requirements-cite`).
CITED_FACTS_TRAP = "Pushed cited facts: item_kind fact, and read"
PUSHED_LESSONS_SECTION = "Worked query: pushed lessons, read and named"
PUSHED_LESSONS_QUERY = """with pushes as (  -- each lesson pushed, with the run that received it
  select p.id as push_id, p.lesson_id, p.role,
         coalesce(e.delivered_in_run_id, p.run_id) as run_id
  from context_pushes p
  left join inbound_queue_entries e on e.id = p.entry_id
  where p.outcome = 'pushed' and p.lesson_id is not null
    and p.created_at >= '2026-12-01' and p.created_at < '2027-01-01'),  -- the period
runs_pushed as (  -- one row per lesson per run it reached
  select distinct lesson_id, role, run_id from pushes where run_id is not null)
select rp.lesson_id as "Lesson",
       rp.role as "Role",
       count(*) as "Pushed",
       sum(exists (select 1 from vault_reads r
                   where r.run_id = rp.run_id and r.entry_id = rp.lesson_id)) as "Read",
       sum(exists (select 1 from context_push_uses u join pushes x on x.push_id = u.push_id
                   where u.run_id = rp.run_id and x.lesson_id = rp.lesson_id
                     and u.kind = 'named')) as "Named"
from runs_pushed rp
group by rp.lesson_id, rp.role
order by 3 desc, 1, 2"""

#: The known traps, as (heading, text). The note is seeded with all of them; a note seeded before
#: a trap was added gets that trap appended at the next seeding, never rewritten.
TRAPS: Tuple[Tuple[str, str], ...] = (
    (
        "A send-back rejects every piece of evidence from that commit",
        """When a reviewer sends a task back, the evidence recorded from that commit is rejected together,
not just the piece that was wrong. Counting rejected evidence rows therefore counts send-backs
times the requirements each touched, not defects: a single send-back of a task serving five
requirements reads as five rejections. To count how often work came back, count the send-backs
(`task_transitions` rows with `to_status = 'revision_needed'`), or distinct tasks and commits among
rejected `requirement_evidence` rows (`review_state = 'rejected'`), not the rejected rows.""",
    ),
    (
        "Cost per spec counts its tasks' building and reviewing runs",
        """The cost of a specification document is the cost of every run on its tasks: the builders' runs
and the reviewers' runs alike. Summing only the builder's runs (`runs.agent` = the task's
assignee) understates it, and a task reviewed several times costs more than one built once. Join
`turn_usage` (`api_equivalent_usd_micros`, millionths of a dollar; empty when the run was not
priced, which is not zero) through `runs.task_id` to the document's tasks, whoever ran them. Runs
that touched no task of the document (authoring the spec, chat) are not part of it.""",
    ),
    (
        "A send-back's run is the reviewer's, not the builder's",
        f"""`task_transitions.run_id` is the run that made the move. A move to `revision_needed` is made by
the reviewer, so joining a send-back's `run_id` to `turn_usage.model` gives the reviewer's model,
not the model whose work came back. To attribute a task's send-backs (or any outcome of its
review) to the model that built it, take the model of the run behind the task's latest move to
`completed` (the builder's hand-in), and count the task's moves to `revision_needed` under it.
Keep exactly one row per task: a task sent back was built, and moved to `completed`, more than
once, and joining every one of those moves counts each send-back once per build.

```sql
with built as (  -- one row per task: the model of its latest move to completed
  select tt.task_id, u.model
  from task_transitions tt join turn_usage u on u.run_id = tt.run_id
  where tt.to_status = 'completed'
    and tt.sequence = (select max(l.sequence) from task_transitions l
                       where l.task_id = tt.task_id and l.to_status = 'completed'))
select b.model as "Model", count(*) as "Send-backs"
from task_transitions s join built b on b.task_id = s.task_id
where s.to_status = 'revision_needed' group by b.model
```

Send-backs per model *by reason* is a `stacked_bar`: the worked query is
"{SEND_BACKS_BY_REASON_SECTION}" in the data note `{NOTE_ID}`.

A run's model is in `turn_usage.model` (`runs` has none); `task_transitions.sequence` orders a
task's moves (higher is later).""",
    ),
    (
        "A task's time or cost is the sum of its runs: sum per task before averaging",
        """A task has several runs: every build and every review is its own run, and a task sent back is
built and reviewed again. Averaging over the runs joined to tasks gives the average run, not the
average task. For "how long (or how much) does a task of each kind take", first sum each task's
runs (`group by` the task), then average those per-task totals over the tasks of each kind
(`tasks.spec_task_key`). A run's duration in seconds is
`(julianday(ended_at) - julianday(started_at)) * 86400`; a run with no `ended_at` has not
finished, so leave it out.""",
    ),
    (
        "Subscription Claude is reported but approximate",
        """A turn's dollars come from one of two columns of `turn_usage`: `api_equivalent_usd_micros`, the
figure the harness reported (Claude), and `estimated_usd_micros`, the Hub's estimate priced from
the turn's tokens when it was recorded (Codex, Copilot), with `price_ref` naming the price table
it used. Take `coalesce(api_equivalent_usd_micros, estimated_usd_micros)`; a turn with neither is
unpriced, which is not zero. `worker_invocations` has the same pair (`cost_usd_micros` is its
reported figure) and names its harness in `cli`, where a turn names it in `runner`.

A reported figure is not always money spent. A Claude turn run on a subscription reports what the
same tokens would cost at API prices, so it is exact as a measure of use and approximate as a
bill; `turn_usage.billing` says how it was billed, and NULL (older rows, and Claude worker calls,
which report no init event) is also approximate. Report the dollars as an estimate unless
`billing` says the turn was billed by the API, and never add a subscription turn's dollars to
what was actually paid.""",
    ),
    (
        "Spans, test results, agent output and event logs include archived rows",
        """`trace_spans`, `test_history`, `agent_outputs` and `event_logs` include the project's archived
rows: rows its history settings moved out of the live database after their window are read from
the project's archive, each row once, so a query over months sees the whole history with no
workaround. A row held both live and archived is counted once, with its live content. Only the
archive in the project's current archive folder is read; one left behind by a folder change is
not. When the archive cannot be read (its file is missing or damaged, or a table lacks a column
the live one has), the query answers from live rows and its result's `archive_note` names each
table left out and why; otherwise `archive_note` is null.""",
    ),
    (
        "The vault's use funnel: searches, reads after a search, citations",
        f"""Agents' vault searches are in `vault_searches`, one row per answered search: `agent`, `run_id`,
`query`, `filters` (JSON, only the filters given: `kind`, `type`, `since`, `source`), `shown_ids`
(JSON list of the hit ids shown, in hit order, at most five) and `at`. Each read of an entry's
first page by an agent is a row of `vault_reads` (`entry_id`, `agent`, `run_id`, `at`); a later page
is not. "Read after a search" is not stored: it is a read in the same `run_id` of an id that search
showed, at a later `at`. A read of an entry no search showed (an id the agent already had) is not
one. `vault_fetches` and `vault_readers` hold counts with no run, so they cannot answer it; and
reads and searches made before these tables existed have no row.

Which facts a requirement cites is `spec_requirements.facts` (JSON list of `fct-` ids), written when
the requirement index next reads the document. NULL there means not indexed since the column was
added, not "cites none" (`[]`); a retired requirement still lists `[]`, so count only
`state = 'active'`. Expand the JSON lists with `json_each`, and count distinct searches and reads,
since one entry can be shown by several searches of the same run.

```sql
{FUNNEL_QUERY}
```""",
    ),
    (
        "A send-back's fault side is its latest send_back_faults row",
        """Whose fault a send-back was is not on `task_transitions`: it is in `send_back_faults`, one row
per decision about a send-back, joined by `send_back_faults.transition_id = task_transitions.id`.
`side` is `work` (the builder's change), `spec` (the specification it was built against),
`harness` (the checks, tools or environment), `merge` (a conflict with other work), `paperwork`
(evidence or records only), or `pending` while it awaits a label. `decided_by` is `rule` (the
Hub, where the side is plain, and every `pending`), `reviewer`, `classifier`, `operator`,
`backfill` or `builder`; `contested` is 1 on a builder's contest row, which repeats the side it
contests; `basis` is the sentence or quoted line the side rests on. A side can change (classified,
contested, overruled), and rows are never updated, so the current side is the row with the highest
`sequence` for its `transition_id`; joining every row counts a send-back once per decision. A
send-back recorded before sides existed has no row until it is backfilled.

```sql
with side as (  -- one row per send-back: its latest decision
  select f.transition_id, f.side, f.decided_by, f.contested
  from send_back_faults f
  where f.sequence = (select max(l.sequence) from send_back_faults l
                      where l.transition_id = f.transition_id))
select coalesce(side.side, '(unlabelled)') as "Side",
       sum(side.contested) as "Contested",
       count(*) as "Send-backs"
from task_transitions s left join side on side.transition_id = s.id
where s.to_status = 'revision_needed'
group by 1
order by 3 desc
```""",
    ),
    (
        "task_collisions rows are changes, and declared_files [] means unknown",
        """`task_collisions` is append-only: one row per event, by `kind` (`predicted_overlap`,
`overlap`, `conflict`, `hand_in_refused`, `brought_in`, `deferred`, `note_delivered`). A pair's
row is written again only when its result changed, so count rows as changes, not pairs; a pair's
current state is its newest row (highest `sequence`). `paths` is a JSON list (`json_each`).
`tasks.declared_files` `[]` means unknown, not "touches nothing".""",
    ),
    (
        PUSHED_LESSONS_TRAP,
        f"""A lesson put in a briefing is a `context_pushes` row with `outcome = 'pushed'`, `role` `build`
or `review`; the run that got it is its entry's `inbound_queue_entries.delivered_in_run_id` (its
own `run_id` where `entry_id` is null). Read: a `vault_reads` row for the lesson in that run.
Named: a `context_push_uses` row, the run having written the id in its task notes, an evidence
summary, its checkpoint notes or its verdict. Named is a lower bound on use, not proof. Count runs,
not rows. The worked query, and the detail: "{PUSHED_LESSONS_SECTION}" in the data note `{NOTE_ID}`.""",
    ),
    (
        VAULT_INDEX_TRAP,
        """`vault_index_shows`, per `run_id`: `shown` (`position` 1..N), `left_out` (`reason` `index_full`
or `held_out`), and run-level rows with no `entry_id`: `none` (`reason` `vault_empty` when the
turn carried no section) and `failed`. Count lessons with
`entry_id is not null`; shown then read joins `vault_reads` on `run_id` and `entry_id`.""",
    ),
    (
        CITED_FACTS_TRAP,
        """A `context_pushes` row with `item_kind = 'fact'` is a cited fact, not a lesson: `fact_id`,
`requirement_ids` (JSON), `shown_in_full`, `warning_kind` (null: the fact stands); a `failed` one
has no `fact_id`. Lesson rows have `item_kind` null, so filter on it before counting lessons. A
pushed fact's read is a `context_push_uses` row with `kind = 'read'` (`where = 'vault_read'`),
recorded only for the run it was pushed to; `named` rows count it as for lessons.""",
    ),
)

#: Worked queries too long for a trap, as (heading, text): the note carries them in full, while the
#: dashboard reference carries only the traps, which point here (its compact form has to fit one
#: tool result). A note seeded before one was known gets it appended.
QUERIES: Tuple[Tuple[str, str], ...] = (
    (
        SEND_BACKS_BY_REASON_SECTION,
        """Send-backs per model *by reason* is a `stacked_bar`: keep `group by b.model` and give each reason
(`task_transitions.reason_class`: `defect`, `regression`, `broken-check`, `merge-needed`,
`evidence-only`, `flaky`; empty on older moves) its own column, rather than grouping by the reason
too, which gives long rows that do not stack:

```sql
with built as (  -- one row per task: the model of its latest move to completed
  select tt.task_id, u.model
  from task_transitions tt join turn_usage u on u.run_id = tt.run_id
  where tt.to_status = 'completed'
    and tt.sequence = (select max(l.sequence) from task_transitions l
                       where l.task_id = tt.task_id and l.to_status = 'completed'))
select b.model as "Model",
       sum(s.reason_class = 'defect') as "Defect",
       sum(s.reason_class = 'regression') as "Regression",
       sum(s.reason_class = 'broken-check') as "Broken check",
       sum(s.reason_class = 'merge-needed') as "Merge needed",
       sum(s.reason_class = 'evidence-only') as "Evidence only",
       sum(s.reason_class = 'flaky') as "Flaky",
       sum(s.reason_class is null) as "No reason"
from task_transitions s join built b on b.task_id = s.task_id
where s.to_status = 'revision_needed'
group by b.model
order by count(*) desc
```""",
    ),
    (
        DOCUMENT_FUNNEL_SECTION,
        f"""The vault funnel for each specification document: its searches, the entries they showed, how
many of those were read afterwards in the same run, and the facts its active requirements cite. A
search belongs to one run (`vault_searches.run_id`) and a run to one conversation
(`runs.conversation_id`), whose document is `conversations.spec_document_id`, so a document opened
in several conversations counts each search once. A run whose conversation names no document counts
against none. "Shown" counts entries per search (the same entry shown by two searches is two);
"Read after search" counts those shown entries read later in the same run (`vault_reads.at` after
`vault_searches.at`), so a read before the search is not one. A document with no searches has zeros.

```sql
{DOCUMENT_FUNNEL_QUERY}
```""",
    ),
    (
        PUSHED_LESSONS_SECTION,
        f"""A lesson the Hub put in a build or review briefing (its "Shown because" or "Lessons the builder
was shown" section) is a `context_pushes` row with `outcome = 'pushed'`; `role` is `build` (a
builder's run) or `review` (a reviewer's). Other outcomes are decisions, not pushes: `skipped` (a
matching lesson left out, `reason` says why), `none` and `failed` (the briefing carried no lesson).
A row is keyed by the queue entry its briefing was composed into (`entry_id`), because the entry
exists before any run does: the run that received it is that entry's
`inbound_queue_entries.delivered_in_run_id`, null until it is delivered. A review briefed without
an entry has `entry_id` null and `run_id` set instead. Count runs, not rows: one run can receive a
lesson in two entries.

**Read** is not stored: it is a `vault_reads` row for the lesson's id in the run that received it.
A read in any other run, of the same agent or not, does not count. **Named** is a
`context_push_uses` row (`kind = 'named'`): the run wrote the lesson's id in the task notes it set
(`where = 'task_notes'`), an evidence summary (`evidence`), its checkpoint notes
(`checkpoint_notes`) or, reviewing, its verdict notes (`verdict`). Only an id the run was pushed
counts; commit messages are not scanned. Named is a lower bound on use, not proof: an agent can
follow a lesson without writing its id, and writing the id does not show it was followed (in a
review's verdict it usually marks a lesson *not* followed). Pushes made before these tables existed
have no row.

Per lesson and role for one period (change both dates); for the period's total, drop
`rp.lesson_id` from the select and the `group by`:

```sql
{PUSHED_LESSONS_QUERY}
```""",
    ),
)

#: The worked examples, one per chart kind, as (kind, question, query). Each reads only `tasks` and
#: `runs`, so it draws on any project that has tasks and runs (`dashboards-that-feel-alive-and-
#: draw-right-the-first-time`, FR-8); a note seeded before they were known gets them appended.
EXAMPLES: Tuple[Tuple[str, str, str], ...] = (
    (
        "number",
        "One figure: how many runs this week",
        """select count(*) as "Runs this week"
from runs
where started_at >= date('now', '-6 days')""",
    ),
    (
        "stacked_bar",
        "A breakdown by two labels: runs per agent by status, one column per status",
        """select agent as "Agent",
       sum(status = 'completed') as "Completed",
       sum(status = 'failed') as "Failed",
       sum(status not in ('completed', 'failed')) as "Other"
from runs
group by agent
order by count(*) desc
limit 15""",
    ),
    (
        "line",
        "Change over time: runs per day",
        """select date(started_at) as "Day", count(*) as "Runs"
from runs
group by 1
order by 1""",
    ),
    (
        "bar",
        'A comparison, "X per Y" (cost per task by model, tasks per agent): the cost per task of each model, reported or estimated',
        """with per_task as (  -- sum each task's runs first, then average over tasks
  select r.task_id, u.model,
         sum(coalesce(u.api_equivalent_usd_micros, u.estimated_usd_micros)) as micros
  from turn_usage u join runs r on r.id = u.run_id
  where r.task_id is not null
    and coalesce(u.api_equivalent_usd_micros, u.estimated_usd_micros) is not null
  group by r.task_id, u.model)
select coalesce(model, '(unknown)') as "Model",
       round(avg(micros) / 1e6, 2) as "Cost per task (USD)"
from per_task
group by model
order by 2 desc
limit 15""",
    ),
    (
        "table",
        "Detail rows: the latest runs",
        """select started_at as "Started", agent as "Agent", status as "Status", task_id as "Task"
from runs
order by started_at desc
limit 20""",
    ),
)

_EXAMPLES_HEADING = "## Worked examples"
_EXAMPLES_INTRO = """One query per chart kind, each drawable as it stands. Bars are drawn in the query's order, so a
ranking orders by its value and keeps the top 15; a line orders by its time; every column is
aliased to the name the legend and tooltip show. A breakdown by two labels ("X per A by B") is a
stacked bar whose query pivots: one row per A, one `sum(<b> = '<value>')` column per value of B.
Every value column stays a number, because the app formats it: round money
(`round(sum(api_equivalent_usd_micros) / 1e6, 2) as "Cost (USD)"`) and never `printf` it or join a
currency sign on, which makes it text that no chart can draw.
"""

_ADDED_BY_AGENTS = "## Added by agents"


def _section(heading: str, text: str) -> str:
    return f"### {heading}\n\n{text}\n"


def _example_heading(kind: str, question: str) -> str:
    return f"Worked example ({kind}): {question}"


def _example(kind: str, question: str, sql: str) -> str:
    return _section(_example_heading(kind, question), f"Kind: `{kind}`.\n\n```sql\n{sql}\n```")


NOTE_TEXT = f"""# {NOTE_NAME}

What the rows a dashboard query reads actually mean, and where a straightforward count gives the
wrong answer. Read this before writing a dashboard query. Every agent may add to it: when a number
surprised you and you found out why, append what you learned with `vault_append("{NOTE_ID}", ...)`,
naming the tables and columns it concerns.

## Traps

""" + (
    "\n".join(_section(h, t) for h, t in TRAPS + QUERIES)
    + f"\n{_EXAMPLES_HEADING}\n\n{_EXAMPLES_INTRO}\n"
    + "\n".join(_example(k, q, sql) for k, q, sql in EXAMPLES)
    + f"\n{_ADDED_BY_AGENTS}\n"
)


def seed(project_root: Path, private_root: Path) -> Optional[Dict[str, Any]]:
    """Seed the note into the vault of *project_root*; None when it is already there and holds
    every trap and worked example. A note seeded before a trap or an example was known gets the
    missing ones appended after whatever is there, agents' additions included; nothing in it is
    rewritten."""
    created = vault.seed_source(
        project_root,
        private_root,
        entry_id=NOTE_ID,
        name=NOTE_NAME,
        type="note",
        content=NOTE_TEXT,
        added_by="hub",
    )
    if created is not None:
        return created
    return vault.append_missing_sections(
        project_root,
        private_root,
        NOTE_ID,
        [(f"### {h}", "\n" + _section(h, t)) for h, t in TRAPS + QUERIES]
        + [(_EXAMPLES_HEADING, f"\n{_EXAMPLES_HEADING}\n\n{_EXAMPLES_INTRO}")]
        + [(f"### {_example_heading(k, q)}", "\n" + _example(k, q, sql)) for k, q, sql in EXAMPLES],
    )


async def seed_project(session: AsyncSession, project_id: str, project_root: Path) -> None:
    """`seed` for one project, logging rather than raising: a project that cannot take the note
    still opens, and the next start or open tries again."""
    try:
        settings = await vault.get_settings(session, project_id)
        private_root = Path(settings["effective_private_location"])
        if await asyncio.to_thread(seed, project_root, private_root) is not None:
            logger.info("data_notes_seeded project_id=%s", project_id)
    except Exception:  # noqa: BLE001 -- best-effort; reported, never fatal to an open
        logger.warning("could not seed the data note in %s", project_id, exc_info=True)


async def seed_every_project() -> None:
    """Seed the note into every registered project whose folder is reachable (Hub startup)."""
    from . import project_workspace
    from .db.engine import async_session_factory
    from .db.models import Project

    async with async_session_factory() as session:
        project_ids = (await session.execute(select(Project.id))).scalars().all()
        for project_id in project_ids:
            try:
                workspace = await project_workspace.resolve_project_workspace(session, project_id)
            except project_workspace.ProjectWorkspaceError:
                continue  # an unavailable project is seeded when it is opened again
            await seed_project(session, project_id, workspace.root)
