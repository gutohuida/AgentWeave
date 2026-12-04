"""The one-off alias pass: 'Add aliases' (`agents-can-search-and-navigate-the-vault` FR-9).

Facts written before distillation asked for aliases have none. One press gives every fact without
aliases one to five that its claim does not already hold, and changes nothing else in it; a fact
the pass fails on, and one that has aliases already, is left byte for byte as it was; it reports
how many got aliases, were skipped and failed, and its cost; a second press sends only the facts
still without aliases. The worker is faked: what is checked is what the Hub does with its answer.
"""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Dict, List

import pytest
from sqlalchemy import literal_column, select

from hub import manager, vault, vault_aliases
from hub.db.engine import async_session_factory
from hub.db.models import EventLog
from hub.runner_adapters.one_shot import WorkerUsage
from hub.worker import WorkerResult

pytestmark = pytest.mark.asyncio

BASE = "/api/v1/projects/proj-test"
JOB = "vault-alias-pass"
RUN = f"{BASE}/manager/jobs/{JOB}/run"
HAIKU = "claude-haiku-4-5-20251001"
_ID = re.compile(r"^(fct-[0-9a-f]{12}): (.*)$", re.M)


class Worker:
    """Stands in for `run_worker`: answers each fact of the prompt with `answer(id, claim)`, a list
    of aliases or None to leave the fact out; `fail` makes the whole spawn fail."""

    def __init__(self, answer, fail=False) -> None:
        self.answer = answer
        self.fail = fail
        self.sent: List[str] = []
        self.calls = 0

    async def __call__(self, **kwargs) -> WorkerResult:
        self.calls += 1
        assert kwargs["kind"] == JOB and kwargs["initiator"] == "operator"
        facts = _ID.findall(kwargs["prompt"])
        self.sent += [fact_id for fact_id, _ in facts]
        usage = WorkerUsage(input_tokens=100, output_tokens=20, cost_usd_micros=1500)
        if self.fail:
            return WorkerResult("spawn_failed", error="boom", usage=usage)
        answered = []
        for fact_id, claim in facts:
            aliases = self.answer(fact_id, claim)
            if aliases is not None:
                answered.append(vault_aliases.FactAliases(id=fact_id, aliases=aliases))
        return WorkerResult("ok", parsed=vault_aliases.Aliased(facts=answered), usage=usage)


async def _private_root() -> Path:
    async with async_session_factory() as db:
        settings = await vault.get_settings(db, "proj-test")
    return Path(settings["effective_private_location"])


async def _configure(app, auth_headers, *, enabled=True, runner=True) -> None:
    fields: Dict = {"enabled": enabled}
    if runner:
        made = await app.post(
            f"{BASE}/runners",
            json={"name": "aliaser", "cli": "claude", "model": HAIKU},
            headers=auth_headers,
        )
        assert made.status_code == 201, made.text
        fields["runner_id"] = made.json()["id"]
    patched = await app.patch(f"{BASE}/manager/jobs/{JOB}", json=fields, headers=auth_headers)
    assert patched.status_code == 200, patched.text


def _facts(root: Path, private: Path, count: int, *, aliases=None) -> List[str]:
    source = vault.add_source(
        root,
        private,
        name=f"Notes {count} {aliases}",
        type="document",
        content="Line one.\n",
        visibility="tracked",
    )["id"]
    return [
        vault.add_fact(
            root,
            private,
            claim=f"Fact number {i} about the release train",
            citations=[{"source": source, "quote": "Line one.", "line_start": 1, "line_end": 1}],
            visibility="tracked",
            made_by={"job": "vault-distillation", "model": "m"},
            aliases=aliases,
        )["id"]
        for i in range(count)
    ]


def _bytes(root: Path, fact_id: str) -> bytes:
    return (root / "knowledge" / "facts" / f"{fact_id}.json").read_bytes()


def _read(root: Path, fact_id: str) -> dict:
    return json.loads(_bytes(root, fact_id))


