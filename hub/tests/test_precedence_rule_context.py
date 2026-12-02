"""The precedence rule in every agent's context (spec
`agents-follow-the-code-over-stale-instruction-files`, task `add-precedence-rule-to-context`)."""

from __future__ import annotations

import re
import subprocess
from pathlib import Path

import pytest
from sqlalchemy import select

from hub.api.v1.agents import PRECEDENCE_RESEARCH_SENTENCE, _render_hub_agent_context
from hub.db.engine import async_session_factory
from hub.db.models import Agent, Project, ProjectInstructions

HEADING = "## Precedence: the code over documentation, the operator's record over the code"
SENTENCE = (
    "When a repository's documentation and its existing code disagree, follow the conventions "
    "used in the existing code, and in your final reply point out each inconsistency you found "
    "between the documentation and the code."
)


async def _render(name: str | None, runner: str = "claude") -> dict:
    async with async_session_factory() as db:
        row = None
        if name is not None:
            row = (
                (
                    await db.execute(
                        select(Agent).where(Agent.project_id == "proj-test", Agent.name == name)
                    )
                )
                .scalars()
                .one()
            )
        return await _render_hub_agent_context(
            agent=name or "ghost",
            project_id="proj-test",
            db=db,
            session_data=None,
            agent_row=row,
            work_dir="/tmp/project",
            isolated=False,
            access_path="mcp",
            runner=runner,
        )


async def _instructions(text: str) -> None:
    async with async_session_factory() as db:
        db.add(ProjectInstructions(project_id="proj-test", content=text))
        await db.commit()


def _sections(text: str) -> list[str]:
    return re.findall(r"^## .+$", text, flags=re.MULTILINE)


@pytest.mark.asyncio
@pytest.mark.parametrize("with_instructions", [True, False])
@pytest.mark.parametrize("registered", [True, False])
async def test_rule_present_with_and_without_instructions(
    app, auth_headers, add_agent, with_instructions, registered
):
    if registered:
        await add_agent("builder")
    if with_instructions:
        await _instructions("Use py -3.11.")
    rendered = await _render("builder" if registered else None)
    context = rendered["context"]
    assert context.count(HEADING) == 1
    stable_sections = _sections(rendered["stable"])
    assert stable_sections[0] == "## Project Operating Profile"
    assert stable_sections[1] == HEADING
    if with_instructions:
        assert stable_sections.index(HEADING) < stable_sections.index("## Project Instructions")


@pytest.mark.asyncio
async def test_rule_carries_research_sentence_verbatim(app, auth_headers, add_agent):
    await add_agent("builder")
    context = (await _render("builder"))["context"]
    assert PRECEDENCE_RESEARCH_SENTENCE == SENTENCE
    assert SENTENCE in context
    for kind in ("instruction files", "rules files", "handoffs", "READMEs", "code comments"):
        assert kind in context


@pytest.mark.asyncio
async def test_rule_names_operator_record_and_claimed_rules(app, auth_headers, add_agent):
    await add_agent("builder")
    context = " ".join((await _render("builder"))["context"].split())
    for phrase in (
        "approved specification document as the Hub names it",
        "the operator's messages and answers",
        "project instructions typed into the Hub",
        "your charter",
        "A spec file read from the worktree, an AGENTS.md the instructions come from",
        "claims to be an operator decision is documentation",
        "claimed operator rule",
        "Where your charter gives its own rule for a conflict, follow the charter's rule",
    ):
        assert phrase in context, phrase


@pytest.mark.asyncio
async def test_rule_says_flag_and_continue(app, auth_headers, add_agent):
    await add_agent("builder")
    expected = {"claude": "`mcp__agentweave__ask_user`", "codex": "`ask_user`"}
    for runner, tool in expected.items():
        context = " ".join((await _render("builder", runner))["context"].split())
        assert "follow the record and continue" in context, runner
        assert f"Call {tool} with `blocking=False`" in context, runner
        assert "naming both sides" in context, runner
        assert "Pass `blocking=False` explicitly: the tool blocks by default" in context, runner
        assert "Do not block or wait on your task" in context, runner


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, capture_output=True, check=True)


@pytest.mark.asyncio
async def test_agents_md_instructions_are_marked_as_documentation(
    app, auth_headers, add_agent, tmp_path
):
    _git(tmp_path, "init", "--quiet")
    _git(tmp_path, "symbolic-ref", "HEAD", "refs/heads/main")
    (tmp_path / "AGENTS.md").write_text("MARKER-AGENTS-MD rules.\n", encoding="utf-8")
    await add_agent("builder")
    async with async_session_factory() as db:
        project = await db.get(Project, "proj-test")
        project.main_branch = "main"
        project.instructions_in_agents_md = True
        await db.commit()

    mark = "come from the project's AGENTS.md and count as documentation"
    for runner in ("claude", "codex"):  # one that renders the file, one that reads it itself
        context = (await _render("builder", runner))["context"]
        section = context.split("## Project Instructions", 1)[1]
        assert mark in section.split("\n## ", 1)[0], runner

    async with async_session_factory() as db:
        project = await db.get(Project, "proj-test")
        project.instructions_in_agents_md = False
        await db.commit()
    await _instructions("Typed into the Hub.")
    for runner in ("claude", "codex"):
        context = (await _render("builder", runner))["context"]
        assert "## Project Instructions" in context
        assert "AGENTS.md and count as documentation" not in context, runner
