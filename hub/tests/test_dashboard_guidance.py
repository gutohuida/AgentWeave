"""Agents are told how to choose and shape a chart (`dashboards-that-feel-alive-and-draw-right-the-
first-time`, FR-7 `ac-guidance` and FR-8 `ac-examples-draw`).

The guidance is read from what an agent is actually offered: the save tool's description as the
MCP server lists it, and the tool line of the agent's context. The worked examples are read back
out of the note a project's vault was seeded with, not from the constant they were written from,
and each is run through the query service and the drawing check as a panel of its stated kind.
"""

from __future__ import annotations

import re
from datetime import datetime, timedelta, timezone
from typing import List, Tuple

import pytest

from hub import dashboard_query, data_notes, vault
from hub.api.v1 import agents as agent_routes
from hub.api.v1.dashboards import drawing_warning
from hub.db.engine import async_session_factory
from hub.db.models import Run, Task, TurnUsage, WorkerInvocation
from hub.mcp_server import mcp

#: Each kind of question, and the phrase in the guidance naming the kind that suits it.
QUESTIONS = {
    "number": "One figure",
    "bar": "A ranking or comparison",
    "stacked_bar": "A breakdown by two labels",
    "line": "Change over time",
    "table": "Detail rows",
}
#: The four shaping rules, each as words the guidance must carry.
SHAPING = (
    ("order rows as drawn", r"[Oo]rder the rows as they should be drawn|order rows as they should"),
    ("about 15 labels", r"about 15 labels"),
    ("time in order for a line", r"time in (ascending )?order for a line"),
    ("alias to readable names", r"[Aa]lias every column|alias columns"),
)


def _assert_guidance(text: str, where: str) -> None:
    flat = " ".join(text.split())
    for kind, question in QUESTIONS.items():
        match = re.search(re.escape(question) + r"[^.;]*?`" + kind + "`", flat, re.IGNORECASE)
        assert match, f"{where}: no kind named for {question!r} (expected `{kind}`)"
    for rule, pattern in SHAPING:
        assert re.search(pattern, flat), f"{where}: shaping rule {rule!r} missing"


@pytest.mark.asyncio
async def test_ac_guidance_the_save_tool_says_which_kind_and_how_to_shape() -> None:
    listed = {tool.name: tool for tool in await mcp.list_tools()}
    _assert_guidance(listed["save_dashboard"].description or "", "tools/list save_dashboard")

    described = [op.text for op in agent_routes._operations() if op.tool == "save_dashboard"]
    assert described, "save_dashboard is missing from the agent context's tool list"
    _assert_guidance(described[0], "agent context save_dashboard")


@pytest.mark.asyncio
async def test_ac_first_time_right_the_save_tool_says_to_pivot_and_to_save_by_calling() -> None:
    # FR-9: Haiku drew "send-backs per model by reason" as a long (model, reason, count) table,
    # and some turns wrote the panels out and ended without calling the tool.
    listed = {tool.name: tool for tool in await mcp.list_tools()}
    described = [op.text for op in agent_routes._operations() if op.tool == "save_dashboard"]
    for where, text in (("tools/list", listed["save_dashboard"].description or ""),
                        ("agent context", described[0])):  # fmt: skip
        flat = " ".join(text.split())
        assert "never a table" in flat, where
        assert "one numeric column per part" in flat and "<column> = '<value>'" in flat, where
        assert "Saving is this call; nothing is saved until you make it" in flat, where
        assert "save exactly the queries you ran" in flat.lower(), where


@pytest.mark.asyncio
async def test_ac_first_time_right_the_guidance_keeps_values_numeric() -> None:
    # FR-9: Haiku turns formatted cost with printf('$%.2f', ...), so the number and bar panels
    # had no numeric column and warned on opening.
    listed = {tool.name: tool for tool in await mcp.list_tools()}
    described = [op.text for op in agent_routes._operations() if op.tool == "save_dashboard"]
    for where, text in (("tools/list", listed["save_dashboard"].description or ""),
                        ("agent context", described[0]),
                        ("worked examples", data_notes._EXAMPLES_INTRO)):  # fmt: skip
        flat = " ".join(text.split())
        assert "stays a number" in flat, where
        assert "printf" in flat, where


def test_the_send_back_trap_shows_the_per_reason_breakdown_pivoted() -> None:
    # The per-reason query lives in the note's worked queries, which the trap names (the compact
    # reference carries every trap and must fit one result).
    pointer = dict(data_notes.TRAPS)["A send-back's run is the reviewer's, not the builder's"]
    assert "`stacked_bar`" in pointer and data_notes.SEND_BACKS_BY_REASON_SECTION in pointer
    trap = dict(data_notes.QUERIES)[data_notes.SEND_BACKS_BY_REASON_SECTION]
    assert "`stacked_bar`" in trap and trap in data_notes.NOTE_TEXT
    for reason in (
        "defect",
        "regression",
        "broken-check",
        "merge-needed",
        "evidence-only",
        "flaky",
    ):
        assert f"sum(s.reason_class = '{reason}')" in trap, reason
    assert "group by b.model, s.reason_class" not in trap


