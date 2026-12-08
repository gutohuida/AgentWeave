"""Each pre-mortem pass is fed this project's matching history
(`the-pre-mortem-is-grounded-in-this-project-s-past-failures`, FR-2, FR-3, FR-4, FR-13).

What a pass is given is assembled by `pre_mortem_history.assemble` (lessons, send-backs) and
`pre_mortem.first_pass_input` (the requirements pass's findings with their answers), and stored
findings are checked against it by `pre_mortem.kept_findings`. Lessons are real vault entries, made
as `test_context_pack.py` makes them; tasks, send-backs, fault sides and integrations are real rows;
landed files are read from a real git repository in the test's workspace (`tmp_path`). Firings run
through the button with the worker faked as in `test_pre_mortem.py`, so what is checked is what the
Hub gives the model and keeps of its answer.
"""

from __future__ import annotations

import json
import subprocess
from pathlib import Path
from typing import List, Optional

import pytest

from hub import pre_mortem, pre_mortem_history
from hub.db.engine import async_session_factory
from hub.db.models import SendBackFault, SpecDocument, Task, TaskIntegration, TaskTransition
from hub.utils import persist_event

from .test_context_pack import _lesson
from .test_pre_mortem import (
    BASE,
    JOB,
    PATH,
    _configure,
    _document_id,
    _drafted,
    _firings,
    _save_tasks,
    worker,  # noqa: F401  (fixture)
)
from .test_spec_documents_api import run_headers  # noqa: F401  (fixture)

P = "proj-test"
CAP = "spec/capabilities/knowledge-vault/spec.json"
OTHER_CAP = "spec/capabilities/agent-stream-events/spec.json"
X = "hub/hub/x.py"
Y = "hub/hub/y.py"
PAST = "doc-past"


def _payload(*, files=(), capabilities=()) -> dict:
    payload: dict = {
        "title": "Demo",
        "requirements": [{"key": "alpha", "statement": "It responds", "modal": "MUST"}],
        "acceptance_criteria": [],
        "tasks": [{"key": "t1", "title": "Build it", "files": list(files)}],
    }
    if capabilities:
        payload["capabilities"] = {"changes": list(capabilities)}
    return payload


async def _past_document(document_id: str = PAST) -> None:
    async with async_session_factory() as db:
        if await db.get(SpecDocument, document_id) is None:
            db.add(
                SpecDocument(
                    id=document_id,
                    project_id=P,
                    path=f"spec/changes/{document_id}/spec.json",
                    title=document_id,
                    phase="approved",
                    kind="change-spec",
                )
            )
            await db.commit()


async def _past_task(task_id: str, files: List[str], document_id: str = PAST) -> None:
    await _past_document(document_id)
    async with async_session_factory() as db:
        db.add(
            Task(
                id=task_id,
                readable_id=task_id.upper(),
                project_id=P,
                title=f"Past {task_id}",
                status="revision_needed",
                declared_files=list(files),
                spec_document_id=document_id,
                spec_task_key=task_id,
            )
        )
        await db.commit()


async def _sent_back(task_id: str, side: str, n: int = 1, reason_class: str = "defect") -> str:
    transition = f"ttr-{task_id}-{n}"
    async with async_session_factory() as db:
        db.add(
            TaskTransition(
                id=transition,
                project_id=P,
                task_id=task_id,
                from_status="under_review",
                to_status="revision_needed",
                actor_kind="run",
                reason_class=reason_class,
                reason=f"Sent back {n}: the empty input crashed.",
            )
        )
        # The current side is the latest row: a pending label first, then the decided side.
        for order, decided in enumerate(("pending", side)):
            db.add(
                SendBackFault(
                    id=f"sbf-{transition}-{order}",
                    project_id=P,
                    task_id=task_id,
                    transition_id=transition,
                    side=decided,
                    decided_by="classifier",
                    basis="the reason",
                )
            )
        await db.commit()
    return transition


async def _assemble(payload: dict, *, build: bool, document_id: str = "doc-now") -> dict:
    async with async_session_factory() as db:
        return await pre_mortem_history.assemble(db, P, document_id, payload, build)


def _given(call: dict) -> dict:
    """What a faked worker call was given: the JSON after the prompt's lead."""
    return json.loads(call["prompt"].split("The document:\n\n", 1)[1])


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", *args], cwd=root, capture_output=True, text=True, check=True, encoding="utf-8"
    )
    return done.stdout.strip()


def _commit(root: Path, path: str, text: str) -> str:
    target = root / path
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(text, encoding="utf-8")
    _git(root, "add", path)
    _git(root, "commit", "-q", "-m", f"change {path}")
    return _git(root, "rev-parse", "HEAD")