async def _firings() -> list:
    async with async_session_factory() as db:
        rows = (
            (
                await db.execute(
                    select(EventLog)
                    .where(EventLog.event_type == manager.FIRED_EVENT)
                    .order_by(EventLog.timestamp, literal_column("event_logs.rowid"))
                )
            )
            .scalars()
            .all()
        )
    return [row.data for row in rows if (row.data or {}).get("job") == JOB]


async def test_alias_pass_adds_only(app, auth_headers, tmp_path, monkeypatch) -> None:
    """alias-pass-adds-only."""
    private = await _private_root()
    bare = _facts(tmp_path, private, 40)
    aliased = _facts(tmp_path, private, 5, aliases=["rollout"])
    failing = set(bare[:2])
    echoing = bare[2]  # answered with one alias its claim already holds
    before = {fact_id: _bytes(tmp_path, fact_id) for fact_id in bare + aliased}

    def answer(fact_id: str, claim: str):
        if fact_id in failing:
            return None
        if fact_id == echoing:
            return ["release train", "ship schedule"]
        return ["ship schedule", "deploy cadence"]

    fake = Worker(answer)
    monkeypatch.setattr(vault_aliases, "run_worker", fake)
    await _configure(app, auth_headers)

    started = await app.post(RUN, headers=auth_headers)
    assert started.status_code == 202, started.text
    await vault_aliases.settled()

    assert sorted(fake.sent) == sorted(bare)
    for fact_id in bare:
        if fact_id in failing:
            continue
        after = _read(tmp_path, fact_id)
        old = json.loads(before[fact_id])
        assert 1 <= len(after["aliases"]) <= 5
        claim = after["claim"].casefold()
        assert all(alias.casefold() not in claim for alias in after["aliases"])
        assert {k: v for k, v in after.items() if k != "aliases"} == old
        for key in ("id", "claim", "citations", "sources", "visibility"):
            assert after[key] == old[key]
    assert _read(tmp_path, echoing)["aliases"] == ["ship schedule"]
    for fact_id in list(failing) + aliased:
        assert _bytes(tmp_path, fact_id) == before[fact_id]

    [firing] = await _firings()
    assert (firing["aliased"], firing["failed"], firing["skipped"]) == (38, 2, 5)
    assert sorted(firing["failed_facts"]) == sorted(failing)
    assert firing["outcome"] == "written" and firing["trigger"] == "button"
    assert firing["usage"]["cost_usd_micros"] == 2 * 1500  # two batches of at most 25
    assert "38 facts got aliases, 5 skipped" in firing["detail"]
    assert "2 failed" in firing["detail"] and "$0.0030" in firing["detail"]
    assert firing["run_id"].startswith("mrun-") and firing["initiator"] == "operator"

    # The run log shows the report and its cost.
    log = (await app.get(f"{BASE}/manager/runs", params={"job": JOB}, headers=auth_headers)).json()
    [run] = log["runs"]
    assert run["detail"] == firing["detail"] and run["usage"]["cost_usd_micros"] == 3000

    # Again: only the two still without aliases go to the worker.
    fake.sent.clear()
    failing.clear()  # the worker answers them this time
    again = await app.post(RUN, headers=auth_headers)
    assert again.status_code == 202, again.text
    await vault_aliases.settled()
    assert sorted(fake.sent) == sorted(bare[:2])
    latest = (await _firings())[-1]
    assert (latest["aliased"], latest["failed"], latest["skipped"]) == (2, 0, 43)


