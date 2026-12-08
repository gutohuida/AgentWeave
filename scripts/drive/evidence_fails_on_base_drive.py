"""Acceptance drive for "Evidence is shown to fail without the change, and test edits are visible"
(spec/changes/evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible, FR-2
probe-runs-at-hand-in, criterion drive-probe-and-test-edits-fire; FR-4, FR-6, FR-7, FR-9 and FR-10
are read on the way). Written failing first (ESFWC-1): on the pre-build code no probe runs, the
evidence route refuses `tests`, and the reviewer's briefing has neither section.

Drives the trial Hub on :8010 (never :8000). When nothing answers at `--hub`, the drive starts the
trial Hub from THIS checkout's `hub/` on the trial database (`.claude/reference/hubs.md`) and leaves
it running; `--start-hub` instead starts a Hub of its own on a scratch database and stops it at the
end. Every run makes its own throwaway project under testbed/aw-esfwc-<time>/ and removes it and its
Hub project at the end (`--keep` leaves them).

The scratch project. Two agents on Haiku, `builder` and `reviewer`, and one check, `pytest`, at the
review phase: `runcheck.py` runs pytest with a JUnit report (`report.xml`, its `report_path`), and
its `rerun_command` passes `{tests}` -- ids as the Hub reads them from that report,
`<classname>::<name>`, e.g. `tests.test_calc::test_old_a` -- which the wrapper turns back into
pytest node ids. One document with one requirement (FR-1) the task serves, so evidence can name it.

main holds `src/calc.py` (`f(x) = x + 1`) and `tests/test_calc.py` with `test_old_a`, `test_old_b`
and `test_other` (two assertions), all passing. The Hub's watch records main's tip first, then a
commit the drive makes on main outside the Hub makes it check main once (`known_failing.run_on_main`,
phase `main` in `test_history`); the drive waits for that run to end before branching.

The task branch changes `f` (negative input gives 0), adds `test_new_behaviour` (fails on the old
`f`), `test_vacuous` and `test_guard` (both pass on the old `f`), deletes `test_old_a`, adds a skip
to `test_old_b`, and removes the line `assert f(-1) == 0` from `test_other`. The evidence is recorded
through the agent's record-evidence route (the Contract names its body's `tests` field), naming
`test_new_behaviour` and `test_vacuous` as fails_first and `test_guard` as guard; the drive then
hands the task in (in_progress -> completed). No builder turn is spent: what is under test is the
probe, not an agent's recording (lesson src-1aaff42ac825). The drive mints `builder` a running run
in the database (as d1012_f551_rejection_reason.py does), records through
`/agent-actions/spec/evidence` with its credential, and ends that run before the hand-in. The
operator's route would not do: it accepts what the operator records at once (F218), and the probe
reads only awaiting evidence (ESFWC-6 found the first runs probing nothing for that reason). The task's declared checker `reviewer` is
staffed once the checks decide (`review_on_completion`); its turn's briefing is read from the
context file the Hub writes for it (`<workdir>/.agentweave/context/reviewer*.md`) plus its queue
entry, and the turn is stopped once read.

Checks, one line each at the end (lesson src-110beebe3ed4):
  probe-ran-before-review  an `evidence_probes` row for the evidence ended before the review run
                           started (recorded times, read from the Hub's database)
  outcomes                 the evidence's probe reads test_new_behaviour failed, test_vacuous
                           passed, test_guard passed
  flag-order               the briefing's `## Test evidence on the old code` lists
                           `- FLAGGED <test_vacuous> (fails_first): passed on the old code` first,
                           and the evidence's results are ordered flagged first
  guard-not-flagged        the briefing shows test_guard (guard) passed, not flagged; the evidence
                           result for it has flagged false
  deleted-listed           `## Test edits` lists `- deleted or renamed: <test_old_a> (...)`
  skip-listed              `## Test edits` lists `- skip added: <test_old_b> (...)`
  removed-lines-listed     `## Test edits` holds a fenced diff with `-    assert f(-1) == 0` and its
                           `@@` hunk header
  nothing-refused          recording the evidence with `tests` and the hand-in both answered 2xx,
                           and the review started

    check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>

Exit 0 only when every check passes. If pytest or the Hub cannot run, the drive says so and the
criterion is to be reported as unsatisfiable (`report_cannot_satisfy`), not retried.

    py -3.11 scripts/drive/evidence_fails_on_base_drive.py --hub http://localhost:8010
    py -3.11 scripts/drive/evidence_fails_on_base_drive.py --start-hub --port 8012 --keep
"""

