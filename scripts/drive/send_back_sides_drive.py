"""Acceptance drive for "Every send-back says whose fault it was"
(spec/changes/every-send-back-says-whose-fault-it-was, FR-1 side-on-every-send-back, criterion
drive-sides-fire-end-to-end). Written failing first (ESBSW-1): on the pre-build code no send-back
carries a side, `update_task` knows no `fault_side` or `contest_side`, and there is no
`send-back-classifier` job.

Drives a Hub on :8010 (never :8000). By default it starts one from THIS checkout's source on
`--port` with a scratch database of its own, and stops it at the end; `--hub URL` uses a Hub already
answering there instead (then the classifier's cited line and the backfill's seeded history cannot be
read or written, since both need the Hub's database). Every run makes its own scratch under
~/Documents/aw-sbs-<time>/ and removes it and its project at the end (`--keep` leaves them).

The scratch project has two agents bound to one Haiku runner, `builder` and `reviewer`, the
`send-back-classifier` manager job switched on (automatic) with that runner and Haiku, and one
check: pytest over the whole tree at the review phase, so a task's completion runs it. main's tests
pass; task B adds `test_seeded.py`, which always fails, so its check fails on the seeded test.

The agents' moves are made through the agents' own routes (`/agent-actions/...`, what the MCP
`update_task` and `read_model_record` call) with run credentials the drive mints in the scratch
database: one running Run per agent and task, each builder run carrying a Haiku turn-usage row, so
the model record has a building model (Haiku) for both tasks without spending a build turn. The
classifier is the only real model turn in the drive. Run rows stay `running` while the drive acts,
which also keeps the Hub from staffing its own review of task A.

Stages (criterion order; each prints `check <stage>: pass|fail -- detail`, sampling every 5 s):
  reviewer-refused-then-accepted  builder completes A (its check passes); reviewer takes it into
           review and sends it back as broken-check with notes but no fault_side. PASS needs: 422
           `send_back_needs_a_side` naming the five sides; for 30 s the task stays under_review with
           no new transition; then the same send-back with fault_side=work is stored side work,
           decided by reviewer, basis the reviewer's notes.
  check-send-back-pending  builder completes B; the seeded test fails its check and the Hub sends
           it back. PASS needs: a recorded completed -> revision_needed by the checks, whose side is
           observed `pending` (with a basis) before any label.
  classifier-labelled  PASS needs: within 180 s the side is settled by the classifier, not pending,
           its basis a line that occurs in that check run's stored output.
  contested-then-settled  builder contests B's side with a sentence. PASS needs: the contest is
           accepted and read back contested; while contested, read_model_record's Haiku row counts
           it under contested and not under work; within 180 s the classifier settles it
           (decided_by classifier, not contested) and the record then counts it under the settled
           side.
  backfill-twice  three send-backs with no side are written straight into the scratch database's
           task_transitions, as history from before the change. PASS needs: the first press of
           "Label past send-backs" (POST manager/jobs/send-back-classifier/run) gives every
           send-back in the project a side, the seeded ones decided by backfill with a basis, with
           every reason_class and reason byte-for-byte unchanged; the second press changes no
           side row.

Ends with one baseline line per check,
  check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <first failing assertion>
for the criterion and each stage, which is what the drive task's `drive_baseline` evidence carries.
Exit 1 when any check fails.

    py -3.11 scripts/drive/send_back_sides_drive.py --port 8010
    py -3.11 scripts/drive/send_back_sides_drive.py --port 8010 --keep
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request
from datetime import datetime, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL_KEY = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial" / "bootstrap-key.txt"
SCRATCH = pathlib.Path.home() / "Documents" / f"aw-sbs-{time.strftime('%H%M%S')}"
HAIKU = "claude-haiku-5-5"
GIT_ID = ["-c", "user.name=sbs", "-c", "user.email=sbs@drive"]
JOB = "send-back-classifier"
SIDES = ("work", "spec", "harness", "merge", "paperwork")
SAMPLE = 5
CLASSIFIER_WAIT = 180
CRITERION = "drive-sides-fire-end-to-end"
STAGES = (
    "reviewer-refused-then-accepted",
    "check-send-back-pending",
    "classifier-labelled",
    "contested-then-settled",
    "backfill-twice",
)

PASSING = "def test_ok():\n    assert 1 + 1 == 2\n"
SEEDED = (
    "def test_seeded():\n"
    "    assert 1 + 1 == 3, 'seeded failure: the drive configured this check to fail'\n"
)
REVIEW_NOTES = (
    "The drive script this task added exits 0 when its own assertion fails; make it exit "
    "non-zero on a failed assertion."
)
CONTEST = (
    "The failing test is test_seeded.py, which the drive seeded to fail on purpose; the check "
    "was configured to fail, so this is not my work's fault."
)

#: Each stage's first failing assertion, or None once it has run clean; absent until reached.
stages: dict[str, str | None] = {}
failures: list[str] = []


def note(text: str) -> None:
    print(f"       {text}", flush=True)


def stage_result(name: str, problems: list[str], detail: str = "") -> None:
    stages[name] = problems[0] if problems else None
    if problems:
        failures.append(name)
    shown = "; ".join(problems) if problems else detail
    print(f"check {name}: {'fail' if problems else 'pass'}" + (f" -- {shown}" if shown else ""),
          flush=True)


# --- the Hub -----------------------------------------------------------------------------------


class Hub:
    def __init__(self, url: str, key: str) -> None:
        if url.rstrip("/").endswith(":8000"):
            raise SystemExit(":8000 is the operator's real instance. Never drive it.")
        self.url, self.key = url.rstrip("/"), key

    def request(
        self, method: str, path: str, body: object = None, key: str | None = None
    ) -> tuple[int, object]:
        req = urllib.request.Request(self.url + "/api/v1" + path, method=method)
        req.add_header("Authorization", f"Bearer {key or self.key}")
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data, timeout=180) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except urllib.error.URLError as exc:
            return 0, str(exc)
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, raw.decode("utf-8", "replace")

    def call(self, method: str, path: str, body: object = None) -> object:
        status, res = self.request(method, path, body)
        if status >= 300 or status == 0:
            raise RuntimeError(f"{method} {path} -> {status}: {json.dumps(res)[:800]}")
        return res


def hub_key(url: str) -> str:
    if os.environ.get("AW_KEY"):
        return os.environ["AW_KEY"]
    if url.rstrip("/").endswith(":8010") and TRIAL_KEY.exists():
        return TRIAL_KEY.read_text(encoding="utf-8").strip()
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/setup/token", timeout=10) as r:
        return json.loads(r.read())["api_key"]


def start_hub(port: int, home: pathlib.Path, key: str) -> subprocess.Popen:
    """A Hub from this checkout's source, on a scratch database. Nothing of the shell's own Hub
    reaches it: a drive run inside an agent turn inherits that turn's HUB_URL and credential."""
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{(home / 'hub.db').as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = key
    log = open(home / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hub.main:app", "--port", str(port), "--host",
         "127.0.0.1"],
        cwd=str(REPO / "hub"),
        env=env,
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    hub = Hub(f"http://127.0.0.1:{port}", key)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"the Hub exited ({proc.returncode}); see {home / 'hub.log'}")
        if hub.request("GET", "/projects")[0] == 200:
            return proc
        time.sleep(1)
    stop_hub(proc)
    raise SystemExit(f"the Hub did not come up; see {home / 'hub.log'}")


