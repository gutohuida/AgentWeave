"""The lesson challenger (`lessons-are-items-with-a-trigger-scope-and-life-cycle`, task
`lesson-challenger`).

- FR-5 `challenger-rejects-bad-cites`: the Hub resolves citations and trigger paths itself and
  rejects a candidate naming a record or a path that does not exist, with no model call.
- FR-5 `challenger-cannot-promote`: a verdict other than reject or stand records nothing.
- FR-8 `repeat-recorded-on-existing`: a stand naming a lesson it was shown records the repeat on
  that lesson, citing both entries, and archives the candidate.
- FR-7 `single-send-back-stays-candidate` and `promoted-on-recurrence`, through the job.
- FR-6 `same-family-warning` is in `test_manager_jobs.py`.

The worker is faked, as in `test_send_back_classifier.py`: what is checked is what the Hub does
with the answer. The project's root is the test's own `tmp_path`, made a git repository whose
`master` holds `calc/split.py`.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from hub import lesson_challenger, lessons, manager, vault
from hub.db.engine import async_session_factory
from hub.db.models import Task, TaskTransition
from hub.worker import WorkerResult, WorkerUsage

from .conftest import TEST_PROJECT_ID
from .test_vault_readers import AGENT_ACTIONS, _run_headers

pytestmark = pytest.mark.asyncio

P = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{P}"
HAIKU = "claude-haiku-4-5-20251001"
SEND_BACK = "ttr-sendback0001"


class Worker:
    """Stands in for `run_worker`: *answer* maps the prompt to the challenger's answer."""

    def __init__(self, answer: Callable[[str], Dict[str, Any]]):
        self.answer = answer
        self.calls: List[Dict[str, Any]] = []

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        self.calls.append(kwargs)
        await asyncio.sleep(0)
        return WorkerResult(
            "ok",
            parsed=lesson_challenger.Answer(**self.answer(kwargs["prompt"])),
            usage=WorkerUsage(input_tokens=30, output_tokens=8, cost_usd_micros=200),
            duration_ms=3,
        )


@pytest.fixture
def worker(monkeypatch):
    def install(answer: Callable[[str], Dict[str, Any]]) -> Worker:
        fake = Worker(answer)
        monkeypatch.setattr(lesson_challenger, "run_worker", fake)
        return fake

    return install


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


