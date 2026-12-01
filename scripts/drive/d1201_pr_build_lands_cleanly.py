"""Acceptance drive for `a-pull-request-build-lands-every-task-without-hand-repairs-and-says-
truthfully-what-landed` (spdoc-9821d83575a4), criterion `drive-three-task-pr-build` (FR-6), 2026-12-01.

Written before the build of the rest (task `write-drive`). On today's code it fails at T2's landing:
T1's push squashes the build into one commit whose only parent is GitHub's main and resets the local
build branch to it (hub/hub/pull_requests.py, `push`), so T2 -- whose branch holds T1's own commit and
edits the line T1 edited -- replays T1's change onto the squash and is sent back as merge-needed.

It drives a Hub it starts itself on AW_DRIVE_PORT (default 8010) from THIS checkout's `hub/`, on the
trial profile's database (AW_DRIVE_DB overrides; never :8000), with slice 1's `gh.exe` shim and stub
`claude` on its PATH (`pr_landing_drive.start_hub`): every turn fails at once, so the operator's
hand is the only builder -- it commits each task's change in the task's own checkout, records
accepted evidence at that commit and approves. No branch or checkout is ever repaired by the drive.
(The criterion's Check line says real Haiku runs; a hand-made builder is used instead, as slice 1's
and 2's drives do, so the landing is the only thing that varies between runs.)

The remote is a THROWAWAY private GitHub repository, created with `gh repo create --private` and
deleted with `gh repo delete --yes` at the end (AW_DRIVE_KEEP=1 keeps it). Deleting needs the
`delete_repo` scope (`gh auth refresh -h github.com -s delete_repo`); without it the drive says so
and prints the command that deletes the repository.

The project: PR landing on, `pr_single_commit` stored as on (through the settings route where it
still exists, and written to the trial database's `projects` row where the route ignores it). One
document, four tasks, each with its own requirement, built with landing `pull_request`:

  T1  sets `value.txt` to `value: 1`
  T2  depends on T1, sets it to `value: 2`   (the line T1 edited)
  T3  depends on T2, sets it to `value: 3`   (the line T2 edited)
  T4  approved with no commit of its work

  1. T1 worked and approved; T2's checkout is provisioned before T1 lands (so T2 is branched before
     T1's push), worked, and approved once T1 reads pushed; T3 likewise after T2. Each landing must
     end `pushed`: a send-back (merge-needed) fails the drive there.
  2. T4 completed with nothing committed and approved: its landing reads 'nothing to land'.
  3. The PR reads ready; the drive merges it with `gh pr merge --merge`, gives the Hub up to
     NOTICE_WAIT seconds to notice by itself, then presses 'check now'.
  4. T1..T3 read landed naming the PR and its merge commit; T4 reads 'nothing to land'; the
     Overview lists no approved task that did not land and no stall; a retry of T1 is refused and
     adds no landing record; the local and remote main are the same commit.
  Throughout, a sampler reads each task's status and landing and the build's PR state every second
  (`samples.jsonl` in the artefacts directory), and the drive fails if any sample shows a task
  sent back or at revision_needed.

The last lines print the criterion in the `drive_baseline` form:
  check drive-three-task-pr-build: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>

    py -3.11 scripts/drive/d1201_pr_build_lands_cleanly.py
"""

import datetime
import hashlib
import json
import os
import secrets
import pathlib
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))

import pr_landing_drive as prl  # noqa: E402 -- slice 1's drive: the Hub, the gh shim, the helpers
from pr_landing_drive import api, check, poll, run  # noqa: E402

sys.stdout.reconfigure(encoding="utf-8")

STAMP = prl.STAMP
TMP = prl.TMP.parent.parent / "drive-d1201" / STAMP
# slice 1's start_hub and audit_calls read these from their own module
prl.TMP, prl.calls_log = TMP, TMP / "gh-calls.jsonl"
DB = prl.DB
CRITERION = "drive-three-task-pr-build"
MAIN = "main"
FILE = "value.txt"
BUILDER, CHECKER = prl.BUILDER, prl.CHECKER
KEYS = ("t1", "t2", "t3", "t4")
PUSH_WAIT = 600
NOTICE_WAIT = int(os.environ.get("AW_DRIVE_NOTICE_WAIT") or 90)
DID_NOT_LAND = "was approved but did not land"
NOTHING_TO_LAND = "nothing to land"
#: hub/hub/scheduler.py `_abandoned_work_reason`: a turn the stub `claude` could not run
STUB_STALL = "could not start:"