def _examples(note: str) -> List[Tuple[str, str]]:
    section = note.split("## Worked examples", 1)[1].split("## Added by agents", 1)[0]
    return re.findall(r"Kind: `(\w+)`\.\s*```sql\n(.*?)\n```", section, re.DOTALL)


async def _seed_tasks_and_runs(project_id: str) -> None:
    now = datetime.now(timezone.utc)
    statuses = ("completed", "completed", "failed", "running", "completed", "failed")
    async with async_session_factory() as db:
        for n in range(8):
            db.add(
                Task(
                    id=f"task-guide{n:04d}",
                    project_id=project_id,
                    title=f"t{n}",
                    description="d",
                    status="approved" if n % 2 else "pending",
                    assignee=("Builder", "Reviewer", None)[n % 3],
                )
            )
        for n, status in enumerate(statuses * 2):
            started = now - timedelta(days=n % 4, hours=n)
            db.add(
                Run(
                    id=f"run-guide{n:04d}",
                    project_id=project_id,
                    agent=("Builder", "Reviewer")[n % 2],
                    task_id=f"task-guide{n % 8:04d}",
                    status=status,
                    started_at=started,
                    ended_at=None if status == "running" else started + timedelta(minutes=5),
                )
            )
        await db.flush()
        for n in range(6):  # one reported (Claude) and one estimated (Codex) model
            reported = n % 2 == 0
            db.add(
                TurnUsage(
                    id=f"use-guide{n:04d}",
                    run_id=f"run-guide{n:04d}",
                    project_id=project_id,
                    agent="Builder",
                    status="measured",
                    runner="claude" if reported else "codex",
                    model="claude-opus-5-5" if reported else "gpt-5.1-codex",
                    total_tokens=10,
                    api_equivalent_usd_micros=1_500_000 if reported else None,
                    estimated_usd_micros=None if reported else 800_000,
                )
            )
        await db.commit()


@pytest.mark.asyncio
async def test_ac_examples_draw_every_worked_example_draws_on_a_seeded_project(
    app, bind_project_workspace, tmp_path
) -> None:
    root = tmp_path / "project"
    root.mkdir()
    project_id = (await bind_project_workspace(root)).id
    await _seed_tasks_and_runs(project_id)

    entry = vault.read_entry(
        root, vault.default_private_location(project_id), data_notes.NOTE_ID, 0
    )
    assert entry is not None, "the project's vault was not seeded with the data note"
    examples = _examples(entry["content"])
    assert sorted(kind for kind, _ in examples) == sorted(QUESTIONS), examples

    for kind, sql in examples:
        result = await dashboard_query.run_query(project_id, sql)
        assert result["rows"], f"the {kind} example returned no rows:\n{sql}"
        warning = drawing_warning(kind, result["columns"], result["rows"])
        assert warning is None, f"the {kind} example does not draw: {warning}\n{sql}"
        if kind == "line":
            days = [row[0] for row in result["rows"]]
            assert len(days) > 1 and days == sorted(days), days
        if kind in ("bar", "stacked_bar"):
            assert len(result["rows"]) <= 15


def test_a_note_seeded_before_the_examples_gets_them_appended_once(tmp_path) -> None:
    root, private = tmp_path / "project", tmp_path / "private"
    root.mkdir()
    old_text = data_notes.NOTE_TEXT.split("## Worked examples")[0] + "## Added by agents\n"
    vault.seed_source(
        root, private, entry_id=data_notes.NOTE_ID, name=data_notes.NOTE_NAME, type="note",
        content=old_text, added_by="hub",
    )  # fmt: skip

    assert data_notes.seed(root, private) is not None
    text = vault.read_entry(root, private, data_notes.NOTE_ID, 0)["content"]
    assert text.startswith(old_text), "what was there was rewritten"
    assert text.count("## Worked examples") == 1
    assert sorted(
        kind for kind, _ in re.findall(r"Kind: `(\w+)`\.\s*```sql\n(.*?)\n```", text, re.DOTALL)
    ) == sorted(
        QUESTIONS
    )  # noqa: E501
    assert data_notes.seed(root, private) is None, "seeded twice"


def test_a_claude_run_over_mcp_is_told_toolsearch_only_loads_a_tool() -> None:
    # FR-9: a Haiku turn called ToolSearch 21 times and never the save tool it had loaded.
    over_mcp = " ".join(agent_routes._tool_surface_lines(runner="claude", access_path="mcp"))
    assert "`ToolSearch` only loads a schema and never runs a tool" in over_mcp
    over_shim = " ".join(agent_routes._tool_surface_lines(runner="claude", access_path="shim"))
    assert "ToolSearch" not in over_shim