from __future__ import annotations

import argparse
import json
import os
import pathlib
import re
import secrets
import shutil
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.parse
import urllib.request
from datetime import datetime, timezone

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
TRIAL_KEY = TRIAL / "bootstrap-key.txt"
TRIAL_DB = TRIAL / "agentweave.db"


def main_checkout() -> pathlib.Path:
    """The repository's main checkout: a task checkout cannot hold a project of its own (the Hub
    refuses a nested task checkout), so the scratch goes under the main checkout's testbed/."""
    common = subprocess.run(
        ["git", "rev-parse", "--path-format=absolute", "--git-common-dir"],
        cwd=REPO,
        capture_output=True,
        text=True,
    ).stdout.strip()
    return pathlib.Path(common).parent if common else REPO


STAMP = f"aw-esfwc-{time.strftime('%Y%m%d-%H%M%S')}"
SCRATCH = main_checkout() / "testbed" / STAMP
HAIKU = "claude-haiku-5-5"
GIT_ID = ["-c", "user.name=esfwc", "-c", "user.email=esfwc@drive"]
#: How often the Hub looks at main (`project_checks.WATCH_SECONDS`).
WATCH_SECONDS = 30

MODULE = "tests.test_calc"
NEW = f"{MODULE}::test_new_behaviour"
VACUOUS = f"{MODULE}::test_vacuous"
GUARD = f"{MODULE}::test_guard"
OLD_A = f"{MODULE}::test_old_a"
OLD_B = f"{MODULE}::test_old_b"
REMOVED_LINE = "    assert f(-1) == 0"
SECTION_PROBE = "## Test evidence on the old code"
SECTION_EDITS = "## Test edits"

CHECK_KEYS = (
    "probe-ran-before-review",
    "outcomes",
    "flag-order",
    "guard-not-flagged",
    "deleted-listed",
    "skip-listed",
    "removed-lines-listed",
    "nothing-refused",
)

RUNCHECK = r"""import subprocess, sys
args = sys.argv[1:]
targets = []
if args[:1] == ["--rerun"]:
    for t in args[1:]:
        mod, name = t.split("::", 1)
        targets.append(mod.replace(".", "/") + ".py::" + name)
run = subprocess.run([sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider",
                      "--junitxml=report.xml", *targets])
sys.exit(run.returncode)
"""
PYTEST_INI = "[pytest]\npythonpath = .\njunit_family = xunit2\n"
CALC_MAIN = "def f(x):\n    return x + 1\n"
CALC_BRANCH = "def f(x):\n    if x < 0:\n        return 0\n    return x + 1\n"
TESTS_MAIN = (
    "from src.calc import f\n\n\n"
    "def test_old_a():\n    assert f(1) == 2\n\n\n"
    "def test_old_b():\n    assert f(2) == 3\n\n\n"
    "def test_other():\n    assert f(5) == 6\n" + REMOVED_LINE + "\n"
)
TESTS_BRANCH = (
    "import pytest\n\nfrom src.calc import f\n\n\n"
    '@pytest.mark.skip(reason="esfwc drive: a skip the change adds")\n'
    "def test_old_b():\n    assert f(2) == 3\n\n\n"
    "def test_other():\n    assert f(5) == 6\n\n\n"
    "def test_new_behaviour():\n    assert f(-5) == 0\n\n\n"
    "def test_vacuous():\n    assert f(3) == 4\n\n\n"
    "def test_guard():\n    assert f(0) == 1\n"
)

#: key -> {"reached": bool, "ok": bool, "detail": str}
results: dict[str, dict] = {}


def check(key: str, ok: bool, detail: str = "") -> None:
    results[key] = {"reached": True, "ok": bool(ok), "detail": detail}
    print(f"[{'PASS' if ok else 'FAIL'}] {key}" + (f" -- {detail}" if detail else ""), flush=True)


def note(text: str) -> None:
    print(f"       {text}", flush=True)