def stop_hub(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


# --- scratch -----------------------------------------------------------------------------------


def git(cwd: pathlib.Path, *args: str) -> str:
    done = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} in {cwd}: {done.stderr.strip()[:500]}")
    return done.stdout.strip()


def rmtree(path: pathlib.Path) -> None:
    """Git marks objects read-only on Windows: clear the bit and retry."""

    def force(func, target, _exc):  # noqa: ANN001
        os.chmod(target, 0o700)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=force)
    if path.exists():
        print(f"  !! {path} still exists after removal")


class Db:
    """The scratch Hub's database, for what no route serves: minting run credentials, the check
    run's stored output, and history from before the change."""

    def __init__(self, path: pathlib.Path | None) -> None:
        self.path = path

    def need(self, what: str) -> pathlib.Path:
        if self.path is None or not self.path.exists():
            raise RuntimeError(f"{what} needs the Hub's database: run without --hub")
        return self.path

    def rows(self, sql: str, *params: object) -> list[tuple]:
        con = sqlite3.connect(f"file:{self.need('reading').as_posix()}?mode=ro", uri=True)
        try:
            return con.execute(sql, params).fetchall()
        finally:
            con.close()

    def write(self, sql: str, *params: object) -> None:
        con = sqlite3.connect(self.need("writing").as_posix(), timeout=30)
        try:
            con.execute(sql, params)
            con.commit()
        finally:
            con.close()

    def run_credential(self, project_id: str, agent: str, task_id: str, model: str | None) -> str:
        """A running Run of *agent* bound to *task_id*, and its plaintext credential; with *model*,
        a turn-usage row naming it, as a finished build turn on that model would leave. The run is
        `autonomous`, as a flow's turn is: the column defaults to `operator`, and a run the
        operator started moves a loose task by hand (`is_free_mover`), needing no class or side."""
        sys.path.insert(0, str(REPO / "hub"))
        # Importing the Hub's models reads its configuration, which names no database by default.
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{self.need('minting').as_posix()}"
        from sqlalchemy import create_engine
        from sqlalchemy.orm import Session

        from hub.agent_auth import hash_run_token
        from hub.db.models import Run, TurnUsage

        token = "aw_run_" + secrets.token_urlsafe(24)
        run_id = "run-sbs-" + secrets.token_hex(5)
        engine = create_engine(f"sqlite:///{self.need('minting').as_posix()}")
        with Session(engine) as session:
            session.add(Run(id=run_id, project_id=project_id, agent=agent, task_id=task_id,
                            status="running", turn_depth=0, initiator="autonomous",
                            capability_token_hash=hash_run_token(token)))
            session.flush()
            if model:
                session.add(TurnUsage(id="tu-sbs-" + secrets.token_hex(5), run_id=run_id,
                                      project_id=project_id, agent=agent, status="unavailable",
                                      runner="claude", model=model))
            session.commit()
        engine.dispose()
        return token

    def end_runs(self, project_id: str) -> None:
        if self.path is not None and self.path.exists():
            self.write("update runs set status='completed' where project_id=? and id like "
                       "'run-sbs-%'", project_id)


