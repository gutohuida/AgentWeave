"""The one-time lesson pass: 'Turn old lessons into items'
(`lessons-are-items-with-a-trigger-scope-and-life-cycle`, FR-11 `one-time-pass-runs-once`).

A throwaway project -- the test's own `tmp_path`, a git repository whose `master` holds
`calc/split.py` -- with three seeded retrospective sources and the facts distilled from them. One
press makes one deriver call per source, writes the candidates through `lessons.py` and challenges
each, archives the sources and the facts citing only them (both still readable by id), and reports
the counts on its firing; a second press is refused `already_run`. Both workers are faked: what is
checked is what the Hub does with their answers.
"""

from __future__ import annotations

import asyncio
import re
import subprocess
from pathlib import Path
from typing import Any, Callable, Dict, List

import pytest

from hub import lesson_challenger, lesson_pass, lessons, manager, vault
from hub.db.engine import async_session_factory
from hub.send_back_lessons import Answer, Draft
from hub.worker import WorkerResult, WorkerUsage

from .conftest import TEST_PROJECT_ID

pytestmark = pytest.mark.asyncio

P = TEST_PROJECT_ID
BASE = f"/api/v1/projects/{P}"
RUN = f"{BASE}/manager/jobs/lesson-pass/run"
HAIKU = "claude-haiku-4-5-20251001"
_SOURCE = re.compile(r'"id": "(src-[0-9a-f]+)"')


class Deriver:
    """Stands in for the pass's `run_worker`: *answer* maps the source id the prompt shows to the
    lessons drafted from it; *fail* makes every spawn fail."""

    def __init__(self, answer: Callable[[str], List[Dict[str, Any]]], fail: bool = False):
        self.answer = answer
        self.fail = fail
        self.sources: List[str] = []

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        assert kwargs["kind"] == lesson_pass.JOB and kwargs["initiator"] == "operator"
        source = _SOURCE.search(kwargs["prompt"]).group(1)
        self.sources.append(source)
        await asyncio.sleep(0)
        usage = WorkerUsage(input_tokens=100, output_tokens=20, cost_usd_micros=900)
        if self.fail:
            return WorkerResult("spawn_failed", error="boom", usage=usage)
        drafts = [Draft(**d) for d in self.answer(source)]
        return WorkerResult("ok", parsed=Answer(lessons=drafts), usage=usage, duration_ms=3)


class Challenger:
    """Stands in for the challenger's `run_worker`: rejects a rule rewriting from scratch, else stands."""

    def __init__(self) -> None:
        self.calls = 0

    async def __call__(self, **kwargs: Any) -> WorkerResult:
        self.calls += 1
        await asyncio.sleep(0)
        rejects = "from scratch" in kwargs["prompt"]
        answer = {
            "verdict": "reject" if rejects else "stand",
            "reason": (
                "The report shows one case, not always." if rejects else "The report shows it."
            ),
            "repeats": None,
        }
        return WorkerResult(
            "ok",
            parsed=lesson_challenger.Answer(**answer),
            usage=WorkerUsage(input_tokens=30, output_tokens=8, cost_usd_micros=200),
            duration_ms=3,
        )


def _git(root: Path, *args: str) -> None:
    subprocess.run(["git", *args], cwd=root, check=True, capture_output=True)


async def _job(app, auth_headers, key: str, name: str) -> None:
    made = await app.post(
        f"{BASE}/runners",
        json={"name": name, "cli": "claude", "model": HAIKU},
        headers=auth_headers,
    )
    assert made.status_code == 201, made.text
    patched = await app.patch(
        f"{BASE}/manager/jobs/{key}",
        json={"enabled": True, "runner_id": made.json()["id"]},
        headers=auth_headers,
    )
    assert patched.status_code == 200, patched.text


def _fact(root: Path, private: Path, claim: str, *sources: str) -> str:
    return vault.add_fact(
        root,
        private,
        claim=claim,
        citations=[
            {"source": s, "quote": "Lessons.", "line_start": 1, "line_end": 1} for s in sources
        ],
        visibility="tracked",
        made_by={"job": "vault-distillation", "model": "m"},
    )["id"]