def payload(title):
    def task(key, req, what, after=None):
        row = {"key": key, "title": what, "requirements": [req], "files": [FILE],
               "description": f"{what}. Change nothing else.", "builder": BUILDER,
               "reviewer": CHECKER}
        if after:
            row["depends_on"] = [after]
        return row
    return {
        "schema_version": 1, "kind": "change-spec", "title": title,
        "summary": "Three chained edits of one line and a task with nothing to commit.",
        "problem": "Drive a pull-request build whose tasks are branched before the one before "
                   "them lands.",
        "scope": {"in_scope": [FILE], "non_goals": ["Anything else"]},
        "requirements": [{"key": k, "modal": "MUST",
                          "statement": f"The throwaway repository MUST carry change {k}."}
                         for k in KEYS],
        "acceptance_criteria": [{"key": f"has-{k}", "requirement": k, "given": "the repository",
                                 "when": "it is read", "then": f"it has change {k}",
                                 "how_to_check": f"read {FILE}", "checked_by": "agent"}
                                for k in KEYS],
        "tasks": [task("t1", "t1", f"Set {FILE} to value: 1"),
                  task("t2", "t2", f"Set {FILE} to value: 2", "t1"),
                  task("t3", "t3", f"Set {FILE} to value: 3", "t2"),
                  task("t4", "t4", "Confirm the repository needs no change")],
        "delivery": {"mode": "flow", "agent": BUILDER, "builders": [BUILDER], "level": "reviewed",
                     "stop_when_queue_empties": True, "cron": "0 0 1 1 *",
                     "reasons": {"mode": "Four tasks.", "agent": "Default."}},
    }


# --- the throwaway repository --------------------------------------------------------------------