class Project:
    """A scratch project on the Hub with `builder` and `reviewer` on one Haiku runner."""

    def __init__(self, hub: Hub, root: pathlib.Path) -> None:
        self.hub, self.root = hub, root
        #: What one stage leaves for the next: task ids and the builder's credential on B.
        self.state: dict[str, str] = {}
        self.id = hub.call("POST", "/projects/open", {"path": str(root)})["id"]
        note(f"project {self.id} at {root}")
        self.runner = hub.call(
            "POST", f"/projects/{self.id}/runners",
            {"name": "claude haiku (sbs)", "cli": "claude", "model": HAIKU},
        )["id"]
        for name in ("builder", "reviewer"):
            hub.call("POST", f"/projects/{self.id}/agents",
                     {"name": name, "runner_id": self.runner})

    def p(self, path: str) -> str:
        return f"/projects/{self.id}{path}"

    def apply_checks(self, checks: list, main_branch: str) -> tuple[int, object]:
        settings = self.hub.call("GET", self.p("/settings"))
        settings.update({"main_branch": main_branch, "checks": checks})
        return self.hub.request("PUT", self.p("/settings"), settings)

    def task_with_work(self, title: str, files: dict) -> str:
        """A hand-made task assigned to `builder`, its work *files* committed on its own branch.
        Created `pending`, so nothing starts a turn for it."""
        task = self.hub.call(
            "POST", self.p("/tasks"),
            {"title": title, "description": "send-back sides drive", "assignee": "builder"},
        )["id"]
        base = git(self.root, "rev-parse", "HEAD")
        branch = f"agentweave/task/{task}"
        git(self.root, "branch", branch, base)
        work = self.root.parent / f"work-{task}"
        git(self.root, "worktree", "add", "-q", str(work), branch)
        try:
            for rel, text in files.items():
                (work / rel).write_text(text, encoding="utf-8", newline="\n")
                git(work, "add", rel)
            git(work, "commit", "-qm", title)
        finally:
            git(self.root, "worktree", "remove", "--force", str(work))
        return task

    def task(self, task: str) -> dict:
        return self.hub.call("GET", self.p(f"/tasks/{task}"))

    def transitions(self, task: str) -> list[dict]:
        """The task's recorded moves, oldest first, as the route returns them."""
        rows = self.hub.call("GET", self.p(f"/tasks/{task}/transitions"))
        return list(rows.get("transitions") or [])

    def send_backs(self, task: str) -> list[dict]:
        return [r for r in self.transitions(task) if r.get("to_status") == "revision_needed"]

    def agent(self, token: str, method: str, path: str, body: object = None):
        return self.hub.request(method, "/agent-actions" + path, body, key=token)

    def firings(self) -> list[dict]:
        code, res = self.hub.request("GET", self.p(f"/manager/activity?job={JOB}"))
        return list((res or {}).get("firings") or []) if code == 200 else []

    def stop(self, agent: str) -> None:
        self.hub.request("POST", self.p(f"/agent/{agent}/stop"), {})

    def remove(self) -> None:
        for agent in ("builder", "reviewer"):
            self.stop(agent)
        code, res = self.hub.request("DELETE", f"/projects/{self.id}")
        note(f"removed project {self.id}: HTTP {code}" + ("" if code < 300 else f" {res}"))


