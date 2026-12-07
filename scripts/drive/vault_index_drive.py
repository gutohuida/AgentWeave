"""Acceptance drive for `every-turn-carries-a-small-vault-index` (ETCSV-1), criterion
`drive-index-fires` of FR-1 (index-in-every-turn): the "it really fires" check, written before the
build and run on today's code for a baseline (task `run-drive` runs it on the built feature).

Drives the trial Hub :8010 (never :8000) with a throwaway project in a fresh directory under
~/.agentweave/drive-projects/vault-index-drive/, so the drive's promoted lessons never reach the
index of any other project's turns. Real agents, real Haiku turns:

  * two lessons are written into the project's vault and promoted through the Hub's own lesson code,
    in this process against the database :8010 serves (a drive fixture, not a seed list):
    `lessons.write_candidate` with an origin build, `lessons.record_challenge` `stand`, then
    `lessons.record_repeat` in a second build, which `evaluate_promotion` promotes. RANKED gets a
    repeat in a third build as well, so it outscores PINNED: PINNED comes first only by its pin;
  * PINNED is pinned through the operator's pin route, `POST /projects/{id}/vault/index/pins`
    `{entry_id}` (the design's Contract). Before the build that route does not exist: its answer is
    printed and the drive goes on, since the turns are what the criterion judges;
  * agent `Builder` (Haiku) starts a turn on a task (`POST /agent/trigger` with `task_id`), and agent
    `Talker` (Haiku) one in a plain conversation (no task). Separate agents, so each one's
    `.agentweave/context/<agent>.md` is that run's own assembled context.

Each run's assembled context is the file the Hub wrote for it (`agent_trigger.run_context_file`,
under `runs.workspace_dir`), read while the run is live. Its `### Knowledge vault` section runs to
the next heading; a lesson line is one ending in `(<entry id>)`, as the Contract renders
`- {line} ({entry_id})`.

Checks (each prints `check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>`, the
`drive_baseline` shape; exit 1 when any fails or is not reached):

  pinned-entry-in-context  in both runs' contexts the section's first lesson line names PINNED
  ranked-entry-second      in both, its second lesson line names RANKED
  tool-line-present        in both, the section holds the Contract's tool line, after its lessons
  shows-logged             `vault_index_shows` holds, for each run, `shown` rows naming PINNED at
                           position 1 and RANKED at 2. A missing table is no rows for any run.

The three context checks are judged on the captured contexts whatever the others found, so on code
without the feature each fails at its own assertion. A run whose context could not be captured
leaves them unreached (and the drive says why). Whether either agent then read a lesson (a
`vault_reads` row for its run naming PINNED or RANKED) is printed as an observation, never asserted:
a model's choice to read is not what the slice guarantees.

If :8010 does not answer, the trial profile has no key or database, the database is not the one
:8010 serves, or no `claude` is on PATH, the drive stops at once with exit code 3 and a line
`CANNOT SATISFY: ...` and does not retry: the agent running it then calls `report_cannot_satisfy`.
It never starts a Hub and never uses :8000.

    py -3.11 scripts/drive/vault_index_drive.py           # about 2-6 min of Haiku turns
    py -3.11 scripts/drive/vault_index_drive.py --keep    # leave the throwaway project

VAULT_INDEX_DRIVE_PROFILE names another profile directory (its bootstrap-key.txt and
agentweave.db) when :8010 runs on a fresh one; write its key first from GET /api/v1/setup/token
(`.claude/reference/hubs.md`). The baseline was taken that way (operator, 2026-12-07): the trial
profile's database lagged this checkout's migrations, so a throwaway Hub was started from this
checkout's hub/ on :8010 with a fresh profile.
"""