def create_repo():
    owner = run(TMP, "gh", "api", "user", "-q", ".login")
    name = f"{owner}/aw-drive-d1201-{STAMP}-{os.getpid()}"
    root = TMP / "proj"
    root.mkdir(parents=True)
    run(root, "git", "init", "-q", "-b", MAIN)
    run(root, "git", "config", "user.email", "d@example.invalid")
    run(root, "git", "config", "user.name", "drive")
    (root / FILE).write_text("value: 0\n", encoding="utf-8")
    (root / "README.md").write_text(f"Throwaway repository of drive d1201 ({STAMP}).\n",
                                    encoding="utf-8")
    run(root, "git", "add", FILE, "README.md")
    run(root, "git", "commit", "-q", "-m", "drive: start")
    out = subprocess.run(["gh", "repo", "create", name, "--private",
                          "--description", "AgentWeave drive d1201; safe to delete"],
                         cwd=root, capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise prl.Stop(f"the throwaway repository cannot be created: {out.stderr.strip()}")
    run(root, "git", "remote", "add", "origin", f"https://github.com/{name}.git")
    run(root, "git", "push", "-q", "-u", "origin", MAIN)
    return name, root


def delete_repo(name):
    if os.environ.get("AW_DRIVE_KEEP"):
        print(f"AW_DRIVE_KEEP set: the throwaway repository {name} is kept")
        return
    out = subprocess.run(["gh", "repo", "delete", name, "--yes"], capture_output=True, text=True,
                         encoding="utf-8")
    if out.returncode:
        print(f"the throwaway repository {name} was NOT deleted: {out.stderr.strip()}\n"
              "  give gh the scope once:  gh auth refresh -h github.com -s delete_repo\n"
              f"  then delete it:          gh repo delete {name} --yes")
    else:
        print(f"deleted the throwaway repository {name}")


# --- the trial database, read (and the one setting written) --------------------------------------


def db_read(sql, *args):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def store_single_commit(project_id):
    """`pr_single_commit` stored as on: the route stores it on today's code; where the route
    ignores it (FR-2) the column is written directly, as a project that had it on before keeps it."""
    rows = db_read("select pr_single_commit from projects where id = ?", project_id)
    if rows and rows[0][0]:
        return True
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute("update projects set pr_single_commit = 1 where id = ?", (project_id,))
        con.commit()
    finally:
        con.close()
    rows = db_read("select pr_single_commit from projects where id = ?", project_id)
    return bool(rows and rows[0][0])


def as_agent(pid, agent, method, path, body=None):
    """One agent-plane call as *agent*, with a run credential seeded for the call's span, as the
    Hub tests seed one (d1029's `hold`): confirming criteria is an agent's act, not the operator's."""
    token = "aw_run_" + secrets.token_urlsafe(24)
    run_id = "run-d1201-" + secrets.token_hex(4)
    now = datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(
            "insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
            "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
            (run_id, pid, agent, now, hashlib.sha256(token.encode("utf-8")).hexdigest()))
        con.commit()
    finally:
        con.close()
    saved = prl.key
    prl.key = lambda: token
    try:
        return api(method, "/agent-actions" + path, body)
    finally:
        prl.key = saved
        con = sqlite3.connect(DB.as_posix(), timeout=30)
        try:
            con.execute("update runs set status='completed', ended_at=? where id=?",
                        (now, run_id))
            con.commit()
        finally:
            con.close()


def landing_rows(task_id):
    return db_read("select id, state, reason, landed_sha from task_landings where task_id = ? "
                   "order by created_at, id", task_id)


# --- the sampler -------------------------------------------------------------------------------


class Sampler(threading.Thread):
    """Each task's status and latest landing, and the build's PR, once a second."""

    def __init__(self, build):
        super().__init__(daemon=True)
        self.build, self.stop = build, threading.Event()
        self.samples, self.timeline = [], {k: [] for k in KEYS}
        self.timeline["pr"] = []
        self.sent_back = []
        # When each task's checkout first held the file, and when its landing first read pushed.
        self.provisioned, self.pushed = {}, {}
        self.log = open(TMP / "samples.jsonl", "w", encoding="utf-8")  # noqa: SIM115

    def run(self):
        while not self.stop.is_set():
            started = time.time()
            try:
                self.sample()
            except Exception as exc:  # noqa: BLE001 -- a missed sample is logged, not fatal
                self.log.write(json.dumps({"t": started, "error": str(exc)}) + "\n")
            self.stop.wait(max(0.0, 1.0 - (time.time() - started)))
        self.log.close()

    def note(self, key, stage, t):
        line = self.timeline[key]
        if line and line[-1][0] == stage:
            line[-1][2] = t
        else:
            line.append([stage, t, t])
            print(f"  [sample {time.strftime('%H:%M:%S', time.localtime(t))}] {key}: {stage}",
                  flush=True)

    def sample(self):
        t = time.time()
        row = {"t": t, "tasks": {}}
        for key in KEYS:
            task = self.build.tasks[key]
            _, info = api("GET", f"{self.build.base}/tasks/{task['id']}", timeout=30)
            _, checks = api("GET", f"{self.build.base}/tasks/{task['id']}/checks", timeout=30)
            landing = (checks or {}).get("landing") or {} if isinstance(checks, dict) else {}
            status = (info or {}).get("status") if isinstance(info, dict) else None
            state = landing.get("state")
            if key not in self.provisioned and (self.build.checkout(key) / FILE).exists():
                self.provisioned[key] = t
            if key not in self.pushed and state == "pushed":
                self.pushed[key] = t
            row["tasks"][key] = {"status": status, "landing": state,
                                 "reason": landing.get("reason"),
                                 "landed_sha": landing.get("landed_sha")}
            self.note(key, f"{status}/{state or '-'}", t)
            if state == "sent_back" or status == "revision_needed":
                self.sent_back.append((key, status, state, landing.get("reason")))
        pr = self.build.pr()
        row["pr"] = {k: pr.get(k) for k in ("number", "state", "url", "error")}
        self.note("pr", str(pr.get("state")), t)
        self.samples.append(row)
        self.log.write(json.dumps(row) + "\n")
        self.log.flush()


# --- the build ---------------------------------------------------------------------------------


class Build:
    def __init__(self, pid, base, root):
        self.base, self.root = base, root
        self.title = f"d1201 PR build {STAMP}"
        self.doc = f"spec/changes/d1201-pr-build-{STAMP}/spec.json"
        quoted = urllib.parse.quote(self.doc)
        code, out = api("POST", f"{base}/project/documents",
                        {"title": self.title, "kind": "change-spec", "path": self.doc})
        check("setup: document created", code == 201, f"{code} {out}", fatal=True)
        code, out = api("PUT", f"{base}/project/documents/{self.doc}/content",
                        {"document": payload(self.title)})
        check("setup: document saves", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        minted = (out or {}).get("identifiers") or {}
        self.ids = {k: minted.get(k) for k in KEYS}
        code, out = as_agent(pid, CHECKER, "POST", "/spec/documents/confirm-criteria", {
            "path": self.doc,
            "confirmations": [{"criterion": f"has-{k}", "kind": "new"} for k in KEYS]})
        check("setup: the criteria are confirmed", code == 200, f"{code} {str(out)[:400]}",
              fatal=True)
        _, read = api("GET", f"{base}/project/spec?path={quoted}")
        version = read.get("content_version") if isinstance(read, dict) else None
        code, out = api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                        {"reason": "drive", "approve_anyway": True, "content_version": version})
        check("setup: document approved", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        code, out = api("POST", f"{base}/project/documents/build?path={quoted}",
                        {"driver": "flow", "level": "reviewed", "builders": [BUILDER],
                         "landing": "pull_request"})
        check("setup: Build accepts landing 'pull request'", code == 200,
              f"{code} {str(out)[:600]}", fatal=True)
        self.build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
        _, tasks = api("GET", f"{base}/tasks?limit=200")
        rows = tasks["tasks"] if isinstance(tasks, dict) else tasks
        self.tasks = {t["spec_task_key"]: t for t in rows
                      if t.get("spec_document_id") and t.get("build_id") == self.build_id}
        check(f"setup: build {self.build_id} carries {', '.join(KEYS)}", set(self.tasks) == set(KEYS),
              str(sorted(self.tasks)), fatal=True)

    def view(self):
        _, read = api("GET", f"{self.base}/project/spec?path={urllib.parse.quote(self.doc)}",
                      timeout=30)
        rows = ((read or {}).get("builds") or []) if isinstance(read, dict) else []
        return next((b for b in rows if b.get("id") == self.build_id), {})

    def pr(self):
        return (self.view() or {}).get("pull_request") or {}

    def check_now(self):
        return api("POST", f"{self.base}/project/builds/{self.build_id}/pull-request/check"
                           "?wait=true", {}, timeout=300)

    def landing(self, key):
        _, checks = api("GET", f"{self.base}/tasks/{self.tasks[key]['id']}/checks")
        return (checks or {}).get("landing") or {} if isinstance(checks, dict) else {}

    def checkout(self, key):
        return self.root / ".agentweave" / "tasks" / self.tasks[key]["id"]

    def provision(self, key):
        """The Hub provisions a task's checkout when a turn starts on it: trigger the builder (its
        stub `claude` fails the turn at once) and wait for the checkout."""
        wt = self.checkout(key)
        if (wt / FILE).exists():
            return wt
        code, out = api("POST", f"{self.base}/agent/trigger",
                        {"agent": BUILDER, "task_id": self.tasks[key]["id"],
                         "message": "drive: provision this task's checkout"})
        check(f"{key}: checkout provisioned by a turn", poll(lambda: (wt / FILE).exists(), 180, 2),
              f"{code} {str(out)[:300]}", fatal=True)
        time.sleep(10)  # let the failed turn finish before the hand-made commit
        return wt

    def commit(self, key, value):
        wt = self.provision(key)
        (wt / FILE).write_text(f"value: {value}\n", encoding="utf-8")

        def attempt():
            # The Hub may run git in the same checkout (a turn it started); its index.lock
            # refuses ours until it ends, so try again.
            try:
                run(wt, "git", "add", FILE)
                run(wt, "git", "-c", "user.email=d@example.invalid", "-c", "user.name=drive",
                    "commit", "-q", "-m", f"drive: {key} sets value {value}")
                return True
            except RuntimeError as exc:
                if "index.lock" not in str(exc):
                    raise
                return False

        check(f"{key}: value {value} committed in its own checkout", poll(attempt, 120, 3),
              fatal=True)
        return run(wt, "git", "rev-parse", "HEAD")

    def complete(self, key, head=None):
        task = self.tasks[key]
        api("PATCH", f"{self.base}/tasks/{task['id']}", {"status": "completed"})
        if head is None:
            return
        code, out = api("POST", f"{self.base}/project/spec/evidence",
                        {"identifier": self.ids[key], "document": self.doc, "task_id": task["id"],
                         "kind": "manual_observation", "commit": head, "covers": "full",
                         "summary": f"drive: {key} set {FILE} at {head[:12]}"})
        check(f"{key}: evidence recorded and accepted at {head[:8]}",
              code == 201 and (out or {}).get("review_state") == "accepted",
              f"{code} {str(out)[:300]}")

    def set_status(self, key, status, **extra):
        return api("PATCH", f"{self.base}/tasks/{self.tasks[key]['id']}",
                   {"status": status, **extra})

    def approve(self, key):
        self.set_status(key, "under_review")

        def still_running(out):
            detail = out.get("detail") if isinstance(out, dict) else None
            return isinstance(detail, dict) and bool(detail.get("unfinished"))

        end = time.time() + 180
        code, out = self.set_status(key, "approved")
        while code == 409 and still_running(out) and time.time() < end:
            time.sleep(5)
            code, out = self.set_status(key, "approved")
        check(f"{key}: approved", code == 200, f"{code} {str(out)[:600]}", fatal=True)

    def wait_landing_ends(self, key, secs=PUSH_WAIT):
        """The task's landing once it has left the queue and its check: (state, reason)."""
        def ended():
            landing = self.landing(key)
            state = landing.get("state")
            if state in ("pushed", "landed", "not_landed", "sent_back"):
                return state, landing.get("reason") or ""
            _, info = api("GET", f"{self.base}/tasks/{self.tasks[key]['id']}")
            if isinstance(info, dict) and info.get("status") == "revision_needed":
                return "revision_needed", (info.get("notes") or landing.get("reason") or "")
            return None
        return poll(ended, secs, 1) or (self.landing(key).get("state"), "did not end in time")


# --- the drive ---------------------------------------------------------------------------------


def drive(state):
    name, root = create_repo()
    state["repo"] = name
    print(f"throwaway repository: https://github.com/{name}", flush=True)
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"d1201-{STAMP}"})
    check("setup: the project opens", code in (200, 201), f"{code} {project}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    state["base"] = base
    api("PATCH", base, {"main_branch": MAIN})
    code, out = api("PUT", f"{base}/settings",
                    {"allow_agent_jobs": True, "pr_landing": True, "pr_single_commit": True})
    if code != 200:
        # FR-2 may have made the route ignore the field; a route that refuses it outright would
        # break every older app window's settings save, which the drive reports but works around.
        check("setup: the settings route accepts a request naming pr_single_commit", False,
              f"{code} {str(out)[:300]}")
        code, out = api("PUT", f"{base}/settings", {"allow_agent_jobs": True, "pr_landing": True})
    check("setup: PR landing turned on", code == 200, f"{code} {str(out)[:300]}", fatal=True)
    check("setup: pr_single_commit stored as on", store_single_commit(pid),
          "projects.pr_single_commit in the trial database", fatal=True)
    code, runner = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude",
                                                    "model": prl.HAIKU})
    check("setup: a Haiku runner", code in (200, 201), f"{code} {runner}", fatal=True)
    for agent in (BUILDER, CHECKER):
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": runner["id"]})
        check(f"setup: agent {agent}", code in (200, 201), f"{code} {out}", fatal=True)

    build = Build(pid, base, root)
    state["build"] = build
    sampler = Sampler(build)
    state["sampler"] = sampler
    sampler.start()
    state["reached"] = True

    # 1. The chain: each task branched before the one before it lands.
    head = build.commit("t1", 1)
    build.complete("t1", head)
    build.approve("t1")
    for key, before, value in (("t2", "t1", 2), ("t3", "t2", 3)):
        head = build.commit(key, value)
        build.complete(key, head)
        landed, reason = build.wait_landing_ends(before)
        branched, pushed = sampler.provisioned.get(key), sampler.pushed.get(before)
        print(f"  {key}'s checkout first sampled at {stamp(branched)}; {before} first sampled "
              f"pushed at {stamp(pushed)}"
              + (f" ({key} branched {pushed - branched:.0f} s before {before}'s push)"
                 if branched and pushed and branched <= pushed else ""), flush=True)
        check(f"{before}'s landing pushed to the build's pull request", landed == "pushed",
              f"{landed}: {reason}", fatal=True)
        build.approve(key)
    landed, reason = build.wait_landing_ends("t3")
    check("t3's landing pushed to the build's pull request", landed == "pushed",
          f"{landed}: {reason}", fatal=True)

    # 2. A task approved with no commit of its work.
    build.complete("t4")
    build.approve("t4")
    landed, reason = build.wait_landing_ends("t4")
    check("t4 (no commit) reads 'nothing to land'",
          landed == "not_landed" and NOTHING_TO_LAND in reason, f"{landed}: {reason}")

    # 3. The pull request, merged by the drive.
    pr = build.pr()
    url = pr.get("url")
    check("the build has a pull request", bool(url), str(pr), fatal=True)
    ready = poll(lambda: not prl.gh_json(root, "pr", "view", url, "--json", "isDraft")["isDraft"],
                 PUSH_WAIT, 5)
    check("the pull request reads ready once every task is pushed", ready,
          str(prl.gh_json(root, "pr", "view", url, "--json", "isDraft,state")), fatal=True)
    run(root, "gh", "pr", "merge", url, "--merge")
    merged = prl.gh_json(root, "pr", "view", url, "--json", "state,mergeCommit,number")
    sha = (merged.get("mergeCommit") or {}).get("oid", "")
    check("the drive merged the pull request with a merge commit",
          merged.get("state") == "MERGED" and bool(sha), str(merged), fatal=True)
    noticed = poll(lambda: build.pr().get("state") == "merged", NOTICE_WAIT, 1)
    print(f"  the Hub {'noticed the merge by itself' if noticed else 'had not noticed the merge'}"
          f" within {NOTICE_WAIT} s", flush=True)
    if not noticed:
        code, out = build.check_now()
        print(f"  'check now': {code} {str(out)[:200]}", flush=True)
    check("the Hub reads the pull request merged",
          poll(lambda: build.pr().get("state") == "merged", 60, 1), str(build.pr()))
    time.sleep(3)  # a few samples of the end state

    # 4. What the record says.
    number = merged.get("number")
    for key in ("t1", "t2", "t3"):
        landing = build.landing(key)
        check(f"{key} reads landed in pull request #{number} naming its merge commit",
              landing.get("state") == "landed" and landing.get("landed_sha") == sha
              and f"#{number}" in (landing.get("reason") or ""),
              f"{landing.get('state')} {landing.get('landed_sha')} {landing.get('reason')!r}; "
              f"merge commit {sha}")
    landing = build.landing("t4")
    check("t4 still reads 'nothing to land'", landing.get("state") == "not_landed"
          and NOTHING_TO_LAND in (landing.get("reason") or ""),
          f"{landing.get('state')} {landing.get('reason')!r}")
    _, overview = api("GET", f"{base}/overview")
    needs = (overview or {}).get("needs") or [] if isinstance(overview, dict) else []
    ours = {t["id"] for t in build.tasks.values()}
    # The stub `claude` fails every turn on purpose, so a stall saying a profile could not start
    # (delivery refused, the Hub stopped retrying) is the drive's own doing, not a landing: it is
    # printed and left out. Any other stall on the build's tasks -- a landing or mender one -- fails.
    stub = [n.get("title") for n in needs if n.get("kind") == "stall"
            and (n.get("target") or {}).get("id") in ours and STUB_STALL in (n.get("title") or "")]
    for title in stub:
        print(f"  left out, the stub's own delivery stall: {title}", flush=True)
    bad = [n.get("title") for n in needs
           if n.get("title") not in stub
           and (DID_NOT_LAND in (n.get("title") or "")
                or ((n.get("target") or {}).get("id") in ours
                    and n.get("kind") in ("merge", "stall")))]
    check("the Overview lists no approved task that did not land, and no landing stall on the "
          "build's tasks",
          isinstance(overview, dict) and not bad, f"{bad}" if bad else f"{len(needs)} needs")
    t1 = build.tasks["t1"]["id"]
    before = landing_rows(t1)
    code, out = api("POST", f"{base}/tasks/{t1}/integrations/retry", {})
    time.sleep(3)
    after = landing_rows(t1)
    check("a retry of t1 is refused and adds no landing record",
          code == 409 and len(after) == len(before) and build.landing("t1").get("state") == "landed",
          f"{code} {str(out)[:300]}; landing records {len(before)} -> {len(after)}")
    remote = run(root, "git", "ls-remote", "origin", f"refs/heads/{MAIN}").split()[:1]
    local = run(root, "git", "rev-parse", MAIN)
    check("the local and remote main are the same commit", remote == [local],
          f"local {local} remote {remote}")