def fault_of(row: dict | None) -> dict:
    return (row or {}).get("fault") or {}


def side_str(row: dict | None) -> str:
    f = fault_of(row)
    if not f:
        return "no fault field"
    return (f"side {f.get('side')!r} by {f.get('decided_by')!r}"
            f"{' contested' if f.get('contested') else ''}, basis {str(f.get('basis'))[:120]!r}")


def wait_for(test, seconds: float, every: float = SAMPLE):
    """Sample *test* every *every* seconds for up to *seconds*; its first truthy answer, or None."""
    deadline = time.time() + seconds
    while True:
        found = test()
        if found:
            return found
        if time.time() >= deadline:
            return None
        time.sleep(every)


def strings(value: object) -> list[str]:
    """Every string inside a JSON value, depth first."""
    if isinstance(value, str):
        return [value]
    if isinstance(value, dict):
        return [s for v in value.values() for s in strings(v)]
    if isinstance(value, list):
        return [s for v in value for s in strings(v)]
    return []


def haiku_row(record: object) -> dict:
    for row in (record or {}).get("models") or [] if isinstance(record, dict) else []:
        if row.get("model") == HAIKU:
            return row
    return {}


def charged(row: dict) -> dict:
    """The model row's send-backs by side: `work` from work_faults, the rest from fault_sides."""
    sides = row.get("fault_sides") or {}
    out = {"work": row.get("work_faults")}
    for key in ("spec", "harness", "merge", "paperwork", "pending", "contested"):
        out[key] = sides.get(key)
    return out


def expected_charges(rows: list[dict]) -> dict:
    """What the record should count for these send-backs (all on Haiku-built tasks)."""
    out = {k: 0 for k in ("work", "spec", "harness", "merge", "paperwork", "pending", "contested")}
    for row in rows:
        f = fault_of(row)
        if f.get("contested"):
            out["contested"] += 1
        elif f.get("side") in out:
            out[f["side"]] += 1
    return out


# --- the drive ---------------------------------------------------------------------------------


def complete_as_builder(project: Project, token: str, task: str) -> None:
    for status in ("in_progress", "completed"):
        code, res = project.agent(token, "PATCH", f"/tasks/{task}", {"status": status})
        note(f"builder moves {task} to {status}: HTTP {code}"
             + ("" if code < 300 else f" {json.dumps(res)[:300]}"))
        if code >= 300:
            raise RuntimeError(f"setup: the builder could not move {task} to {status}")


def stage_reviewer(project: Project, db: Db) -> None:
    name = STAGES[0]
    problems: list[str] = []
    task = project.task_with_work("Adds a.txt", {"a.txt": "a\n"})
    builder = db.run_credential(project.id, "builder", task, HAIKU)
    reviewer = db.run_credential(project.id, "reviewer", task, None)
    complete_as_builder(project, builder, task)
    # Its check passes; then the operator hands the review to `reviewer` (status and holder in one
    # move, as the board does). The reviewer's running Run keeps any review turn this queues from
    # starting, so the verdict is the drive's to give through the reviewer's own route.
    answers: list = []

    def hand_over() -> bool:
        answers.append(project.hub.request("PATCH", project.p(f"/tasks/{task}"),
                                           {"status": "under_review", "assignee": "reviewer"}))
        return answers[-1][0] == 200

    ready = wait_for(hand_over, 300, 10)
    if not ready or project.task(task).get("status") != "under_review":
        raise RuntimeError(f"setup: {task} never reached under_review (status "
                           f"{project.task(task).get('status')}; last answer "
                           f"{json.dumps(answers[-1:])[:400]})")
    stages[name] = "reached"
    note(f"{task} is under review by reviewer")
    before = project.transitions(task)
    code, res = project.agent(reviewer, "PATCH", f"/tasks/{task}", {
        "status": "revision_needed", "reason_class": "broken-check", "notes": REVIEW_NOTES,
    })
    detail = res.get("detail") if isinstance(res, dict) else res
    detail_code = detail.get("code") if isinstance(detail, dict) else None
    message = json.dumps(detail)
    note(f"send-back with no side: HTTP {code} {message[:300]}")
    if code != 422 or detail_code != "send_back_needs_a_side":
        problems.append(f"a reviewer's send-back without fault_side was not refused "
                        f"send_back_needs_a_side (HTTP {code}, code {detail_code!r})")
    elif not all(side in message for side in SIDES):
        problems.append(f"the refusal does not name all five sides: {message[:300]}")
    # The refusal applied nothing, and nothing applies later either: sampled for 30 s.
    held = []
    end = time.time() + 30
    while time.time() < end:
        held.append((project.task(task).get("status"), len(project.transitions(task))))
        time.sleep(SAMPLE)
    moved = [s for s in held if s != ("under_review", len(before))]
    note(f"after the refusal, sampled {len(held)} times: {sorted(set(held))}")
    if moved:
        problems.append(f"after the refused send-back the task did not stay under_review with no "
                        f"new transition: {sorted(set(held))}")
    code, res = project.agent(reviewer, "PATCH", f"/tasks/{task}", {
        "status": "revision_needed", "reason_class": "broken-check", "notes": REVIEW_NOTES,
        "fault_side": "work",
    })
    note(f"send-back with fault_side=work: HTTP {code}"
         + ("" if code < 300 else f" {json.dumps(res)[:300]}"))
    rows = project.send_backs(task)
    last = rows[-1] if rows else None
    note(f"{task} send-backs: {len(rows)}; latest {side_str(last)}")
    f = fault_of(last)
    if code >= 300:
        problems.append(f"the send-back with fault_side=work was refused (HTTP {code})")
    if not (f.get("side") == "work" and f.get("decided_by") == "reviewer"):
        problems.append(f"the reviewer's send-back is not stored side work decided by reviewer "
                        f"({side_str(last)})")
    elif REVIEW_NOTES[:40] not in str(f.get("basis") or ""):
        problems.append(f"its basis is not the reviewer's notes: {str(f.get('basis'))[:200]!r}")
    stage_result(name, problems, side_str(last))
    project.state["a"] = task