# --- the Hub -----------------------------------------------------------------------------------


class Hub:
    def __init__(self, url: str, key: str) -> None:
        if url.rstrip("/").endswith(":8000"):
            raise SystemExit(":8000 is the operator's real instance. Never drive it.")
        self.url, self.key = url.rstrip("/"), key

    def request(self, method: str, path: str, body: object = None) -> tuple[int, object]:
        req = urllib.request.Request(self.url + "/api/v1" + path, method=method)
        req.add_header("Authorization", f"Bearer {self.key}")
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data, timeout=120) as r:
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


def healthy(url: str) -> bool:
    try:
        with urllib.request.urlopen(url.rstrip("/") + "/health", timeout=10) as r:
            return r.status == 200
    except OSError:
        return False


def hub_key(url: str) -> str:
    if os.environ.get("AW_KEY"):
        return os.environ["AW_KEY"]
    if TRIAL_KEY.exists() and re.search(r":8010/?$", url):
        key = TRIAL_KEY.read_text(encoding="utf-8").strip()
        if Hub(url, key).request("GET", "/projects")[0] == 200:
            return key
        note(f"{TRIAL_KEY} is refused; asking the Hub's localhost token route instead")
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/setup/token", timeout=10) as r:
        return json.loads(r.read())["api_key"]


def spawn_hub(port: int, database: pathlib.Path, log: pathlib.Path, key: str | None):
    """A Hub from this checkout's `hub/`. Nothing of the shell's own Hub reaches it: a drive run
    inside an agent turn inherits that turn's HUB_URL and credential."""
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{database.as_posix()}"
    if key:
        env["AW_BOOTSTRAP_API_KEY"] = key
    out = open(log, "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        [
            sys.executable,
            "-m",
            "uvicorn",
            "hub.main:app",
            "--port",
            str(port),
            "--host",
            "127.0.0.1",
        ],
        cwd=str(REPO / "hub"),
        env=env,
        stdout=out,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0)
        | getattr(subprocess, "DETACHED_PROCESS", 0),
    )
    url = f"http://127.0.0.1:{port}"
    deadline = time.time() + 240
    while time.time() < deadline:
        if proc.poll() is not None:
            raise SystemExit(f"the Hub exited ({proc.returncode}); see {log}")
        if healthy(url):
            return proc
        time.sleep(1)
    stop_hub(proc)
    raise SystemExit(f"the Hub did not come up; see {log}")