async def test_a_failed_spawn_leaves_every_fact_as_it_was(
    app, auth_headers, tmp_path, monkeypatch
) -> None:
    private = await _private_root()
    bare = _facts(tmp_path, private, 3)
    before = {fact_id: _bytes(tmp_path, fact_id) for fact_id in bare}
    monkeypatch.setattr(vault_aliases, "run_worker", Worker(lambda *_: ["x"], fail=True))
    await _configure(app, auth_headers)
    assert (await app.post(RUN, headers=auth_headers)).status_code == 202
    await vault_aliases.settled()
    assert {fact_id: _bytes(tmp_path, fact_id) for fact_id in bare} == before
    [firing] = await _firings()
    assert firing["outcome"] == "failed" and firing["failed"] == 3
    assert "boom" in firing["detail"]
    assert "1 batch;" in firing["detail"] and "1 batches" not in firing["detail"]


async def test_a_private_facts_stub_is_not_written(
    app, auth_headers, tmp_path, monkeypatch
) -> None:
    private = await _private_root()
    source = vault.add_source(
        tmp_path,
        private,
        name="Private",
        type="document",
        content="Line one.\n",
        visibility="private",
    )["id"]
    fact_id = vault.add_fact(
        tmp_path,
        private,
        claim="A private rule about refunds",
        citations=[{"source": source, "quote": "Line one.", "line_start": 1, "line_end": 1}],
        visibility="private",
        made_by={"job": "vault-distillation", "model": "m"},
    )["id"]
    stub = _bytes(tmp_path, fact_id)
    monkeypatch.setattr(vault_aliases, "run_worker", Worker(lambda *_: ["reimbursement"]))
    await _configure(app, auth_headers)
    assert (await app.post(RUN, headers=auth_headers)).status_code == 202
    await vault_aliases.settled()
    assert _bytes(tmp_path, fact_id) == stub
    record = json.loads((private / "facts" / f"{fact_id}.json").read_text(encoding="utf-8"))
    assert record["aliases"] == ["reimbursement"]


async def test_the_button_says_why_it_cannot_start(app, auth_headers, monkeypatch) -> None:
    fake = Worker(lambda *_: ["x"])
    monkeypatch.setattr(vault_aliases, "run_worker", fake)
    off = await app.post(RUN, headers=auth_headers)
    assert off.status_code == 409
    assert off.json()["detail"]["code"] == "disabled"
    assert "off" in off.json()["detail"]["reason"]

    await _configure(app, auth_headers, runner=False)
    bare = await app.post(RUN, headers=auth_headers)
    assert bare.status_code == 409 and bare.json()["detail"]["code"] == "no_runner"
    assert fake.calls == 0


async def test_a_second_press_while_it_runs_says_so(app, auth_headers, monkeypatch) -> None:
    await _configure(app, auth_headers)
    vault_aliases._passing.add("proj-test")
    try:
        busy = await app.post(RUN, headers=auth_headers)
    finally:
        vault_aliases._passing.discard("proj-test")
    assert busy.status_code == 409
    assert busy.json()["detail"]["code"] == "already_running"
    assert "already running" in busy.json()["detail"]["reason"]


async def test_the_job_is_listed_with_its_button_and_no_mode(app, auth_headers) -> None:
    jobs = (await app.get(f"{BASE}/manager/jobs", headers=auth_headers)).json()["jobs"]
    job = next(job for job in jobs if job["key"] == JOB)
    assert job["firing_choice"]["button"] == "Add aliases"
    assert job["firing_choice"]["automatic"] is None and job["mode"] is None
    assert job["usage_total"]["firings"] == 0
    refused = await app.patch(
        f"{BASE}/manager/jobs/{JOB}", json={"mode": "automatic"}, headers=auth_headers
    )
    assert refused.status_code == 400


async def test_the_rule_keeps_at_most_five_none_in_the_claim() -> None:
    claim = "Refresh the UI bundle after a hub/ui change"
    kept = vault.fact_aliases(
        claim,
        [
            "ui bundle",
            "make ui",
            "rebuild",
            "REBUILD",
            " static  assets ",
            "",
            7,
            "x" * 61,
            "frontend",
            "vite build",
            "dist",
            "seventh",
        ],
    )
    assert kept == ["make ui", "rebuild", "static assets", "frontend", "vite build"]