def check_output(db: Db, task: str) -> tuple[str | None, str]:
    """The newest check run of *task* and every string of its stored results, one text."""
    rows = db.rows("select id, results from task_check_runs where task_id=? "
                   "order by started_at desc", task)
    if not rows:
        return None, ""
    run_id, results = rows[0]
    try:
        parsed = json.loads(results or "null")
    except ValueError:
        parsed = results
    return run_id, "\n".join(strings(parsed))


def stage_checks(project: Project, db: Db) -> None:
    """check-send-back-pending, then classifier-labelled."""
    name = STAGES[1]
    problems: list[str] = []
    task = project.task_with_work("Adds a seeded failing test", {"test_seeded.py": SEEDED})
    builder = db.run_credential(project.id, "builder", task, HAIKU)
    project.state["b"], project.state["b_token"] = task, builder
    # The builder starts it; the operator marks it completed. A task completed by a run is checked
    # when that run ends (`project_checks.after_run`), which a minted run never does; one completed
    # outside a turn is checked at once (`task_transition_service.apply_transition`). The model
    # record still finds its building model in the builder's Haiku run bound to it.
    code, res = project.agent(builder, "PATCH", f"/tasks/{task}", {"status": "in_progress"})
    note(f"builder moves {task} to in_progress: HTTP {code}")
    code, res = project.hub.request("PATCH", project.p(f"/tasks/{task}"), {"status": "completed"})
    note(f"operator moves {task} to completed: HTTP {code}"
         + ("" if code < 300 else f" {json.dumps(res)[:300]}"))
    if code >= 300:
        raise RuntimeError(f"setup: {task} could not be completed")
    first: list[dict] = []

    def sent_back() -> list[dict]:
        rows = [r for r in project.send_backs(task) if r.get("from_status") == "completed"]
        if rows and not first:
            first.append(rows[-1])
        return rows

    rows = wait_for(sent_back, 600)
    if not rows:
        raise RuntimeError(f"setup: the seeded check did not send {task} back within 10 minutes "
                           f"(status {project.task(task).get('status')})")
    stages[name] = "reached"
    row = rows[-1]
    note(f"the Hub sent {task} back: origin {row.get('origin')!r}, class "
         f"{row.get('reason_class')!r}, reason {str(row.get('reason'))[:160]!r}")
    seen = fault_of(first[0])
    note(f"first sample of its side: {side_str(first[0])}")
    if row.get("origin") != "checks":
        problems.append(f"the send-back is not the checks' (origin {row.get('origin')!r})")
    if seen.get("side") != "pending":
        problems.append(f"the checks' send-back was not observed pending before any label "
                        f"({side_str(first[0])})")
    elif not str(seen.get("basis") or "").strip():
        problems.append("the pending side has no basis")
    # The pending stage lasts at least 20 s (the classifier is a model turn): sample it.
    pending = [side_str(r) for r in [first[0]]]
    end = time.time() + 20
    while time.time() < end:
        latest = (project.send_backs(task) or [None])[-1]
        pending.append(side_str(latest))
        if fault_of(latest).get("side") != "pending":
            break
        time.sleep(SAMPLE)
    note(f"pending samples: {len(pending)}")
    stage_result(name, problems, side_str(first[0]))

    name = STAGES[2]
    problems = []
    stages[name] = "reached"
    t0 = time.time()

    def labelled() -> dict | None:
        latest = (project.send_backs(task) or [None])[-1]
        f = fault_of(latest)
        return latest if f.get("side") not in (None, "pending") else None

    got = wait_for(labelled, CLASSIFIER_WAIT)
    latest = got or (project.send_backs(task) or [None])[-1]
    f = fault_of(latest)
    note(f"after {int(time.time() - t0)} s: {side_str(latest)}")
    run_id, output = check_output(db, task)
    note(f"check run {run_id}: {len(output.splitlines())} output lines")
    for ln in output.splitlines():
        if "test_seeded" in ln or "FAILED" in ln:
            note(f"  output: {ln.strip()[:160]}")
    if not got:
        problems.append(f"the classifier did not label the checks' send-back within "
                        f"{CLASSIFIER_WAIT} s ({side_str(latest)})")
    else:
        if f.get("decided_by") != "classifier" or f.get("side") not in SIDES:
            problems.append(f"the label is not a side decided by the classifier ({side_str(latest)})")
        cited = str(f.get("basis") or "").strip()
        if not cited or cited not in output:
            problems.append(f"the cited line {cited[:160]!r} does not occur in check run "
                            f"{run_id}'s output")
    stage_result(name, problems, side_str(latest))
    project.state["b_labelled"] = f.get("side")