def stop_hub(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


# --- the Hub's database, read-only -------------------------------------------------------------


class Db:
    """Read-only reads of what no route serves: probe rows, main's check runs, run start times."""

    def __init__(self, path: pathlib.Path) -> None:
        self.path = path

    def rows(self, sql: str, *args: object) -> list[dict] | str:
        try:
            con = sqlite3.connect(f"file:{self.path.as_posix()}?mode=ro", uri=True, timeout=30)
        except sqlite3.Error as exc:
            return f"unreadable: {exc}"
        con.row_factory = sqlite3.Row
        try:
            return [dict(r) for r in con.execute(sql, args)]
        except sqlite3.Error as exc:
            return f"{type(exc).__name__}: {exc}"
        finally:
            con.close()


def mint_run(database: pathlib.Path, project_id: str, agent: str, task_id: str) -> tuple[str, str]:
    """A running run for *agent* on *task_id*, written straight into the Hub's database, and its
    credential: what lets the drive record evidence as that agent without spending its turn."""
    sys.path.insert(0, str(REPO / "hub"))
    os.environ.setdefault("DATABASE_URL", f"sqlite+aiosqlite:///{database.as_posix()}")
    from sqlalchemy import create_engine
    from sqlalchemy.orm import Session

    from hub.agent_auth import hash_run_token
    from hub.db.models import Run

    run_id, token = f"run-esfwc-{secrets.token_hex(4)}", "aw_run_" + secrets.token_urlsafe(24)
    engine = create_engine(f"sqlite:///{database.as_posix()}")
    with Session(engine) as session:
        session.add(
            Run(
                id=run_id,
                project_id=project_id,
                agent=agent,
                task_id=task_id,
                status="running",
                turn_depth=0,
                capability_token_hash=hash_run_token(token),
            )
        )
        session.commit()
    engine.dispose()
    return run_id, token


def end_run(database: pathlib.Path, run_id: str) -> None:
    """End the run `mint_run` wrote, so nothing reads the builder as busy at the hand-in."""
    con = sqlite3.connect(str(database), timeout=30)
    try:
        con.execute(
            "update runs set status='completed', exit_code=0, ended_at=? where id=?",
            (datetime.now(timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f"), run_id),
        )
        con.commit()
    finally:
        con.close()


def when(value: object) -> datetime | None:
    if not value:
        return None
    text = str(value).replace("T", " ").replace("Z", "+00:00")
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=timezone.utc)


# --- scratch -----------------------------------------------------------------------------------


def git(cwd: pathlib.Path, *args: str) -> str:
    done = subprocess.run(["git", *GIT_ID, *args], cwd=cwd, capture_output=True, text=True)
    if done.returncode:
        raise RuntimeError(f"git {' '.join(args)} in {cwd}: {done.stderr.strip()[:500]}")
    return done.stdout.strip()


def write(root: pathlib.Path, rel: str, text: str) -> None:
    (root / rel).parent.mkdir(parents=True, exist_ok=True)
    (root / rel).write_text(text, encoding="utf-8", newline="\n")


def rmtree(path: pathlib.Path) -> None:
    """Git marks objects read-only on Windows: clear the bit and retry."""

    def force(func, target, _exc):  # noqa: ANN001
        os.chmod(target, 0o700)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=force)
    if path.exists():
        print(f"  !! {path} still exists after removal")


def wait_for(what: str, test, minutes: float, every: float = 5):
    deadline = time.time() + minutes * 60
    while time.time() < deadline:
        found = test()
        if found:
            return found
        time.sleep(every)
    note(f"timed out waiting for {what}")
    return None


class Project:
    """The throwaway project on the Hub; removed after."""

    def __init__(self, hub: Hub, root: pathlib.Path) -> None:
        self.hub, self.root = hub, root
        self.id = hub.call("POST", "/projects/open", {"path": str(root)})["id"]
        self.base = f"/projects/{self.id}"
        note(f"project {self.id} at {root}")
        runner = hub.call(
            "POST",
            f"{self.base}/runners",
            {"name": "claude haiku (esfwc)", "cli": "claude", "model": HAIKU},
        )
        for name in ("builder", "reviewer"):
            hub.call("POST", f"{self.base}/agents", {"name": name, "runner_id": runner["id"]})

    def settings(self, **fields: object) -> tuple[int, object]:
        current = self.hub.call("GET", f"{self.base}/settings")
        current.update(fields)
        return self.hub.request("PUT", f"{self.base}/settings", current)

    def document(self) -> tuple[str, str]:
        """One document with one requirement; its path and the requirement's identifier."""
        spec = f"{self.base}/project"
        doc = self.hub.call("POST", f"{spec}/documents", {"title": "calc negatives"})
        path = doc["path"]
        payload = {
            "schema_version": 1,
            "kind": doc.get("kind") or "change-spec",
            "title": "calc negatives",
            "summary": "f gives 0 for a negative input.",
            "problem": "Drive fixture for the fails-on-base probe.",
            "scope": {"in_scope": ["src/calc.py"], "non_goals": ["Anything else"]},
            "requirements": [
                {
                    "key": "negatives-give-zero",
                    "statement": "f MUST return 0 for a negative input.",
                    "modal": "MUST",
                }
            ],
            "acceptance_criteria": [
                {
                    "key": "minus-five",
                    "requirement": "negatives-give-zero",
                    "given": "f",
                    "when": "called with -5",
                    "then": "it returns 0",
                }
            ],
            "tasks": [],
            "algorithms": [],
            "design": "",
            "evidence": {"checked": [], "limits": []},
            "lifecycle": "one-off",
            "open_questions": [],
        }
        self.hub.call("PUT", f"{spec}/documents/{path}/content", {"document": payload})
        q = urllib.parse.urlencode({"document": path})
        reqs = self.hub.call("GET", f"{spec}/spec/requirements?{q}")
        rows = reqs.get("requirements") if isinstance(reqs, dict) else reqs
        idents = [r.get("identifier") for r in rows or [] if r.get("identifier")]
        if not idents:
            raise RuntimeError(f"the document {path} minted no requirement identifier: {reqs}")
        return path, idents[0]

    def task(self, task: str) -> dict:
        return self.hub.call("GET", f"{self.base}/tasks/{task}")

    def stop(self, agent: str) -> None:
        code, res = self.hub.request("POST", f"{self.base}/agent/{agent}/stop", {})
        note(f"stopped {agent}'s turn: HTTP {code}" + ("" if code < 300 else f" {res}"))

    def remove(self) -> None:
        for agent in ("builder", "reviewer"):
            self.stop(agent)
        code, res = self.hub.request("DELETE", self.base)
        note(f"removed project {self.id}: HTTP {code}" + ("" if code < 300 else f" {res}"))


# --- reading the outcome -----------------------------------------------------------------------


def section(text: str, heading: str) -> str | None:
    """The body of `heading` up to the next `## ` heading, or None when it is absent."""
    lines = text.splitlines()
    for i, line in enumerate(lines):
        if line.strip() == heading:
            body = []
            for rest in lines[i + 1 :]:
                if rest.startswith("## "):
                    break
                body.append(rest)
            return "\n".join(body)
    return None


def entry_lines(body: str | None) -> list[str]:
    return [x.strip() for x in (body or "").splitlines() if x.strip().startswith("- ")]


def briefing_texts(project: Project, agent: str) -> str:
    """Every context file the Hub wrote for *agent* under the project, plus its queue entries."""
    parts = []
    for path in sorted(project.root.rglob(f".agentweave/context/{agent}*.md")):
        try:
            parts.append(f"<!-- {path} -->\n" + path.read_text(encoding="utf-8"))
        except OSError:
            continue
    code, queue = project.hub.request("GET", f"{project.base}/queue/{agent}")
    for entry in queue if code == 200 and isinstance(queue, list) else []:
        parts.append(str(entry.get("content") or ""))
    return "\n\n".join(parts)


def evidence_view(project: Project, evidence_id: str) -> dict:
    code, view = project.hub.request("GET", f"{project.base}/project/spec/evidence/{evidence_id}")
    return view if code == 200 and isinstance(view, dict) else {"_error": f"{code} {view}"}


# --- the drive ---------------------------------------------------------------------------------


def drive(hub: Hub, db: Db, keep: list) -> None:
    root = SCRATCH / "project"
    root.mkdir(parents=True)
    for rel, text in (
        ("runcheck.py", RUNCHECK),
        ("pytest.ini", PYTEST_INI),
        ("src/__init__.py", ""),
        ("src/calc.py", CALC_MAIN),
        ("tests/test_calc.py", TESTS_MAIN),
        (".gitignore", "report.xml\n__pycache__/\n.agentweave/\n"),
    ):
        write(root, rel, text)
    done = subprocess.run(
        [sys.executable, "runcheck.py"], cwd=root, capture_output=True, text=True, timeout=300
    )
    if done.returncode != 0:
        raise SystemExit(
            "CANNOT RUN: pytest does not pass main's tests here; report the criterion cannot be "
            f"satisfied. {done.stdout[-600:]} {done.stderr[-600:]}"
        )
    (root / "report.xml").unlink(missing_ok=True)
    git(root, "init", "-q", "-b", "master")
    git(root, "add", "-A")
    git(root, "commit", "-qm", "f and its tests, and the check wrapper")

    project = Project(hub, root)
    keep.append(project)
    seen = db.rows("select id from projects where id=?", project.id)
    if not isinstance(seen, list) or not seen:
        raise SystemExit(
            f"CANNOT RUN: the database {db.path} does not hold project {project.id} ({seen}): it is "
            "not the one this Hub serves. Pass --db."
        )
    py = pathlib.Path(sys.executable).as_posix()
    code, res = project.settings(
        main_branch="master",
        checks=[
            {
                "name": "pytest",
                "command": f'"{py}" runcheck.py',
                "timeout_seconds": 300,
                "report_path": "report.xml",
                "rerun_command": f'"{py}" runcheck.py --rerun {{tests}}',
                "phase": "review",
            }
        ],
    )
    if code >= 300:
        raise RuntimeError(f"saving the check -> {code}: {res}")
    doc_path, ident = project.document()
    note(f"document {doc_path}, requirement {ident}")

    # main's check, once, through the Hub: the watch records the tip first, then a commit made
    # outside the Hub is checked (`known_failing.run_on_main`).
    time.sleep(WATCH_SECONDS + 10)
    write(root, "README.md", "calc\n")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "a commit on main outside the Hub")
    main_sha = git(root, "rev-parse", "HEAD")
    main_run = wait_for(
        "main's check run to end",
        lambda: (
            lambda r: (
                r[0]
                if isinstance(r, list) and r and r[0].get("state") not in (None, "running")
                else None
            )
        )(
            db.rows(
                "select id, state, error from main_check_runs where project_id=? and main_sha=?",
                project.id,
                main_sha,
            )
        ),
        minutes=6,
    )
    if not main_run or main_run.get("state") != "passed":
        raise SystemExit(f"CANNOT RUN: main's check did not pass through the Hub: {main_run}")
    history = db.rows(
        "select test_id, outcome from test_history where project_id=? and phase='main'",
        project.id,
    )
    note(f"main's check run {main_run['id']} passed; main's test_history: {history}")

    # The task, its branch and its evidence.
    task = project.hub.call(
        "POST",
        f"{project.base}/tasks",
        {
            "title": "f gives 0 for a negative input",
            "description": "esfwc drive",
            "assignee": "builder",
            "checker": "reviewer",
            "requirement_ids": [ident],
            "spec_document": doc_path,
        },
    )["id"]
    branch = f"agentweave/task/{task}"
    git(root, "branch", branch, main_sha)
    work = SCRATCH / f"work-{task}"
    git(root, "worktree", "add", "-q", str(work), branch)
    try:
        write(work, "src/calc.py", CALC_BRANCH)
        write(work, "tests/test_calc.py", TESTS_BRANCH)
        git(work, "add", "src/calc.py", "tests/test_calc.py")
        git(work, "commit", "-qm", "f gives 0 for a negative input")
        tip = git(work, "rev-parse", "HEAD")
    finally:
        git(root, "worktree", "remove", "--force", str(work))
    note(f"task {task} on {branch} at {tip[:12]}")

    tests = [
        {"id": NEW, "expect": "fails_first"},
        {"id": VACUOUS},
        {"id": GUARD, "expect": "guard"},
    ]
    body = {
        "identifier": ident,
        "document": doc_path,
        "kind": "test_result",
        "task_id": task,
        "summary": "f returns 0 for -5; the new tests pass on the branch",
        "command": "pytest tests/test_calc.py",
        "output": "4 passed, 1 skipped",
        "covers": "full",
        "tests": tests,
    }
    refused: list[str] = []
    run_id, token = mint_run(db.path, project.id, "builder", task)
    as_builder = Hub(project.hub.url, token)
    ev_code, evidence = as_builder.request("POST", "/agent-actions/spec/evidence", body)
    if ev_code >= 300:
        refused.append(
            f"recording the evidence with tests -> {ev_code}: {json.dumps(evidence)[:300]}"
        )
        body.pop("tests")
        ev_code2, evidence = as_builder.request("POST", "/agent-actions/spec/evidence", body)
        note(f"recorded without tests instead -> {ev_code2}")
    end_run(db.path, run_id)
    evidence_id = evidence.get("id") if isinstance(evidence, dict) else None
    note(
        f"evidence {evidence_id} "
        f"({evidence.get('review_state') if isinstance(evidence, dict) else evidence})"
    )

    handed_in_at = datetime.now(timezone.utc)
    for status in ("in_progress", "completed"):
        code, res = project.hub.request("PATCH", f"{project.base}/tasks/{task}", {"status": status})
        if code >= 300:
            refused.append(f"moving the task to {status} -> {code}: {json.dumps(res)[:300]}")

    # Sampling every 5 s while the checks and probe run, then once the review has started.
    def review_run() -> dict | None:
        rows = db.rows(
            "select id, status, started_at from runs where project_id=? and agent='reviewer' "
            "and task_id=? order by started_at",
            project.id,
            task,
        )
        return rows[0] if isinstance(rows, list) and rows else None

    stages: list[str] = []

    def sample() -> dict | None:
        found = review_run()
        probes = db.rows("select state, ended_at from evidence_probes where task_id=?", task)
        runs = db.rows(
            "select state from task_check_runs where task_id=? order by started_at", task
        )
        state = [r["state"] for r in runs] if isinstance(runs, list) else runs
        stages.append(
            f"+{int((datetime.now(timezone.utc) - handed_in_at).total_seconds())}s "
            f"status={project.task(task).get('status')} checks={state} probes={probes} "
            f"review_run={(found or {}).get('id')}"
        )
        note(stages[-1][:300])
        return found

    run = wait_for("the review run to start", sample, minutes=12)
    text = ""
    if run:
        wait_for(
            "the reviewer's context file",
            lambda: SECTION_EDITS in briefing_texts(project, "reviewer")
            or list(root.rglob(".agentweave/context/reviewer*.md")),
            minutes=1,
            every=2,
        )
        time.sleep(10)  # the review stage holds at least 10 s before it is read
        text = briefing_texts(project, "reviewer")
        (SCRATCH / "reviewer-briefing.md").write_text(text, encoding="utf-8")
        note(
            f"reviewer briefing: {len(text)} characters, saved to {SCRATCH / 'reviewer-briefing.md'}"
        )
        project.stop("reviewer")
    else:
        refused.append("no review run of reviewer started within 12 minutes of the hand-in")

    view = evidence_view(project, evidence_id) if evidence_id else {"_error": "no evidence"}
    probe = view.get("probe") if isinstance(view.get("probe"), dict) else None
    results_ = (probe or {}).get("results") or []
    by_id = {r.get("id"): r for r in results_ if isinstance(r, dict)}
    note(
        f"evidence probe: {json.dumps(probe)[:600] if probe else 'absent'}; tests: {view.get('tests')}"
    )

    # probe-ran-before-review
    probes = db.rows(
        "select id, state, ended_at, evidence_id from evidence_probes where task_id=?", task
    )
    ended = [
        when(p.get("ended_at"))
        for p in (probes if isinstance(probes, list) else [])
        if p.get("evidence_id") == evidence_id
    ]
    started = when((run or {}).get("started_at"))
    check(
        "probe-ran-before-review",
        bool(ended) and all(ended) and started is not None and max(ended) < started,
        f"probe rows {probes if not isinstance(probes, list) else len(probes)}, ended {ended}, "
        f"review run started {started}",
    )

    # outcomes
    want = {NEW: "failed", VACUOUS: "passed", GUARD: "passed"}
    got = {k: (by_id.get(k) or {}).get("outcome") for k in want}
    check(
        "outcomes",
        (probe or {}).get("state") == "probed" and got == want,
        f"probe state {(probe or {}).get('state')}, outcomes {got}"
        + (f", evidence {view['_error']}" if "_error" in view else ""),
    )

    # flag-order
    probe_body = section(text, SECTION_PROBE)
    lines = entry_lines(probe_body)
    flagged_first = bool(lines) and lines[0].startswith(
        f"- FLAGGED {VACUOUS} (fails_first): passed"
    )
    flags = [bool(r.get("flagged")) for r in results_]
    ordered = bool(results_) and flags == sorted(flags, reverse=True) and flags[:1] == [True]
    check(
        "flag-order",
        flagged_first and ordered and (by_id.get(VACUOUS) or {}).get("flagged") is True,
        f"briefing section {'present' if probe_body is not None else 'absent'}, first entry "
        f"{lines[:1]}, evidence flags in order {flags}",
    )

    # guard-not-flagged
    guard_lines = [x for x in lines if GUARD in x]
    check(
        "guard-not-flagged",
        any(x.startswith(f"- {GUARD} (guard): passed") for x in guard_lines)
        and not any("FLAGGED" in x for x in guard_lines)
        and (by_id.get(GUARD) or {}).get("flagged") is False,
        f"briefing lines for the guard {guard_lines}, evidence {by_id.get(GUARD)}",
    )

    # deleted-listed / skip-listed / removed-lines-listed
    edits = section(text, SECTION_EDITS)
    edit_lines = entry_lines(edits)
    check(
        "deleted-listed",
        any(x.startswith(f"- deleted or renamed: {OLD_A} (") for x in edit_lines),
        f"'{SECTION_EDITS}' {'present' if edits is not None else 'absent'}: {edit_lines[:6]}",
    )
    check(
        "skip-listed",
        any(x.startswith(f"- skip added: {OLD_B} (") for x in edit_lines),
        f"'{SECTION_EDITS}' {'present' if edits is not None else 'absent'}: {edit_lines[:6]}",
    )
    fenced = re.findall(r"```diff\n(.*?)```", edits or "", re.S)
    removed = any(
        re.search(r"^@@ .* @@", block, re.M) and ("-" + REMOVED_LINE) in block.splitlines()
        for block in fenced
    )
    check(
        "removed-lines-listed",
        removed,
        f"{len(fenced)} diff block(s) in '{SECTION_EDITS}'"
        + (f": {fenced[0][:200]!r}" if fenced else ""),
    )

    # nothing-refused
    check(
        "nothing-refused",
        not refused and run is not None,
        "; ".join(refused) if refused else f"review run {(run or {}).get('id')} started",
    )