@pytest.fixture
async def project(app, auth_headers, tmp_path, monkeypatch) -> Dict[str, Any]:
    """Both jobs on, with runners; `master` holding calc/split.py; three retrospective sources,
    each with a fact citing only it, a business source, and a fact citing a retrospective and the
    business source."""
    (tmp_path / "calc").mkdir()
    (tmp_path / "calc" / "split.py").write_text("def split(text):\n    return text.split()\n")
    _git(tmp_path, "init", "-q", "-b", "master")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "add", "calc/split.py")
    _git(tmp_path, "-c", "user.email=t@t", "-c", "user.name=t", "commit", "-q", "-m", "split")
    await _job(app, auth_headers, manager.LESSON_PASS, "deriver")
    await _job(app, auth_headers, manager.LESSON_CHALLENGER, "challenger")
    settings = await app.get(f"{BASE}/vault/settings", headers=auth_headers)
    root, private = tmp_path, Path(settings.json()["effective_private_location"])
    retros = [
        vault.add_source(
            root,
            private,
            name=f"Build retrospective of Feature {n}, 2026-11-0{n}",
            type="document",
            content="Lessons.\n\n- Handle the empty input before splitting.\n",
            visibility="tracked",
            dated=f"2026-11-0{n}",
            made_by={"job": vault.LESSON_JOB},
        )["id"]
        for n in (1, 2, 3)
    ]
    business = vault.add_source(
        root,
        private,
        name="Pricing rules",
        type="document",
        content="Lessons.\n",
        visibility="tracked",
    )["id"]
    only = [
        _fact(root, private, f"Retrospective {n} says split empty input.", source)
        for n, source in enumerate(retros)
    ]
    mixed = _fact(root, private, "Pricing cites a retrospective too.", retros[0], business)
    challenger = Challenger()
    monkeypatch.setattr(lesson_challenger, "run_worker", challenger)
    return {
        "root": root,
        "private": private,
        "retros": retros,
        "business": business,
        "only": only,
        "mixed": mixed,
        "challenger": challenger,
    }


def _install(monkeypatch, deriver: Deriver) -> Deriver:
    monkeypatch.setattr(lesson_pass, "run_worker", deriver)
    return deriver


def _drafts(project: Dict[str, Any]) -> Callable[[str], List[Dict[str, Any]]]:
    """Source 1: a lesson that stands. Source 2: one the model rejects, and one with no trigger,
    which is never written. Source 3: one naming a path not on master, which the Hub rejects."""
    first, second, third = project["retros"]

    def answer(source: str) -> List[Dict[str, Any]]:
        if source == first:
            return [
                {
                    "rule": "Handle the empty input before splitting.",
                    "reason": "The retrospective records split() crashing on ''.",
                    "paths": ["calc/split.py"],
                    "cites": [project["only"][0], "ttr-nothing-here"],
                }
            ]
        if source == second:
            return [
                {
                    "rule": "Always rewrite the splitter from scratch.",
                    "reason": "The retrospective mentions a rewrite.",
                    "paths": ["calc/*.py"],
                    "reason_classes": ["defect"],
                },
                {"rule": "Be careful.", "reason": "It went badly.", "cites": []},
            ]
        if source == third:
            return [
                {
                    "rule": "Guard the joiner.",
                    "reason": "The retrospective records the joiner failing.",
                    "paths": ["calc/join.py"],
                }
            ]
        return []

    return answer


async def _firings() -> List[Dict[str, Any]]:
    async with async_session_factory() as db:
        return await manager.list_firings(db, P, job=manager.LESSON_PASS)


async def _press(app, auth_headers):
    pressed = await app.post(RUN, headers=auth_headers)
    await lesson_pass.settled()
    await lesson_challenger.settled()
    return pressed


# ---------------------------------------------------------------------------
# one-time-pass-runs-once
# ---------------------------------------------------------------------------