import argparse
import asyncio
import json
import os
import pathlib
import re
import shutil
import socket
import sqlite3
import subprocess
import sys
import time
import urllib.error
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL = pathlib.Path(
    os.environ.get("VAULT_INDEX_DRIVE_PROFILE")
    or pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
)
PORT = 8010
HUB = f"http://127.0.0.1:{PORT}"
DB = TRIAL / "agentweave.db"
STAMP = time.strftime("%Y%m%d-%H%M%S")
HAIKU = "claude-haiku-5-5"
BUILDER, TALKER = "Builder", "Talker"
HEADING = "### Knowledge vault"
# The Contract's tool line, one constant shared by the renderer and the view.
TOOL_LINE = (
    "Search the vault with vault_search, read an entry with vault_read, browse it with vault_map."
)
LESSON_LINE = re.compile(r"\((src-[0-9a-f]+)\)\s*$")
TURN_CAP = 300
SAMPLE = 1.0
LIVE = ("queued", "starting", "started", "running")
KEYS = ("pinned-entry-in-context", "ranked-entry-second", "tool-line-present", "shows-logged")
PINNED_RULE = "Write each note in notes/ as plain sentences, one idea per line."
RANKED_RULE = "Name every note file in notes/ in lower case with hyphens, never spaces."
TASK_MESSAGE = (
    "Create notes/hello.txt (make the notes directory) holding exactly one line: hello. Change "
    "nothing else. Then call update_task with this task's id and status `completed`. Do not "
    "message anybody and do not ask the operator anything."
)
CHAT_MESSAGE = (
    "In one or two sentences: what should I keep in mind before I add a note under notes/ in "
    "this project? Do not edit any file and do not ask me anything."
)

checks = {}  # key -> (reached, failed_at_assertion, detail)
KEY = ""


class Stop(Exception):  # noqa: N818 -- the drive's own stop signal, as in its siblings
    """Something the rest of the drive depends on failed."""


class CannotSatisfy(Exception):  # noqa: N818
    """The drive's environment is missing: :8010, its profile, or a `claude` to run Haiku."""


def say(text):
    print("  " + text, flush=True)


def setup(ok, detail):
    print(f"{'ok  ' if ok else 'FAIL'} setup: {detail}", flush=True)
    if not ok:
        raise Stop(detail)


def record(key, ok, detail):
    checks[key] = (True, not ok, detail)
    print(f"{'PASS' if ok else 'FAIL'} {key} -- {detail}", flush=True)


def unreached(key, why):
    checks[key] = (False, False, why)
    print(f"---- {key} not reached -- {why}", flush=True)


# --------------------------------------------------------------------------- the Hub