@pytest.fixture
async def project(app, auth_headers, tmp_path) -> Dict[str, Any]:
    """The job on, with a runner; `master` holding calc/split.py; a task and its send-back."""
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "split.py").write_text("def split(text):\n    return text.split()\n")
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "add", "calc/split.py")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "split")
    made = await app.post(
        f"{BASE}/runners",
        json={"name": "challenger", "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    assert made.status_code == 201, made.text
    patched = await app.patch(
        f"{BASE}/manager/jobs/{manager.LESSON_CHALLENGER}",
        json={"enabled": True, "runner_id": made.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text
    async with async_session_factory() as db:
        db.add(Task(id="task-a", project_id=P, title="Split", status="approved"))
        await db.commit()
        db.add(
            TaskTransition(
                id=SEND_BACK,
                project_id=P,
                task_id="task-a",
                from_status="under_review",
                to_status="revision_needed",
                actor_kind="run",
                reason_class="defect",
            )
        )
        await db.commit()
    settings = await app.get(f"{BASE}/vault/settings", headers=auth_headers)
    return {"root": tmp_path, "private": Path(settings.json()["effective_private_location"])}


def _candidate(project, *, build="build-1", **overrides) -> str:
    fields: Dict[str, Any] = {
        "rule": "Handle the empty input before splitting.",
        "reason": "A reviewer sent split() back for crashing on ''.",
        "cites": [SEND_BACK],
        "origin": {"kind": "send-back", "build": build, "task": "task-a", "transition": SEND_BACK},
        "paths": ["calc/split.py"],
        "reason_classes": ["defect"],
        "made_by": {"job": "send-back-lessons"},
    }
    fields.update(overrides)
    return lessons.write_candidate(project["root"], project["private"], **fields)["id"]


def _block(project, lesson_id: str) -> Dict[str, Any]:
    return lessons.read(project["root"], project["private"], lesson_id)


async def _challenge(project_id: str, *lesson_ids: str) -> None:
    for lesson_id in lesson_ids:
        lesson_challenger.fire(project_id, lesson_id)
    await lesson_challenger.settled()


async def _firings() -> List[Dict[str, Any]]:
    async with async_session_factory() as db:
        return await manager.list_firings(db, P, job=manager.LESSON_CHALLENGER)


def _stand(prompt: str) -> Dict[str, Any]:
    return {"verdict": "stand", "reason": f"{SEND_BACK} shows exactly this.", "repeats": None}


# ---------------------------------------------------------------------------
# challenger-rejects-bad-cites
# ---------------------------------------------------------------------------


async def test_a_missing_record_or_path_is_rejected_by_the_hub_with_no_model(
    app, project, worker
) -> None:
    fake = worker(_stand)
    uncited = _candidate(project, cites=[SEND_BACK, "ttr-doesnotexist"])
    pathless = _candidate(project, rule="Guard the joiner.", paths=["calc/join.py"])

    await _challenge(P, uncited, pathless)

    headers = await _run_headers("run-lesson-reader", "reader")
    for lesson_id, named in ((uncited, "ttr-doesnotexist"), (pathless, "calc/join.py")):
        got = await app.get(f"{AGENT_ACTIONS}/vault/entries/{lesson_id}", headers=headers)
        assert got.status_code == 200, got.text
        block = got.json()["lesson"]
        assert block["state"] == "rejected"
        assert named in block["challenge"]["reason"]
        assert named in block["closed"]["reason"] and block["closed"]["by"] == "challenger"
        assert block["challenge"]["model"] == lesson_challenger.HUB
    assert fake.calls == []  # the Hub decided both; no model was asked
    firings = await _firings()
    assert sorted(f["outcome"] for f in firings) == ["written", "written"]


async def test_a_glob_a_folder_and_a_readable_task_id_resolve(project, worker) -> None:
    fake = worker(_stand)
    lesson_id = _candidate(project, paths=["calc/*.py", "calc/"], cites=[SEND_BACK, "task-a"])
    await _challenge(P, lesson_id)
    assert _block(project, lesson_id)["challenge"]["verdict"] == "stand"
    assert len(fake.calls) == 1


async def test_a_capability_that_is_not_current_is_rejected(project, worker) -> None:
    worker(_stand)
    lesson_id = _candidate(project, capability="spec/capabilities/nothing-here")
    await _challenge(P, lesson_id)
    block = _block(project, lesson_id)
    assert block["state"] == "rejected"
    assert "spec/capabilities/nothing-here" in block["challenge"]["reason"]


# ---------------------------------------------------------------------------
# challenger-cannot-promote, and the plain verdicts
# ---------------------------------------------------------------------------


@pytest.mark.parametrize(
    "answer",
    [
        {"verdict": "promote", "reason": "It is clearly right.", "repeats": None},
        {"verdict": "promoted", "reason": "Trust it.", "repeats": None},
        {"verdict": "stand", "reason": "", "repeats": None},
    ],
)
async def test_an_answer_asking_to_promote_records_nothing(project, worker, answer) -> None:
    worker(lambda prompt: answer)
    lesson_id = _candidate(project)
    await _challenge(P, lesson_id)
    block = _block(project, lesson_id)
    assert block["state"] == "candidate"
    assert block["challenge"] is None  # unchallenged, so it can never be promoted
    (firing,) = await _firings()
    assert firing["outcome"] == "empty"
    assert "stays a candidate" in firing["detail"]


async def test_a_stand_on_a_single_send_back_stays_candidate(project, worker) -> None:
    fake = worker(_stand)
    lesson_id = _candidate(project)
    await _challenge(P, lesson_id)
    block = _block(project, lesson_id)
    assert block["state"] == "candidate"
    assert block["challenge"]["verdict"] == "stand"
    assert block["challenge"]["model"] == HAIKU
    # The prompt holds the candidate and says the challenger cannot promote.
    prompt = fake.calls[0]["prompt"]
    assert lesson_id in prompt and "cannot promote" in prompt


async def test_a_reject_rejects_with_the_reason(project, worker) -> None:
    worker(
        lambda prompt: {"verdict": "reject", "reason": "It claims the whole repo from one file."}
    )
    lesson_id = _candidate(project)
    await _challenge(P, lesson_id)
    block = _block(project, lesson_id)
    assert block["state"] == "rejected"
    assert block["closed"]["reason"] == "It claims the whole repo from one file."


async def test_the_job_off_challenges_nothing(app, auth_headers, project, worker) -> None:
    fake = worker(_stand)
    await app.patch(
        f"{BASE}/manager/jobs/{manager.LESSON_CHALLENGER}",
        json={"enabled": False},
        headers=auth_headers,
    )
    lesson_id = _candidate(project, cites=["ttr-doesnotexist"])
    await _challenge(P, lesson_id)
    assert _block(project, lesson_id)["challenge"] is None
    assert fake.calls == [] and await _firings() == []


# ---------------------------------------------------------------------------
# repeat-recorded-on-existing, promoted-on-recurrence
# ---------------------------------------------------------------------------


def _repeats(existing: str) -> Callable[[str], Dict[str, Any]]:
    def answer(prompt: str) -> Dict[str, Any]:
        return {
            "verdict": "stand",
            "reason": f"The same unhandled empty input as {existing}.",
            "repeats": existing,
        }

    return answer


@pytest.mark.parametrize("existing_state", ["candidate", "promoted"])
async def test_a_repeat_is_recorded_on_the_existing_lesson(project, worker, existing_state) -> None:
    worker(_stand)
    existing = _candidate(project, build="build-1")
    await _challenge(P, existing)
    if existing_state == "promoted":
        async with async_session_factory() as db:
            await lessons.record_repeat(
                db, P, project["root"], project["private"], existing, build="build-0", entry="x"
            )
    before = _block(project, existing)
    assert before["state"] == existing_state

    fake = worker(_repeats(existing))
    new = _candidate(project, build="build-2", rule="Check for '' before split().")
    await _challenge(P, new)

    assert existing in fake.calls[0]["prompt"]  # it was shown the lesson it repeats
    after = _block(project, existing)
    assert len(lessons.builds(after)) == len(lessons.builds(before)) + 1
    repeat = after["repeats"][-1]
    assert repeat["build"] == "build-2" and repeat["entry"] == new
    assert repeat["cites"] == [existing, new]
    assert "empty input" in repeat["reason"]
    # Two distinct builds and a stand: promoted with no operator action.
    assert after["state"] == "promoted"
    # No second lesson is kept: the new candidate is archived, and says what it repeats.
    kept = [
        entry
        for entry in vault.list_lessons(project["root"], project["private"])
        if not entry["archived"]
    ]
    assert [entry["id"] for entry in kept] == [existing]
    assert _block(project, new)["challenge"]["repeats"] == existing


async def test_the_same_mistake_in_another_file_is_shown_and_widens_the_trigger(
    project, worker
) -> None:
    # LAITS-11: build 1's lesson named items.py and build 2's tags.py, with no reason class in
    # common here, so only the rules' words say it is the same mistake.
    worker(_stand)
    existing = _candidate(
        project,
        build="build-1",
        rule="Return [] for empty and whitespace-only input to split_items.",
        reason="split_items('') returned [''] and was sent back.",
        paths=["calc/split.py"],
        reason_classes=[],
    )
    await _challenge(P, existing)

    fake = worker(_repeats(existing))
    new = _candidate(
        project,
        build="build-2",
        rule="Return [] for empty and whitespace-only input to split_tags.",
        reason="split_tags('  ') returned [''] and was sent back.",
        paths=["calc/"],
        reason_classes=["regression"],
    )
    await _challenge(P, new)

    prompt = fake.calls[0]["prompt"]
    assert existing in prompt  # shown although its trigger does not overlap
    assert "another file" in prompt  # and told a new place is still the same lesson
    after = _block(project, existing)
    assert lessons.builds(after) == ["build-1", "build-2"]
    assert after["state"] == "promoted"
    assert after["trigger"]["paths"] == ["calc/split.py", "calc/"]


async def test_a_lesson_with_no_trigger_or_words_in_common_is_not_shown() -> None:
    mine = {
        "rule": "Return [] for empty input to split_items.",
        "trigger": {"paths": ["calc/split.py"], "capability": None, "reason_classes": []},
    }
    other = {
        "id": "src-other",
        "archived": False,
        "lesson": {
            "state": "candidate",
            "rule": "Pin the server version in the lockfile.",
            "trigger": {"paths": ["web/x.ts"], "capability": None, "reason_classes": []},
        },
    }
    assert lesson_challenger.overlapping("src-me", mine, [other]) == []


async def test_a_repeat_naming_a_lesson_not_shown_is_not_recorded(project, worker) -> None:
    worker(_repeats("src-000000000000"))
    lesson_id = _candidate(project)
    await _challenge(P, lesson_id)
    block = _block(project, lesson_id)
    assert block["challenge"]["verdict"] == "stand" and block["state"] == "candidate"
    assert lessons.builds(block) == ["build-1"]
    (firing,) = await _firings()
    assert "was not recorded" in firing["detail"]


async def test_two_candidates_naming_each_other_keep_one(project, worker) -> None:
    """Challenges run one at a time: the second is not shown the first once it is archived."""
    first = _candidate(project, build="build-1")
    second = _candidate(project, build="build-2", rule="Check for '' before split().")
    other = {first: second, second: first}

    def answer(prompt: str) -> Dict[str, Any]:
        challenged = re.search(r'"id": "(src-[0-9a-f]+)"', prompt).group(1)
        shown = other[challenged] in prompt.split("Lessons already kept", 1)[1]
        return {
            "verdict": "stand",
            "reason": "Same.",
            "repeats": other[challenged] if shown else None,
        }

    worker(answer)
    await _challenge(P, first, second)
    kept = [e for e in vault.list_lessons(project["root"], project["private"]) if not e["archived"]]
    assert len(kept) == 1
    assert sorted(lessons.builds(kept[0]["lesson"])) == ["build-1", "build-2"]


async def test_overlap_ranks_shared_paths_first() -> None:
    mine = {"paths": ["calc/split.py"], "capability": None, "reason_classes": ["defect"]}

    def kept(entry_id: str, trigger: Dict[str, Any], state: str = "candidate", archived=False):
        return {
            "id": entry_id,
            "archived": archived,
            "lesson": {"state": state, "trigger": trigger},
        }

    listed = [
        kept("src-class", {"paths": [], "capability": None, "reason_classes": ["defect"]}),
        kept("src-glob", {"paths": ["calc/*.py"], "capability": None, "reason_classes": []}),
        kept("src-none", {"paths": ["web/x.ts"], "capability": None, "reason_classes": []}),
        kept("src-gone", {"paths": ["calc/split.py"]}, state="rejected"),
        kept("src-arch", {"paths": ["calc/split.py"]}, archived=True),
    ]
    for entry in listed:
        entry["lesson"]["trigger"].setdefault("reason_classes", [])
    assert [
        o["id"] for o in lesson_challenger.overlapping("src-me", {"trigger": mine}, listed)
    ] == [
        "src-glob",
        "src-class",
    ]