async def test_the_pass_turns_each_retrospective_into_challenged_candidates_once(
    app, auth_headers, project, monkeypatch
) -> None:
    deriver = _install(monkeypatch, Deriver(_drafts(project)))
    root, private = project["root"], project["private"]

    pressed = await _press(app, auth_headers)
    assert pressed.status_code == 202, pressed.text

    # One deriver call per retrospective source, and none for the business source.
    assert sorted(deriver.sources) == sorted(project["retros"])

    # Candidates written through lessons.py, with the pass as origin, each then challenged.
    made = [
        entry
        for entry in vault.list_lessons(root, private)
        if entry["lesson"]["origin"]["kind"] == "one-time-pass"
    ]
    assert len(made) == 3  # the trigger-less draft was refused
    by_rule = {entry["lesson"]["rule"]: entry["lesson"] for entry in made}
    stood = by_rule["Handle the empty input before splitting."]
    assert stood["state"] == "candidate" and stood["challenge"]["verdict"] == "stand"
    assert stood["origin"]["source"] == project["retros"][0]
    # It cites its source and the fact that resolves; the citation naming nothing is dropped.
    assert stood["cites"] == [project["retros"][0], project["only"][0]]
    rejected = by_rule["Always rewrite the splitter from scratch."]
    assert (
        rejected["state"] == "rejected" and rejected["challenge"]["model"] != lesson_challenger.HUB
    )
    pathless = by_rule["Guard the joiner."]
    assert (
        pathless["state"] == "rejected" and pathless["challenge"]["model"] == lesson_challenger.HUB
    )
    assert project["challenger"].calls == 2  # the Hub decided the third with no model

    # The sources and the facts citing only them are archived, gone from the map, readable by id.
    listed = {entry["id"] for entry in vault.build_map(root, private)}
    for entry_id in project["retros"] + project["only"]:
        assert entry_id not in listed
        read = vault.read_entry(root, private, entry_id)
        assert read is not None and read["archived"] is True
    assert {project["business"], project["mixed"]} <= listed

    # The operator sees the counts on the firing, with the rollback list.
    firings = await _firings()
    assert len(firings) == 1
    firing = firings[0]
    assert firing["outcome"] == "written" and firing["initiator"] == "operator"
    assert firing["made"] == 3 and firing["rejected"] == 2 and firing["promoted"] == 0
    assert sorted(firing["archived_sources"]) == sorted(project["retros"])
    assert "3 candidate lessons made from 3 sources: 2 rejected, 0 promoted" in firing["detail"]

    # A second start is refused as already run, and asks no model.
    again = await _press(app, auth_headers)
    assert again.status_code == 409, again.text
    assert again.json()["detail"]["code"] == lesson_pass.ALREADY_RUN
    assert len(deriver.sources) == 3
    assert len(await _firings()) == 1


async def test_restoring_the_listed_sources_brings_their_facts_back(
    app, auth_headers, project, monkeypatch
) -> None:
    _install(monkeypatch, Deriver(_drafts(project)))
    await _press(app, auth_headers)
    archived = (await _firings())[0]["archived_sources"]
    for source_id in archived:
        restored = await app.post(f"{BASE}/vault/sources/{source_id}/restore", headers=auth_headers)
        assert restored.status_code == 200, restored.text
    listed = {e["id"] for e in vault.build_map(project["root"], project["private"])}
    assert set(project["retros"] + project["only"]) <= listed


async def test_a_failed_call_archives_nothing_and_the_pass_can_run_again(
    app, auth_headers, project, monkeypatch
) -> None:
    deriver = _install(monkeypatch, Deriver(_drafts(project), fail=True))
    await _press(app, auth_headers)
    assert len(deriver.sources) == 3
    firing = (await _firings())[0]
    assert firing["outcome"] == "failed" and firing["archived_sources"] == []
    assert firing["made"] == 0
    listed = {e["id"] for e in vault.build_map(project["root"], project["private"])}
    assert set(project["retros"]) <= listed

    deriver.fail = False
    pressed = await _press(app, auth_headers)
    assert pressed.status_code == 202, pressed.text
    assert (await _firings())[0]["outcome"] == "written"


async def test_lesson_items_and_ordinary_sources_are_not_sent(
    app, auth_headers, project, monkeypatch
) -> None:
    lessons.write_candidate(
        project["root"],
        project["private"],
        rule="Keep the splitter pure.",
        reason="A newer lesson.",
        cites=[project["business"]],
        origin={"kind": "retrospective", "build": None},
        paths=["calc/split.py"],
        made_by={"job": vault.LESSON_JOB},
    )
    deriver = _install(monkeypatch, Deriver(lambda source: []))
    await _press(app, auth_headers)
    assert sorted(deriver.sources) == sorted(project["retros"])


# ---------------------------------------------------------------------------
# it never runs on its own, and refuses while it cannot run
# ---------------------------------------------------------------------------


async def test_the_job_fires_only_on_its_button(app, auth_headers) -> None:
    listed = (await app.get(f"{BASE}/manager/jobs", headers=auth_headers)).json()["jobs"]
    job = next(job for job in listed if job["key"] == manager.LESSON_PASS)
    assert job["trigger"] == "button" and job["mode"] is None
    assert job["firing_choice"] == {
        "button": "Turn old lessons into items",
        "where": "the Manager page",
        "automatic": None,
    }
    refused = await app.patch(
        f"{BASE}/manager/jobs/{manager.LESSON_PASS}",
        json={"mode": "automatic"},
        headers=auth_headers,
    )
    assert refused.status_code == 400, refused.text


async def test_the_button_is_refused_while_the_job_is_off(app, auth_headers) -> None:
    refused = await app.post(RUN, headers=auth_headers)
    assert refused.status_code == 409, refused.text
    assert refused.json()["detail"]["code"] == lesson_pass.DISABLED