def test_the_reference_tool_fits_one_result_until_tables_are_named(monkeypatch) -> None:
    # FR-9: every Haiku turn that read the whole reference had it spilled to a file it could not
    # open, and one then guessed the schema and drew run counts for cost.
    import json

    from hub import dashboard_query, mcp_server

    asked: List[Tuple[str, object]] = []

    def hub_request(method, path, body=None, params=None, timeout=None):
        asked.append((path, params))
        names = (params or {}).get("tables")
        return dashboard_query.query_reference(names.split(",") if names else None)

    monkeypatch.setattr(mcp_server, "_hub_request", hub_request)
    whole = dashboard_query.query_reference()
    compact = mcp_server.dashboard_query_reference()
    assert len(json.dumps(compact)) < 40_000 < len(json.dumps(whole))
    assert compact["traps"] == whole["traps"]
    runs = next(t for t in compact["tables"] if t["name"] == "runs")
    assert "started_at" in runs["columns"] and "tables=[" in compact["tables_note"]
    named = mcp_server.dashboard_query_reference(tables=["turn_usage"])
    assert asked[-1] == ("/dashboards/query-reference", {"tables": "turn_usage"})
    assert [t["name"] for t in named["tables"]] == ["turn_usage"]
    assert named["tables"][0]["columns"][0].keys() >= {"name", "type", "meaning"}


@pytest.mark.asyncio
async def test_dashboard_columns_every_priced_row_carries_dollars_model_harness_and_basis(
    app, bind_project_workspace, tmp_path
) -> None:
    """spend-units FR-12 `dashboard-columns`: turns from all three harnesses and a Copilot
    worker call each return a dollar figure, model, harness and reported/estimated basis, and
    the note's cost-per-task-by-model example returns one row per model."""
    root = tmp_path / "project"
    root.mkdir()
    project_id = (await bind_project_workspace(root)).id
    await _seed_tasks_and_runs(project_id)
    async with async_session_factory() as db:
        # the helper seeded Claude (even n, reported) and Codex (odd n, estimated); add Copilot
        db.add(
            TurnUsage(
                id="use-guide-copilot",
                run_id="run-guide0006",
                project_id=project_id,
                agent="Builder",
                status="measured",
                runner="copilot",
                model="gpt-5-mini",
                total_tokens=10,
                estimated_usd_micros=300_000,
            )
        )
        db.add(
            WorkerInvocation(
                id="wrk-guide-copilot",
                project_id=project_id,
                kind="checkpoint",
                prompt_version="v1",
                cli="copilot",
                model="gpt-5-mini",
                outcome="ok",
                estimated_usd_micros=100_000,
            )
        )
        await db.commit()

    columns_query = """
select 'turn' as source, runner as harness, model,
       coalesce(api_equivalent_usd_micros, estimated_usd_micros) as micros,
       case when api_equivalent_usd_micros is not null then 'reported' else 'estimated' end as basis
from turn_usage
where coalesce(api_equivalent_usd_micros, estimated_usd_micros) is not null
union all
select 'worker', cli, model, coalesce(cost_usd_micros, estimated_usd_micros),
       case when cost_usd_micros is not null then 'reported' else 'estimated' end
from worker_invocations
where coalesce(cost_usd_micros, estimated_usd_micros) is not null
"""
    rows = (await dashboard_query.run_query(project_id, columns_query))["rows"]
    assert {(r[0], r[1]) for r in rows} == {
        ("turn", "claude"),
        ("turn", "codex"),
        ("turn", "copilot"),
        ("worker", "copilot"),
    }
    assert all(value is not None for row in rows for value in row[1:]), rows
    assert {r[4] for r in rows} == {"reported", "estimated"}

    entry = vault.read_entry(
        root, vault.default_private_location(project_id), data_notes.NOTE_ID, 0
    )
    bar = next(sql for kind, sql in _examples(entry["content"]) if kind == "bar")
    result = await dashboard_query.run_query(project_id, bar)
    assert sorted(r[0] for r in result["rows"]) == [
        "claude-opus-5-5",
        "gpt-5-mini",
        "gpt-5.1-codex",
    ]


def test_the_compact_reference_leaves_out_where_a_table_came_from(monkeypatch) -> None:
    # `every-turn-carries-a-small-vault-index` (ETCSV-2): the compact answer drops each meaning's
    # "(migration NNNN)" note so new tables fit the one-result budget; the named answer keeps it.
    from hub import dashboard_query, mcp_server

    def hub_request(method, path, body=None, params=None, timeout=None):
        names = (params or {}).get("tables")
        return dashboard_query.query_reference(names.split(",") if names else None)

    monkeypatch.setattr(mcp_server, "_hub_request", hub_request)
    compact = {t["name"]: t["meaning"] for t in mcp_server.dashboard_query_reference()["tables"]}
    assert compact["vault_fetches"] == "How many times agents have read one vault entry."
    assert compact["context_pushes"] == (
        "A lesson or cited fact pushed to a briefing, a lesson skipped for one, or why it had none."
    )
    assert not [m for m in compact.values() if "migration 0" in m]
    named = mcp_server.dashboard_query_reference(tables=["vault_fetches"])["tables"][0]
    assert "(migration 0126)" in named["meaning"]