# req-pass-gets-capability-lessons
@pytest.mark.asyncio
async def test_the_requirements_pass_gets_only_eligible_lessons_on_its_capabilities(
    app, tmp_path
) -> None:
    on_c = _lesson(tmp_path, state="promoted", verdict=None, capability=CAP)
    _lesson(tmp_path, state="promoted", verdict=None, capability=OTHER_CAP)
    _lesson(tmp_path, state="candidate", verdict=None, capability=CAP)
    # A lesson on a path cannot match the requirements pass: there are no tasks yet to match.
    _lesson(tmp_path, state="promoted", verdict=None, paths=["hub/hub/**"])

    history = await _assemble(_payload(files=[X], capabilities=[CAP]), build=False)

    assert [item["id"] for item in history["lessons"]] == [on_c]
    (lesson,) = history["lessons"]
    assert lesson["matched"] == ["capability"] and lesson["matched_value"] == CAP
    assert lesson["rule"] and "send_backs" not in history
    given = pre_mortem.pass_input("requirements", _payload(capabilities=[CAP]), {}, history)
    prompt = pre_mortem.prompt_for("requirements", given)
    assert on_c in prompt and "first_pass" not in given and "tasks" not in given
    assert pre_mortem.PROMPT_VERSIONS["requirements"] != "pre-mortem-2"


# build-pass-gets-send-backs
@pytest.mark.asyncio
async def test_the_build_pass_gets_work_send_backs_on_matching_declared_files(
    app, tmp_path
) -> None:
    await _past_task("past-x", [X])
    work = await _sent_back("past-x", "work", 1, reason_class="defect")
    await _sent_back("past-x", "harness", 2, reason_class="broken-check")
    await _past_task("past-none", [])
    await _sent_back("past-none", "work", 1)
    # This document's own task is not history, whatever its files.
    await _past_task("mine", [X], document_id="doc-now")
    await _sent_back("mine", "work", 1)

    history = await _assemble(_payload(files=[X]), build=True)

    assert history["send_backs"] == [
        {
            "transition": work,
            "task": "PAST-X",
            "title": "Past past-x",
            "reason_class": "defect",
            "side": "work",
            "reason": "Sent back 1: the empty input crashed.",
            "matched": "path",
            "matched_value": X,
            "files_source": "declared",
            "at": history["send_backs"][0]["at"],
        }
    ]
    assert pre_mortem_history.given_ids(history) == {work}


@pytest.mark.asyncio
async def test_a_send_back_on_a_document_naming_the_same_capability_matches(app, tmp_path) -> None:
    target = tmp_path / "spec/changes/doc-past/spec.json"
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(_payload(capabilities=[CAP])), encoding="utf-8")
    await _past_task("past-cap", ["docs/other.md"])
    spec = await _sent_back("past-cap", "spec")

    history = await _assemble(_payload(files=[X], capabilities=[CAP]), build=True)

    assert [(b["transition"], b["matched"], b["matched_value"]) for b in history["send_backs"]] == [
        (spec, "capability", CAP)
    ]


# build-pass-uses-landed-files
@pytest.mark.asyncio
async def test_the_build_pass_matches_on_landed_files_and_skips_an_unreadable_commit(
    app, auth_headers, run_headers, tmp_path, worker  # noqa: F811
) -> None:
    _git(tmp_path, "init", "-q", "-b", "main")
    _git(tmp_path, "config", "user.email", "t@example.com")
    _git(tmp_path, "config", "user.name", "t")
    _commit(tmp_path, "README.md", "hello\n")
    landed = _commit(tmp_path, Y, "y = 1\n")
    await _past_task("past-y", [])
    work = await _sent_back("past-y", "work")
    await _past_task("past-gone", [])
    await _sent_back("past-gone", "work")
    async with async_session_factory() as db:
        for task_id, sha in (("past-y", landed), ("past-gone", "0" * 40)):
            db.add(
                TaskIntegration(
                    id=f"int-{task_id}",
                    project_id=P,
                    task_id=task_id,
                    commit_sha=sha,
                    merged_sha=sha,
                    outcome="merged",
                    actor_kind="run",
                )
            )
        await db.commit()

    history = await _assemble(_payload(files=[Y]), build=True)

    assert [
        (b["transition"], b["files_source"], b["matched"], b["matched_value"])
        for b in history["send_backs"]
    ] == [(work, "landed", "path", Y)]

    # A whole build firing reads the same history, and the unreadable commit fails nothing.
    fake = worker()
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    await _save_tasks(app, run_headers, [{"key": "t1", "description": "Do", "files": [Y]}])
    pressed = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH, "pass": "build"}, headers=auth_headers
    )
    assert pressed.status_code == 202, pressed.text
    (firing,) = await _firings()
    assert firing["outcome"] == "written" and firing["pass"] == "build"
    assert [b["transition"] for b in _given(fake.calls[0])["history"]["send_backs"]] == [work]