def stamp(t):
    return time.strftime("%H:%M:%S", time.localtime(t)) if t else "never"


def report(state):
    sampler = state.get("sampler")
    if sampler is not None:
        sampler.stop.set()
        sampler.join(10)
        print("\nstage timeline (from the 1 s samples):")
        for key, line in sampler.timeline.items():
            parts = [f"{stage} {end - start + 1:.0f}s" for stage, start, end in line]
            print(f"  {key}: " + " -> ".join(parts))
        sent = sorted(set(sampler.sent_back))
        check("no task was sent back at any sample", not sent,
              "; ".join(f"{k} {s}/{ls}: {r}" for k, s, ls, r in sent)[:1500])
        build = state.get("build")
        if build is not None:
            print("\nlanding records (trial database):")
            for key in KEYS:
                for row in landing_rows(build.tasks[key]["id"]):
                    print(f"  {key} {row[0]} {row[1]} {row[3] or ''} {row[2]!r}"[:300])


def tidy(state):
    base, build = state.get("base"), state.get("build")
    if base and build is not None:
        code, _ = api("POST", f"{base}/project/builds/{build.build_id}/stop")
        print(f"stopped build {build.build_id}: {code}")


def main():
    TMP.mkdir(parents=True, exist_ok=True)
    proc = prl.start_hub()
    state = {}
    stopped_at = None
    try:
        drive(state)
    except prl.Stop as exc:
        stopped_at = str(exc)
    finally:
        try:
            report(state)
            tidy(state)
        finally:
            subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
            if state.get("repo"):
                delete_repo(state["repo"])
    bad = [name for name, ok in results() if not ok]
    print(f"\n{len(results()) - len(bad)} passed, {len(bad)} failed  (artefacts: {TMP})")
    reached = "yes" if state.get("reached") else "no"
    failed = "yes" if bad and state.get("reached") else "no"
    detail = (f"first failure: {bad[0]}" if bad else "every step passed")
    if stopped_at and not state.get("reached"):
        detail = f"stopped before the build ran: {stopped_at}"
    print(f"check {CRITERION}: reached={reached} failed_at_assertion={failed} -- {detail}")
    sys.exit(1 if bad or stopped_at else 0)


def results():
    return prl.results


if __name__ == "__main__":
    main()