def stage_contest(project: Project, db: Db) -> None:
    name = STAGES[3]
    problems: list[str] = []
    task, builder = project.state["b"], project.state["b_token"]
    reader = db.run_credential(project.id, "reviewer", task, None)
    stages[name] = "reached"
    code, res = project.agent(builder, "PATCH", f"/tasks/{task}", {"contest_side": CONTEST})
    note(f"builder contests {task}'s side: HTTP {code}"
         + ("" if code < 300 else f" {json.dumps(res)[:300]}"))
    if code >= 300:
        problems.append(f"the builder's contest was refused (HTTP {code})")
    latest = (project.send_backs(task) or [None])[-1]
    f = fault_of(latest)
    note(f"after the contest: {side_str(latest)}")
    if not f.get("contested"):
        problems.append(f"the send-back does not read contested after the contest "
                        f"({side_str(latest)})")
    everything = project.send_backs(project.state["a"]) + project.send_backs(task)
    code, record = project.agent(reader, "GET", "/model-record")
    row = haiku_row(record)
    note(f"model record while contested: HTTP {code}, Haiku {json.dumps(charged(row))}, "
         f"send_backs {json.dumps(row.get('send_backs'))}")
    if f.get("contested"):
        want = expected_charges(everything)
        if charged(row) != want:
            problems.append(f"while contested the record reads {charged(row)}, want {want} "
                            f"(contested counted apart, charged to no model)")
    else:
        if not row or "work_faults" not in row:
            problems.append("the model record has no work_faults for Haiku")
    t0 = time.time()

    def settled() -> dict | None:
        rows = project.send_backs(task)
        last = rows[-1] if rows else None
        lf = fault_of(last)
        history = lf.get("history") or []
        after_contest = any(h.get("contested") for h in history)
        if after_contest and not lf.get("contested") and lf.get("decided_by") == "classifier":
            return last
        return None

    got = wait_for(settled, CLASSIFIER_WAIT)
    latest = got or (project.send_backs(task) or [None])[-1]
    note(f"after {int(time.time() - t0)} s: {side_str(latest)}; history "
         f"{json.dumps(fault_of(latest).get('history'))[:500]}")
    if not got:
        problems.append(f"the classifier did not settle the contest within {CLASSIFIER_WAIT} s "
                        f"({side_str(latest)})")
    else:
        everything = project.send_backs(project.state["a"]) + project.send_backs(task)
        code, record = project.agent(reader, "GET", "/model-record")
        row = haiku_row(record)
        want = expected_charges(everything)
        note(f"model record once settled: Haiku {json.dumps(charged(row))}, want {want}")
        if charged(row) != want:
            problems.append(f"once settled the record reads {charged(row)}, want {want}")
    stage_result(name, problems, side_str(latest))