def api(method, path, body=None, timeout=240):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path,
        data,
        {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
        method=method,
    )
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode("utf-8", "replace")[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return 0, str(exc)


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def git(root, *args):
    subprocess.run(
        ["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


def preflight():
    global KEY
    with socket.socket() as sock:
        sock.settimeout(3)
        if sock.connect_ex(("127.0.0.1", PORT)) != 0:
            raise CannotSatisfy(
                f"the trial Hub :{PORT} does not answer. Start it from hub/ "
                f"(py -3.11 -m uvicorn hub.main:app --port {PORT}, DATABASE_URL naming the trial "
                "profile); the drive never starts one, never uses :8000 and does not retry."
            )
    key_file = TRIAL / "bootstrap-key.txt"
    if not key_file.exists() or not DB.exists():
        raise CannotSatisfy(f"the trial profile {TRIAL} has no bootstrap-key.txt or agentweave.db")
    KEY = key_file.read_text(encoding="utf-8").strip()
    code, out = api("GET", "/projects", timeout=60)
    if code != 200:
        raise CannotSatisfy(f":{PORT} answered GET /projects with {code}: {str(out)[:200]}")
    if shutil.which("claude") is None:
        raise CannotSatisfy("no `claude` executable on PATH, so no Haiku turn can run")


# --------------------------------------------------------------------------- the throwaway project


def hub_modules():
    """This checkout's `hub` package, bound to the database :8010 serves."""
    os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    sys.path.insert(0, str(REPO / "hub"))
    from hub import lessons, vault  # noqa: PLC0415 -- needs the path and database set above
    from hub.db.engine import async_session_factory  # noqa: PLC0415

    return lessons, vault, async_session_factory


class Project:
    def __init__(self):
        root = pathlib.Path.home() / ".agentweave" / "drive-projects" / "vault-index-drive"
        root = root / STAMP / "proj"
        root.mkdir(parents=True)
        git(root, "init", "-q", "-b", "main")
        (root / "README.md").write_text(
            "A throwaway project for the vault index drive.\n", encoding="utf-8"
        )
        (root / ".gitignore").write_text(".agentweave/\n", encoding="utf-8")
        git(root, "add", "README.md", ".gitignore")
        git(root, "commit", "-q", "-m", "seed")
        self.root = root
        code, out = api(
            "POST", "/projects/open", {"path": str(root), "name": f"vault-index-{STAMP}"}
        )
        setup(code in (200, 201), f"the throwaway project opens ({code} {str(out)[:200]})")
        self.id = out["id"]
        self.base = f"/projects/{self.id}"
        say(f"project {self.id} at {root}")
        # The database the drive writes through must be the one :8010 serves.
        setup(
            bool(ro("select id from projects where id=?", (self.id,))),
            f"{DB} is the database :{PORT} serves (it holds project {self.id})",
        )
        api("PATCH", self.base, {"main_branch": "main"})
        self.runs = []

    def agents(self):
        code, runner = api(
            "POST", f"{self.base}/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU}
        )
        setup(code in (200, 201), f"a Haiku runner ({code} {str(runner)[:200]})")
        for name in (BUILDER, TALKER):
            code, out = api(
                "POST", f"{self.base}/agents", {"name": name, "runner_id": runner["id"]}
            )
            setup(code in (200, 201), f"agent {name} on Haiku ({code} {str(out)[:200]})")

    def lessons(self):
        """PINNED and RANKED, written and promoted through the Hub's lesson code; RANKED repeats
        in one build more, so its use score is the higher."""
        code, settings = api("GET", f"{self.base}/vault/settings")
        setup(code == 200, f"vault settings read ({code} {str(settings)[:200]})")
        private = pathlib.Path(settings["effective_private_location"])
        lessons, vault, sessions = hub_modules()

        async def promote(rule, builds):
            written = lessons.write_candidate(
                self.root,
                private,
                rule=rule,
                reason="Because a reader scans the notes folder quickly.",
                cites=["tt-vault-index-drive"],
                origin={
                    "kind": "retrospective",
                    "build": builds[0],
                    "task": None,
                    "transition": None,
                    "source": None,
                },
                paths=["notes/**"],
                made_by={"job": "vault-index-drive"},
            )
            lesson_id = written["id"]
            async with sessions() as db:
                await lessons.record_challenge(
                    db,
                    self.id,
                    self.root,
                    private,
                    lesson_id,
                    verdict="stand",
                    reason="written by the drive",
                    model="drive",
                )
                block = None
                for build in builds[1:]:
                    block = await lessons.record_repeat(
                        db, self.id, self.root, private, lesson_id, build=build, entry=lesson_id
                    )
            return lesson_id, block

        try:
            pinned, pblock = asyncio.run(
                promote(PINNED_RULE, [f"build-vid-a-{STAMP}", f"build-vid-b-{STAMP}"])
            )
            ranked, rblock = asyncio.run(
                promote(
                    RANKED_RULE,
                    [f"build-vid-a-{STAMP}", f"build-vid-b-{STAMP}", f"build-vid-c-{STAMP}"],
                )
            )
        except vault.VaultError as exc:
            setup(False, f"the Hub's lesson code refused the drive's lessons: {exc}")
        setup(
            pblock["state"] == "promoted" and rblock["state"] == "promoted",
            f"PINNED {pinned} is {pblock['state']} (2 builds), RANKED {ranked} is "
            f"{rblock['state']} (3 builds)",
        )
        git(self.root, "add", "-A")
        git(self.root, "commit", "-q", "-m", "the drive's lessons")
        self.pinned, self.ranked = pinned, ranked

    def pin(self):
        code, out = api("POST", f"{self.base}/vault/index/pins", {"entry_id": self.pinned})
        say(f"operator pins PINNED {self.pinned}: {code} {str(out)[:300]}")
        if code == 200:
            ok = [p.get("entry_id") for p in (out or {}).get("pinned") or []] == [self.pinned]
            say(f"the index route lists PINNED as its only pin: {ok}")
        else:
            say("the pin route refused or does not exist: the turns are judged without a pin")

    def task(self):
        code, out = api(
            "POST",
            f"{self.base}/tasks",
            {"title": "Add notes/hello.txt", "description": TASK_MESSAGE, "assignee": BUILDER},
        )
        setup(code in (200, 201), f"the task is created ({code} {str(out)[:200]})")
        return out["id"]

    def stop(self, keep):
        for run_id, agent in self.runs:
            if ro(
                "select status from runs where id=? and status in ('queued','starting','running')",
                (run_id,),
            ):
                api("POST", f"{self.base}/agent/{agent}/stop", {})
        if keep:
            say(f"kept project {self.id} at {self.root}")
        else:
            # A 409 here has been a run still winding down; it deletes nothing, so ask again.
            for _ in range(10):
                code, out = api("DELETE", f"/projects/{self.id}")
                if code != 409:
                    break
                time.sleep(3)
            say(
                f"removed project {self.id}: {code}"
                + ("" if code in (200, 204) else f" {str(out)[:300]} (left on :{PORT})")
            )


# --------------------------------------------------------------------------- the turns


def context_of(run_id, agent):
    """The context the Hub wrote for *run_id*, or None while there is none."""
    rows = ro("select workspace_dir from runs where id=?", (run_id,))
    if not rows or not rows[0][0]:
        return None
    folder = pathlib.Path(rows[0][0]) / ".agentweave" / "context"
    for path in (folder / f"{agent}.{run_id}.md", folder / f"{agent}.md"):
        if path.exists():
            return path.read_text(encoding="utf-8", errors="replace")
    return None


def turn(project, agent, message, label, task_id=None):
    """Start one real turn and answer (run id, its captured context or None)."""
    body = {"agent": agent, "message": message}
    if task_id:
        body["task_id"] = task_id
    before = {
        r[0] for r in ro("select id from runs where project_id=? and agent=?", (project.id, agent))
    }
    code, out = api("POST", f"{project.base}/agent/trigger", body)
    run_id = out.get("run_id") if isinstance(out, dict) else None
    if code < 300 and not run_id:
        # A queued trigger answers no run id yet: the run is the agent's first new one.
        end = time.time() + 120
        while time.time() < end and not run_id:
            fresh = [
                r[0]
                for r in ro(
                    "select id from runs where project_id=? and agent=? " "order by started_at",
                    (project.id, agent),
                )
                if r[0] not in before
            ]
            run_id = fresh[0] if fresh else None
            time.sleep(SAMPLE)
    setup(
        code < 300 and bool(run_id),
        f"{label}: a turn of {agent} starts ({code} " f"{json.dumps(out)[:300]})",
    )
    project.runs.append((run_id, agent))
    context, status, started = None, None, time.time()
    while time.time() - started < TURN_CAP:
        if context is None:
            context = context_of(run_id, agent)
        rows = ro("select status, error from runs where id=?", (run_id,))
        status = rows[0][0] if rows else None
        if status not in (None, *LIVE):
            break
        time.sleep(SAMPLE)
    else:
        api("POST", f"{project.base}/agent/{agent}/stop", {})
        say(f"{label}: the turn did not end within {TURN_CAP} s; stopped it")
    if context is None:
        context = context_of(run_id, agent)
    say(
        f"{label}: run {run_id} ended {status!r} after {int(time.time() - started)} s; context "
        f"{'captured, ' + str(len(context)) + ' characters' if context else 'not captured'}"
    )
    return run_id, context


def section(context):
    """The `### Knowledge vault` section's lines, or None when the context has none."""
    lines = context.splitlines()
    if HEADING not in (line.strip() for line in lines):
        return None
    start = [line.strip() for line in lines].index(HEADING) + 1
    body = []
    for line in lines[start:]:
        if line.lstrip().startswith("#"):
            break
        body.append(line.rstrip())
    return body


def lesson_ids(body):
    return [m.group(1) for m in (LESSON_LINE.search(line) for line in body) if m]


def judge_contexts(project, contexts):
    """The three context checks, each on both runs' sections."""
    missing = [label for label, (_, ctx) in contexts.items() if not ctx]
    if missing:
        for key in KEYS[:3]:
            unreached(key, f"no assembled context captured for the {', '.join(missing)} run")
        return
    found = {}
    for label, (run_id, ctx) in contexts.items():
        body = section(ctx)
        found[label] = (run_id, body, lesson_ids(body or []))
    want = {
        "pinned-entry-in-context": (0, project.pinned, "PINNED"),
        "ranked-entry-second": (1, project.ranked, "RANKED"),
    }
    for key, (at, entry, name) in want.items():
        wrong = []
        for label, (run_id, body, ids) in found.items():
            if body is None:
                wrong.append(f"{label} run {run_id}: no '{HEADING}' section")
            elif len(ids) <= at or ids[at] != entry:
                wrong.append(
                    f"{label} run {run_id}: lesson line {at + 1} is "
                    f"{ids[at] if len(ids) > at else 'absent'} (lesson ids {ids}), "
                    f"not {name} {entry}; section {' | '.join(body)[:300]!r}"
                )
        record(
            key,
            not wrong,
            "; ".join(wrong) or f"{name} {entry} is lesson line {at + 1} " "in both runs",
        )
    wrong = []
    for label, (run_id, body, _ids) in found.items():
        if body is None:
            wrong.append(f"{label} run {run_id}: no '{HEADING}' section")
            continue
        tool = [i for i, line in enumerate(body) if TOOL_LINE in line]
        last_lesson = max(
            (i for i, line in enumerate(body) if LESSON_LINE.search(line)), default=-1
        )
        if not tool:
            wrong.append(
                f"{label} run {run_id}: the section does not hold the tool line " f"{TOOL_LINE!r}"
            )
        elif tool[0] < last_lesson:
            wrong.append(f"{label} run {run_id}: the tool line comes before a lesson line")
    record("tool-line-present", not wrong, "; ".join(wrong) or "the tool line ends both sections")


def judge_shows(project, contexts):
    """A missing vault_index_shows table reads as no shown rows for each run, so on code without
    the feature this check fails at its own assertion, as absent lesson lines do."""
    try:
        ro("select 1 from vault_index_shows limit 1")
        table = True
    except sqlite3.OperationalError as exc:
        table = False
        say(f"no vault_index_shows table in {DB.name} ({exc}): no run has shown rows")
    wrong = []
    for label, (run_id, _ctx) in contexts.items():
        rows = []
        if table:
            rows = ro(
                "select entry_id, position from vault_index_shows where project_id=? and "
                "run_id=? and outcome='shown' order by position",
                (project.id, run_id),
            )
        if [tuple(r) for r in rows[:2]] != [(project.pinned, 1), (project.ranked, 2)]:
            wrong.append(
                f"{label} run {run_id}: shown rows {rows}, not "
                f"[({project.pinned}, 1), ({project.ranked}, 2)]"
            )
    record("shows-logged", not wrong, "; ".join(wrong) or "both runs logged PINNED 1, RANKED 2")


def observe_reads(project, contexts):
    """Whether an agent read a lesson: an observation, never a check."""
    for label, (run_id, _ctx) in contexts.items():
        try:
            rows = ro("select entry_id from vault_reads where run_id=?", (run_id,))
        except sqlite3.OperationalError as exc:
            print(f"observation {label}-read-a-lesson: unknown -- {exc}", flush=True)
            continue
        read = [r[0] for r in rows if r[0] in (project.pinned, project.ranked)]
        print(
            f"observation {label}-read-a-lesson: {'yes' if read else 'no'} -- vault_reads for "
            f"run {run_id}: {[r[0] for r in rows]}",
            flush=True,
        )


def drive(project):
    project.agents()
    project.lessons()
    project.pin()
    task_id = project.task()
    contexts = {
        "task": turn(project, BUILDER, TASK_MESSAGE, "task turn", task_id=task_id),
        "conversation": turn(project, TALKER, CHAT_MESSAGE, "conversation turn"),
    }
    judge_contexts(project, contexts)
    judge_shows(project, contexts)
    observe_reads(project, contexts)


def baseline():
    print(
        "\nBASELINE (the drive_baseline shape; only reached checks belong in a baseline)",
        flush=True,
    )
    left_out = []
    for key in KEYS:
        reached, failed, detail = checks.get(key, (False, False, "not reached"))
        if not reached:
            left_out.append(f"{key} ({detail[:200]})")
            continue
        print(
            f"check {key}: reached=yes failed_at_assertion={'yes' if failed else 'no'} -- "
            f"{detail[:700]}",
            flush=True,
        )
    if left_out:
        print("not reached, so not part of the baseline: " + "; ".join(left_out), flush=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keep", action="store_true", help="leave the throwaway project")
    args = parser.parse_args()
    try:
        preflight()
    except CannotSatisfy as exc:
        print(f"CANNOT SATISFY: {exc}", flush=True)
        return 3
    project = None
    try:
        project = Project()
        drive(project)
    except Stop as exc:
        print(f"STOPPED in setup: {exc}", flush=True)
    finally:
        if project is not None:
            project.stop(args.keep)
    baseline()
    failed = [k for k, (_, f, _) in checks.items() if f]
    complete = all(checks.get(k, (False,))[0] for k in KEYS)
    print(("FAILED: " + ", ".join(failed)) if failed or not complete else "ALL PASS", flush=True)
    return 1 if failed or not complete else 0


if __name__ == "__main__":
    sys.exit(main())