def baseline() -> None:
    """One line per check the criterion lists, as the `drive_baseline` evidence reads them."""
    for key in CHECK_KEYS:
        r = results.get(key) or {"reached": False, "ok": False, "detail": "the drive stopped first"}
        print(
            f"check {key}: reached={'yes' if r['reached'] else 'no'} "
            f"failed_at_assertion={'yes' if r['reached'] and not r['ok'] else 'no'} -- "
            + (r["detail"] if not r["ok"] else "passed: " + r["detail"])[:400],
            flush=True,
        )


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--hub", default="http://127.0.0.1:8010")
    parser.add_argument("--db", default=str(TRIAL_DB), help="the database the --hub Hub serves")
    parser.add_argument(
        "--start-hub",
        action="store_true",
        help="start a Hub of its own from this checkout on --port with a scratch database",
    )
    parser.add_argument("--port", type=int, default=8012)
    parser.add_argument("--keep", action="store_true", help="leave the scratch and its project")
    parser.add_argument(
        "--scratch-root", help="where the throwaway project goes (default testbed/)"
    )
    args = parser.parse_args()
    global SCRATCH
    if args.scratch_root:
        SCRATCH = pathlib.Path(args.scratch_root).resolve() / STAMP
    if args.port == 8000 or re.search(r":8000/?$", args.hub):
        raise SystemExit(":8000 is the operator's real instance. Never drive it.")
    SCRATCH.mkdir(parents=True)
    print(f"scratch {SCRATCH}", flush=True)
    proc = None
    if args.start_hub:
        key = "aw_live_" + secrets.token_hex(16)
        url = f"http://127.0.0.1:{args.port}"
        if healthy(url):
            raise SystemExit(f"something already answers on {url}: stop it or drop --start-hub")
        db = Db(SCRATCH / "hub.db")
        proc = spawn_hub(args.port, db.path, SCRATCH / "hub.log", key)
        hub = Hub(url, key)
        print(f"started a Hub from {REPO} on {url} (database {db.path})", flush=True)
    else:
        db = Db(pathlib.Path(args.db))
        if not healthy(args.hub):
            port = urllib.parse.urlparse(args.hub).port
            if port != 8010:
                raise SystemExit(f"CANNOT RUN: no Hub at {args.hub}")
            # The trial Hub, from this checkout's hub/, on the trial database; left running.
            spawn_hub(8010, TRIAL_DB, TRIAL / "hub-8010-esfwc.log", None)
            print(f"started the trial Hub from {REPO / 'hub'} on :8010", flush=True)
        hub = Hub(args.hub, hub_key(args.hub))
        print(f"Hub {args.hub}, database {db.path}", flush=True)
    projects: list[Project] = []
    try:
        try:
            drive(hub, db, projects)
        except SystemExit as exc:
            print(str(exc), flush=True)
        except Exception as exc:  # a broken drive is a failure, never a pass
            print(f"the drive stopped: {exc!r}"[:800], flush=True)
    finally:
        for project in projects:
            if args.keep:
                note(f"kept project {project.id}")
                continue
            try:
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
    failed = [k for k in CHECK_KEYS if not (results.get(k) or {}).get("ok")]
    print("FAILED: " + ", ".join(failed) if failed else "ALL PASS", flush=True)
    baseline()
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