def seed_history(project: Project, db: Db) -> tuple[str, list[str]]:
    """A task with three send-backs written as the Hub wrote them before this change: no side."""
    task = project.task_with_work("Historic send-backs", {"c.txt": "c\n"})
    history = [
        ("completed", "revision_needed", "checks", "operator", None, "merge-needed",
         "The task's branch conflicts with main."),
        ("under_review", "revision_needed", "actor", "agent", "reviewer", "defect",
         "The new route answers 500 on an empty body; it must answer 422."),
        ("under_review", "revision_needed", "actor", "operator", None, None, None),
    ]
    ids = []
    now = datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    for from_s, to_s, origin, kind, agent, cls, reason in history:
        tid = "tt-sbs-" + secrets.token_hex(5)
        ids.append(tid)
        db.write(
            "insert into task_transitions (id, project_id, task_id, from_status, to_status, "
            "actor_kind, actor_agent, origin, reason_class, reason, created_at) "
            "values (?,?,?,?,?,?,?,?,?,?,?)",
            tid, project.id, task, from_s, to_s, kind, agent, origin, cls, reason, now,
        )
    return task, ids


def stage_backfill(project: Project, db: Db) -> None:
    name = STAGES[4]
    problems: list[str] = []
    task, ids = seed_history(project, db)
    before = {r[0]: (r[1], r[2]) for r in db.rows(
        "select id, reason_class, reason from task_transitions where project_id=? "
        "and to_status='revision_needed'", project.id)}
    note(f"seeded {len(ids)} send-backs with no side on {task}; {len(before)} in the project")
    stages[name] = "reached"

    def press(label: str) -> tuple[int, int]:
        n = len(project.firings())
        code, res = project.hub.request("POST", project.p(f"/manager/jobs/{JOB}/run"))
        note(f"{label} press: HTTP {code}" + ("" if code < 300 else f" {json.dumps(res)[:200]}"))
        if code < 300:
            wait_for(lambda: len(project.firings()) > n, CLASSIFIER_WAIT)
        return code, len(project.firings()) - n

    def faults() -> list[tuple] | None:
        try:
            return db.rows("select id, transition_id, side, decided_by, contested, basis from "
                           "send_back_faults where project_id=? order by id", project.id)
        except sqlite3.Error as exc:
            note(f"send_back_faults unreadable: {exc}")
            return None

    code, fired = press("first")
    if code >= 300:
        problems.append(f"the backfill button answered HTTP {code}")
    rows = {r["id"]: r for t in (project.state["a"], project.state["b"], task)
            for r in project.send_backs(t)}
    unlabelled = [i for i, r in rows.items() if fault_of(r).get("side") is None]
    seeded = [rows.get(i) for i in ids]
    by_backfill = [r for r in seeded if r and fault_of(r).get("decided_by") == "backfill"
                   and str(fault_of(r).get("basis") or "").strip()]
    note(f"after the first press ({fired} firing(s)): {len(unlabelled)} of {len(rows)} send-backs "
         f"have no side; seeded: {[side_str(r) for r in seeded]}")
    if unlabelled:
        problems.append(f"after the first backfill {len(unlabelled)} send-back(s) have no side")
    if len(by_backfill) != len(ids):
        problems.append(f"{len(by_backfill)} of the {len(ids)} seeded send-backs are labelled by "
                        f"backfill with a basis")
    after = {r[0]: (r[1], r[2]) for r in db.rows(
        "select id, reason_class, reason from task_transitions where project_id=? "
        "and to_status='revision_needed'", project.id)}
    changed = [i for i in before if after.get(i) != before[i]]
    if changed:
        problems.append(f"the backfill changed reason_class or reason of {changed}")
    once = faults()
    code, fired = press("second")
    twice = faults()
    note(f"after the second press ({fired} firing(s)): side rows {len(once or [])} -> "
         f"{len(twice or [])}")
    if once is None or twice is None:
        problems.append("no send_back_faults table to compare the two presses")
    elif twice != once:
        problems.append(f"the second backfill changed side rows ({len(once)} -> {len(twice)})")
    stage_result(name, problems, f"{len(rows)} send-backs labelled; second press changed none")