# build-pass-caps
@pytest.mark.asyncio
async def test_the_build_pass_caps_send_backs_at_the_ten_newest_and_lessons_at_five(
    app, tmp_path
) -> None:
    await _past_task("past-many", [X])
    sent = [await _sent_back("past-many", "work", n) for n in range(1, 13)]
    for n in range(7):
        _lesson(tmp_path, state="promoted", verdict=None, paths=[X], rule=f"Rule {n}.")

    history = await _assemble(_payload(files=[X]), build=True)

    assert [b["transition"] for b in history["send_backs"]] == list(reversed(sent))[:10]
    assert len(history["lessons"]) == 5
    assert all(lesson["matched"] == ["path"] for lesson in history["lessons"])


# build-pass-gets-first-pass-answers
@pytest.mark.asyncio
async def test_the_build_pass_gets_the_first_pass_findings_with_their_answers(
    app, auth_headers, run_headers, worker  # noqa: F811
) -> None:
    two = pre_mortem.PreMortemAnswer(
        findings=[
            pre_mortem.Finding(story="The cache ignores the project.", requirement="FR-1"),
            pre_mortem.Finding(story="The trailing slash 404s."),
        ]
    )
    worker(two)
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    run = f"{BASE}/manager/jobs/{JOB}/run"
    pressed = await app.post(run, json={"path": PATH, "pass": "requirements"}, headers=auth_headers)
    assert pressed.status_code == 202, pressed.text
    (first,) = await _firings()
    document_id = await _document_id()
    async with async_session_factory() as db:
        await persist_event(
            db,
            P,
            pre_mortem.ANSWER_EVENT,
            {"document": document_id, "firing": first["id"], "findings": [1], "note": "Keyed it."},
            agent="claude-1",
        )

    cite = f"{first['id']}#1"
    fake = worker(
        pre_mortem.PreMortemAnswer(
            findings=[
                pre_mortem.Finding(
                    kind=4, story="Task t1 drops the project from the key again.", cites=[cite]
                )
            ]
        )
    )
    await _save_tasks(app, run_headers, [{"key": "t1", "description": "Do", "files": [X]}])
    pressed = await app.post(run, json={"path": PATH, "pass": "build"}, headers=auth_headers)
    assert pressed.status_code == 202, pressed.text

    await pre_mortem.settled()
    (call,) = fake.calls
    first_pass = _given(call)["first_pass"]
    assert first_pass["firing"] == first["id"]
    assert [(f["number"], f["cite"], f["story"], f["answer"]) for f in first_pass["findings"]] == [
        (1, cite, "The cache ignores the project.", "Keyed it."),
        (2, f"{first['id']}#2", "The trailing slash 404s.", None),
    ]
    assert "Do not repeat them" in call["prompt"]
    build = next(f for f in await _firings() if f["pass"] == "build")
    (finding,) = build["findings"]
    assert finding["cites"] == [cite] and finding["from_history"] is False


# fake-cite-unmarked
@pytest.mark.asyncio
async def test_a_from_history_finding_with_a_fake_cite_is_kept_unmarked(
    app, auth_headers, run_headers, worker  # noqa: F811
) -> None:
    await _past_task("past-x", [X])
    given = await _sent_back("past-x", "work")
    fake = worker(
        pre_mortem.PreMortemAnswer(
            findings=[
                pre_mortem.Finding(
                    story="It crashed on the empty input, as before.",
                    cites=[f"transition {given}"],
                    from_history=True,
                ),
                pre_mortem.Finding(
                    story="It repeats a send-back nobody gave it.",
                    cites=["ttr-made-up"],
                    from_history=True,
                ),
            ]
        )
    )
    await _configure(app, auth_headers)
    await _drafted(app, auth_headers, run_headers)
    await _save_tasks(app, run_headers, [{"key": "t1", "description": "Do", "files": [X]}])
    pressed = await app.post(
        f"{BASE}/manager/jobs/{JOB}/run", json={"path": PATH, "pass": "build"}, headers=auth_headers
    )
    assert pressed.status_code == 202, pressed.text

    (firing,) = await _firings()
    assert [b["transition"] for b in _given(fake.calls[0])["history"]["send_backs"]] == [given]
    assert [(f["from_history"], f["cites"]) for f in firing["findings"]] == [
        (True, [f"transition {given}"]),
        (False, ["ttr-made-up"]),
    ]


def test_a_cite_keeps_the_mark_only_by_naming_a_given_id() -> None:
    def kept(cites: List[str], from_history: Optional[bool] = True) -> bool:
        answer = pre_mortem.PreMortemAnswer(
            findings=[pre_mortem.Finding(story="s", cites=cites, from_history=from_history)]
        )
        (finding,) = pre_mortem.kept_findings(answer, {}, {"src-abc", "ttr-1"})
        return finding["from_history"]

    assert kept(["src-abc"]) and kept(["app.py:3", "lesson src-abc"])
    assert not kept(["src-abcd"]) and not kept(["ttr-12"]) and not kept([])
    assert not kept(["src-abc"], from_history=False)