def drive(hub: Hub, keep: list, db: Db) -> None:
    root = SCRATCH / "project"
    root.mkdir(parents=True)
    (root / "test_ok.py").write_text(PASSING, encoding="utf-8", newline="\n")
    (root / ".gitignore").write_text("__pycache__/\n.pytest_cache/\n", encoding="utf-8",
                                     newline="\n")
    git(root, "init", "-q", "-b", "master")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "a passing test")
    project = Project(hub, root)
    keep.append(project)
    py = pathlib.Path(sys.executable).as_posix()
    code, res = project.apply_checks(
        [{"name": "pytest", "command": f'"{py}" -m pytest -q -p no:cacheprovider',
          "timeout_seconds": 300, "phase": "review"}],
        "master",
    )
    if code >= 300:
        raise RuntimeError(f"setup: saving the check -> {code}: {res}")
    # The classifier job, on and automatic with the Haiku runner. On the pre-build code there is
    # no such job: that is recorded here and judged by the stages that need it, not by setup.
    code, res = hub.request("PATCH", project.p(f"/manager/jobs/{JOB}"),
                            {"enabled": True, "mode": "automatic", "runner_id": project.runner,
                             "model": HAIKU})
    note(f"switching on {JOB}: HTTP {code}" + ("" if code < 300 else f" {json.dumps(res)[:200]}"))

    for stage in (stage_reviewer, stage_checks, stage_contest, stage_backfill):
        try:
            stage(project, db)
        except Exception as exc:  # a stage that cannot finish is a failure, never a pass
            unfinished = [s for s in STAGES if stages.get(s) == "reached"]
            if not unfinished:
                # Broke before its first assertion: setup, and the stages after it cannot run.
                print(f"check setup: fail -- {exc!r}"[:600], flush=True)
                failures.append("setup")
                return
            stage_result(unfinished[0], [f"the stage broke after it was reached: {exc!r}"[:400]])


def baseline() -> None:
    """One line per check the drive covers, as the `drive_baseline` evidence reads them."""
    first = next((stages[s] for s in STAGES if stages.get(s) not in (None, "reached")), None)
    reached_all = all(s in stages for s in STAGES)
    print(f"check {CRITERION}: reached={'yes' if reached_all else 'no'} "
          f"failed_at_assertion={'yes' if reached_all and first else 'no'} -- "
          + (first or ("setup failed" if not reached_all else "all assertions passed")),
          flush=True)
    for s in STAGES:
        got = stages.get(s)
        print(f"check {s}: reached={'yes' if s in stages else 'no'} "
              f"failed_at_assertion={'yes' if got not in (None, 'reached') else 'no'} -- "
              + (got if got not in (None, "reached") else
                 ("not reached" if s not in stages else "passed")),
              flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--port", type=int, default=8010,
                        help="start a Hub from this checkout on this port with a scratch database")
    parser.add_argument("--hub", help="use the Hub already answering at this URL instead")
    parser.add_argument("--keep", action="store_true", help="leave the scratch and its project")
    args = parser.parse_args()
    if args.port == 8000 or (args.hub or "").rstrip("/").endswith(":8000"):
        raise SystemExit(":8000 is the operator's real instance. Never drive it.")
    SCRATCH.mkdir(parents=True)
    print(f"scratch {SCRATCH}", flush=True)
    proc = None
    if args.hub:
        hub = Hub(args.hub, hub_key(args.hub))
        db = Db(None)
        print(f"Hub {args.hub} (its database is not the drive's to read)", flush=True)
    else:
        key = "aw_live_" + secrets.token_hex(16)
        url = f"http://127.0.0.1:{args.port}"
        if Hub(url, key).request("GET", "/projects")[0] != 0:
            raise SystemExit(f"something already answers on {url}: stop it, or pass --hub {url}")
        proc = start_hub(args.port, SCRATCH, key)
        hub, db = Hub(url, key), Db(SCRATCH / "hub.db")
        print(f"started a Hub from {REPO} on {url} (database {db.path})", flush=True)
    projects: list[Project] = []
    try:
        try:
            drive(hub, projects, db)
        except Exception as exc:  # a broken drive is a failure, never a pass
            print(f"check setup: fail -- {exc!r}"[:600], flush=True)
            failures.append("setup")
    finally:
        for project in projects:
            if args.keep:
                note(f"kept project {project.id}")
                continue
            try:
                db.end_runs(project.id)
                project.remove()
            except Exception as exc:  # noqa: BLE001 -- clean up regardless
                note(f"could not remove {project.id}: {exc!r}")
        if proc is not None:
            stop_hub(proc)
        if args.keep:
            note(f"kept {SCRATCH}")
        else:
            time.sleep(2)
            rmtree(SCRATCH)
    print("FAILED: " + ", ".join(failures) if failures else "ALL PASS", flush=True)
    baseline()
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
