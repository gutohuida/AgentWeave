"""Acceptance drive for `the-pull-request-host-is-one-interface` (spdoc-e4afeb3cedab), criterion
`acceptance-drive-alias-pr-build` (FR-7 explicit-host), written 2026-12-01 before the build.

On today's code it fails at its first stage: turning PR landing on in a project whose `origin` is
the ssh alias `git@aw-drive-gh:<owner>/<repo>.git` is refused with `no_github_remote` where
`no_host_remote` (naming GitHub and `gh`) is expected, and the project's settings carry no
`pr_host`. Nothing after that stage can run without the setting, so the drive stops there.

It starts its own Hub on :8020 (`--port`) from this checkout's `hub/`, on a fresh database under
~/.agentweave/hub/profiles/drive8020/pr-host-<stamp>/ (never :8000, and not :8010, which another
spec drives), and stops it at the end. Real agent turns bind Haiku, the cheapest model the catalog
declares.

The remote is a small private scratch repository on the signed-in GitHub account (SCRATCH,
created with `gh repo create --private` when absent and kept between runs). It carries a one-job
GitHub Actions workflow whose check, `drive-check`, the project counts as its CI. The machine has
no ssh key GitHub knows, so the drive makes its own (~/.agentweave/drive/pr-host/aw-drive-gh,
ed25519, no passphrase) and registers it as a write deploy key on the scratch repository alone,
once. For the run it adds a `Host aw-drive-gh` block (HostName github.com, that key) to
~/.ssh/config between marker lines, and removes the block at the end, pass or fail.

Before anything else (a failure here means the criterion cannot be satisfied on this machine, to
be reported with report_cannot_satisfy, with no retry; exit code 2):
  - `gh` is signed in to github.com;
  - the scratch repository exists or can be created, and the deploy key is on it;
  - :8020 is free, then answers, and its startup log names the drive's own database;
  - `ssh -G aw-drive-gh` resolves to github.com and the deploy key authenticates.

Stages, each sampled every 30 s (the build's read route and `gh pr view`) and held where the
criterion says at least 60 s:
  1. refused-on-auto: `pr_host` reads `auto`; turning PR landing on is refused 400
     `no_host_remote`, the detail carrying host `github` and cli `gh` and a message naming GitHub
     and `gh`; PR landing stays off (60 s).
  2. host-github: `pr_host` set to `github`, and reads back.
  3. pr-landing-on: turning PR landing on is accepted (60 s).
  4. draft-pr: a one-task document built with landing `pull_request`; Builder's real Haiku turn
     does the task, the operator accepts its evidence and approves it; a draft PR opens on the
     scratch repository from the build branch.
  5. ci-read: the build's `pull_request.ci` carries `drive-check` (60 s).
  6. ready: the Hub readies the PR once CI passed; the drive waits 60 s, then merges it with
     `gh pr merge --merge` (outside the Hub).
  7. landed: the Hub reads the PR merged (it is asked with 'check now' if it has not noticed), the
     task reads landed naming the merge commit, and the local main is the merge commit (60 s).
The drive gives up 30 minutes after stage 1 starts.

The last line is the criterion in the `drive_baseline` form:
  check acceptance-drive-alias-pr-build: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>

    py -3.11 scripts/drive/pr_host_drive.py --port 8020
"""

import argparse
import base64
import datetime
import hashlib
import json
import os
import pathlib
import re
import secrets
import shutil
import socket
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
STAMP = time.strftime("%Y%m%d-%H%M%S")
PROFILE = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "drive8020" / f"pr-host-{STAMP}"
DB = PROFILE / "agentweave.db"
KEY = "aw_live_" + secrets.token_hex(16)
CRITERION = "acceptance-drive-alias-pr-build"
ALIAS = "aw-drive-gh"
SCRATCH = "aw-pr-host-drive-scratch"
SSH_DIR = pathlib.Path.home() / ".ssh"
SSH_CONFIG = SSH_DIR / "config"
DRIVE_KEY = pathlib.Path.home() / ".agentweave" / "drive" / "pr-host" / ALIAS
BEGIN, END = f"# >>> {ALIAS} (pr_host_drive.py; removed at its end)", f"# <<< {ALIAS}"
HAIKU = "claude-haiku-5-5"
BUILDER, CHECKER = "Builder", "Checker"
MAIN = "main"
FILE = "drive-log.txt"
CHECK = "drive-check"
WORKFLOW = f"""name: drive
on:
  push:
  pull_request:
jobs:
  {CHECK}:
    runs-on: ubuntu-latest
    steps:
      - run: echo the pr host drive check passes
"""
GIVE_UP = 30 * 60
SAMPLE_EVERY = 30
HOLD = 60
TURN_WAIT = 10 * 60
DONE = ("completed", "under_review")
results = []
PORT = 8020
HUB = f"http://127.0.0.1:{PORT}"


class Stop(Exception):
    """A failed check the rest of the drive depends on."""


class CannotRun(Exception):
    """A precondition of the criterion this machine does not meet: report_cannot_satisfy."""


def check(name, ok, detail="", fatal=False):
    results.append((name, bool(ok)))
    print(("PASS " if ok else "FAIL ") + name + (f" -- {detail}" if detail else ""), flush=True)
    if not ok and fatal:
        raise Stop(name)
    return bool(ok)


def api(method, path, body=None, timeout=240, key=None):
    data = json.dumps(body).encode() if body is not None else None
    request = urllib.request.Request(
        HUB + "/api/v1" + path, data,
        {"Authorization": "Bearer " + (key or KEY), "Content-Type": "application/json"},
        method=method)
    try:
        with urllib.request.urlopen(request, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode()[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, TimeoutError, ConnectionError) as exc:
        return 0, str(exc)


def run(cwd, *args, check_rc=True, env=None):
    out = subprocess.run(list(args), cwd=cwd, capture_output=True, text=True, encoding="utf-8",
                         env=env)
    if check_rc and out.returncode:
        raise RuntimeError(f"{' '.join(args)} -> {out.returncode}: {out.stderr.strip()}")
    return out.stdout.strip()


def git(root, *args, check_rc=True):
    return run(root, "git", "-c", "user.email=d@example.invalid", "-c", "user.name=drive", *args,
               check_rc=check_rc)


def gh_json(*args):
    return json.loads(run(None, "gh", *args) or "null")


def poll(fn, secs, every=2.0):
    end = time.time() + secs
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:  # noqa: BLE001 -- not there yet
            pass
        time.sleep(every)
    return None


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{DB.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        return con.execute(sql, args).fetchall()
    finally:
        con.close()


def rw(sql, args=()):
    con = sqlite3.connect(DB.as_posix(), timeout=30)
    try:
        con.execute(sql, args)
        con.commit()
    finally:
        con.close()


def stamp(t=None):
    return time.strftime("%H:%M:%S", time.localtime(t or time.time()))


# --- preconditions -------------------------------------------------------------------------------


def gh_signed_in():
    out = subprocess.run(["gh", "auth", "status", "--hostname", "github.com"],
                         capture_output=True, text=True, encoding="utf-8")
    if out.returncode:
        raise CannotRun(f"gh is not signed in to github.com: {(out.stderr or out.stdout).strip()}")
    return run(None, "gh", "api", "user", "-q", ".login")


def ensure_scratch(owner):
    """The scratch repository, created with its workflow when absent. Answers `owner/name`."""
    name = f"{owner}/{SCRATCH}"
    there = subprocess.run(["gh", "repo", "view", name, "--json", "name"], capture_output=True,
                           text=True, encoding="utf-8")
    if there.returncode == 0:
        print(f"scratch repository: https://github.com/{name} (exists)", flush=True)
        ensure_workflow(name)
        return name
    seed = PROFILE / "seed"
    seed.mkdir(parents=True)
    git(seed, "init", "-q", "-b", MAIN)
    (seed / "README.md").write_text(
        "Scratch repository of AgentWeave's pull-request host drive "
        "(scripts/drive/pr_host_drive.py). Safe to delete.\n", encoding="utf-8")
    (seed / FILE).write_text("drive log\n", encoding="utf-8")
    workflow = seed / ".github" / "workflows" / "drive.yml"
    workflow.parent.mkdir(parents=True)
    workflow.write_text(WORKFLOW, encoding="utf-8")
    git(seed, "add", "README.md", FILE, ".github/workflows/drive.yml")
    git(seed, "commit", "-q", "-m", "drive: scratch repository")
    made = subprocess.run(["gh", "repo", "create", name, "--private", "--source", str(seed),
                           "--push", "--description", "AgentWeave pr_host_drive scratch; safe to "
                           "delete"], capture_output=True, text=True, encoding="utf-8")
    if made.returncode:
        raise CannotRun(f"the scratch repository {name} cannot be created: {made.stderr.strip()}")
    print(f"scratch repository: https://github.com/{name} (created)", flush=True)
    return name


def ensure_workflow(name):
    """A kept scratch repository's workflow on main, rewritten when it is not WORKFLOW (its first
    version quoted an apostrophe that made `drive-check` fail in bash)."""
    path = f"repos/{name}/contents/.github/workflows/drive.yml"
    found = subprocess.run(["gh", "api", path, "-q", ".sha + \" \" + .content"],
                           capture_output=True, text=True, encoding="utf-8")
    sha, _, content = found.stdout.strip().partition(" ")
    if found.returncode == 0 and base64.b64decode(content).decode("utf-8") == WORKFLOW:
        return
    body = {"message": "drive: the scratch workflow", "branch": MAIN,
            "content": base64.b64encode(WORKFLOW.encode("utf-8")).decode("ascii")}
    if found.returncode == 0:
        body["sha"] = sha
    put = subprocess.run(["gh", "api", "-X", "PUT", path, "--input", "-"], input=json.dumps(body),
                         capture_output=True, text=True, encoding="utf-8")
    if put.returncode:
        raise CannotRun(f"the scratch workflow on {name} cannot be updated: {put.stderr.strip()}")
    print(f"scratch workflow on {name} updated", flush=True)


def ensure_deploy_key(name):
    """The drive's own ssh key, registered as a write deploy key on the scratch repository only."""
    if not DRIVE_KEY.exists():
        DRIVE_KEY.parent.mkdir(parents=True, exist_ok=True)
        run(None, "ssh-keygen", "-q", "-t", "ed25519", "-N", "", "-C", f"{ALIAS} drive",
            "-f", str(DRIVE_KEY))
    public = DRIVE_KEY.with_suffix(".pub").read_text(encoding="utf-8").split()[1]
    keys = gh_json("api", f"repos/{name}/keys") or []
    if any(public in (k.get("key") or "") for k in keys):
        return
    added = subprocess.run(["gh", "repo", "deploy-key", "add", str(DRIVE_KEY.with_suffix(".pub")),
                            "--repo", name, "--allow-write", "--title", f"{ALIAS} drive"],
                           capture_output=True, text=True, encoding="utf-8")
    if added.returncode:
        raise CannotRun(f"the drive's deploy key cannot be added to {name}: "
                        f"{added.stderr.strip()}")
    print(f"deploy key {DRIVE_KEY}.pub added to {name}", flush=True)


def add_host_block():
    SSH_DIR.mkdir(exist_ok=True)
    text = SSH_CONFIG.read_text(encoding="utf-8") if SSH_CONFIG.exists() else ""
    text = _without_block(text)
    block = (f"{BEGIN}\nHost {ALIAS}\n    HostName github.com\n    User git\n"
             f"    IdentityFile {DRIVE_KEY.as_posix()}\n    IdentitiesOnly yes\n"
             f"    StrictHostKeyChecking accept-new\n{END}\n")
    # First in the file: ssh takes the first value it reads for each option.
    SSH_CONFIG.write_text(block + text, encoding="utf-8")


def remove_host_block():
    if not SSH_CONFIG.exists():
        return
    text = SSH_CONFIG.read_text(encoding="utf-8")
    kept = _without_block(text)
    if kept != text:
        SSH_CONFIG.write_text(kept, encoding="utf-8")
    print(f"removed the {ALIAS} Host block from {SSH_CONFIG}: "
          f"{BEGIN not in SSH_CONFIG.read_text(encoding='utf-8')}", flush=True)


def _without_block(text):
    return re.sub(re.escape(BEGIN) + r".*?" + re.escape(END) + r"\n?", "", text, flags=re.S)


def ssh_alias_works():
    resolved = run(None, "ssh", "-G", ALIAS)
    hostname = next((line.split()[1] for line in resolved.splitlines()
                     if line.startswith("hostname ")), None)
    if hostname != "github.com":
        raise CannotRun(f"ssh -G {ALIAS} resolves to {hostname!r}, not github.com")
    out = subprocess.run(["ssh", "-o", "BatchMode=yes", "-T", f"git@{ALIAS}"],
                         capture_output=True, text=True, encoding="utf-8", timeout=60)
    said = (out.stderr or "") + (out.stdout or "")
    if "successfully authenticated" not in said:
        raise CannotRun(f"the deploy key does not authenticate through {ALIAS}: {said.strip()}")


def port_answers():
    with socket.socket() as sock:
        sock.settimeout(2)
        return sock.connect_ex(("127.0.0.1", PORT)) == 0


def start_hub():
    if port_answers():
        raise CannotRun(f":{PORT} already answers; the drive needs a Hub of its own there")
    PROFILE.mkdir(parents=True, exist_ok=True)
    # The drive may run inside an agent turn on another Hub: its HUB_URL, credential and
    # tool-server bin must not reach this Hub's agents.
    env = {k: v for k, v in os.environ.items() if k != "HUB_URL" and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(
        p for p in env.get("PATH", "").split(os.pathsep) if "tool-server" not in p.replace("\\", "/"))
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{DB.as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = KEY
    log_path = PROFILE / "hub.log"
    log = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hub.main:app", "--port", str(PORT), "--host",
         "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0))
    if not poll(lambda: api("GET", "/projects", timeout=5)[0] == 200, 180, 2):
        stop_hub(proc)
        raise CannotRun(f":{PORT} did not answer; see {log_path}")
    opened = re.search(r"Hub database: opening (.+?) \(existed before",
                       log_path.read_text(encoding="utf-8", errors="replace"))
    named = opened and pathlib.Path(opened.group(1)).resolve() == DB.resolve()
    if not named:
        stop_hub(proc)
        raise CannotRun(f"the :{PORT} startup log does not name the drive's database {DB}: "
                        f"{opened.group(1) if opened else 'no database line'}")
    print(f"started a Hub on :{PORT} from {REPO / 'hub'} on {DB}", flush=True)
    return proc


def stop_hub(proc):
    if sys.platform == "win32":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


# --- the scratch project -------------------------------------------------------------------------


def testbed():
    """The main checkout's testbed/: this file may be running from a task checkout."""
    common = run(REPO, "git", "rev-parse", "--path-format=absolute", "--git-common-dir")
    return pathlib.Path(common).parent / "testbed" / "pr-host-drive" / STAMP


def clone(name):
    root = testbed()
    root.parent.mkdir(parents=True, exist_ok=True)
    url = f"git@{ALIAS}:{name}.git"
    run(None, "git", "clone", "-q", url, str(root))
    check("setup: the project's origin is the ssh alias",
          run(root, "git", "remote", "get-url", "origin") == url, url, fatal=True)
    return root


def payload(title):
    return {
        "schema_version": 1, "kind": "change-spec", "title": title,
        "summary": "One line appended to the drive log.",
        "problem": "Drive a pull-request build through an ssh-alias GitHub remote.",
        "scope": {"in_scope": [FILE], "non_goals": ["Anything else"]},
        "requirements": [{"key": "logged", "modal": "MUST",
                          "statement": f"The scratch repository's {FILE} MUST end with the line "
                                       f"`drive {STAMP}`."}],
        "acceptance_criteria": [{"key": "has-line", "requirement": "logged",
                                 "given": "the repository", "when": f"{FILE} is read",
                                 "then": f"its last line is `drive {STAMP}`",
                                 "how_to_check": f"tail -1 {FILE}", "checked_by": "agent"}],
        "tasks": [{"key": "t1", "title": f"Append `drive {STAMP}` to {FILE}",
                   "requirements": ["logged"], "files": [FILE],
                   "description": (f"Append the single line `drive {STAMP}` to the end of {FILE}"
                                   " at the repository root. Change nothing else. Record "
                                   "evidence for the requirement with record_evidence, then "
                                   "complete the task.")}],
        "delivery": {"mode": "flow", "agent": BUILDER, "builders": [BUILDER], "level": "reviewed",
                     "stop_when_queue_empties": True, "cron": "0 0 1 1 *",
                     "reasons": {"mode": "One task.", "agent": "Default."}},
    }


def _now():
    return datetime.datetime.now(datetime.timezone.utc).strftime("%Y-%m-%d %H:%M:%S.%f")


def hold(pid, agent, with_token=False):
    """A running run of *agent*, so the flow hands it nothing and the operator approves."""
    run_id = "run-prhost-" + secrets.token_hex(4)
    token = "aw_run_" + secrets.token_urlsafe(24)
    rw("insert into runs (id, project_id, agent, status, started_at, initiator, turn_depth, "
       "capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
       (run_id, pid, agent, _now(), hashlib.sha256(token.encode("utf-8")).hexdigest()))
    return (run_id, token) if with_token else run_id


def release(run_id):
    rw("update runs set status='completed', ended_at=? where id=?", (_now(), run_id))


def settings(base):
    code, out = api("GET", f"{base}/settings")
    return out if code == 200 and isinstance(out, dict) else {}


# --- the sampler ---------------------------------------------------------------------------------


class Sampler(threading.Thread):
    """Every 30 s: the build's read route (its `pull_request`) and `gh pr view` of its PR, and the
    project's settings, under the stage the drive is in. Writes samples.jsonl."""

    def __init__(self, ctx):
        super().__init__(daemon=True)
        self.ctx, self.halt = ctx, threading.Event()
        self.stage, self.stages = None, []
        self.log = open(PROFILE / "samples.jsonl", "w", encoding="utf-8")  # noqa: SIM115

    def enter(self, stage):
        now = time.time()
        if self.stages:
            self.stages[-1][2] = now
        self.stages.append([stage, now, now])
        self.stage = stage
        print(f"[{stamp(now)}] stage: {stage}", flush=True)
        self.sample()

    def run(self):
        while not self.halt.wait(SAMPLE_EVERY):
            self.sample()

    def sample(self):
        row = {"t": time.time(), "stage": self.stage}
        try:
            base = self.ctx.get("base")
            if base:
                current = settings(base)
                row["settings"] = {k: current.get(k) for k in ("pr_host", "pr_landing")}
            build = self.ctx.get("build")
            if build is not None:
                pr = build.pr()
                row["pull_request"] = {k: pr.get(k) for k in ("number", "state", "url", "error",
                                                              "ci", "host")}
                if pr.get("url"):
                    row["gh"] = gh_json("pr", "view", pr["url"], "--json", "state,isDraft")
        except Exception as exc:  # noqa: BLE001 -- a missed sample is logged, not fatal
            row["error"] = str(exc)
        self.log.write(json.dumps(row) + "\n")
        self.log.flush()
        if self.stages:
            self.stages[-1][2] = row["t"]
        print(f"  [sample {stamp(row['t'])}] {json.dumps({k: v for k, v in row.items() if k != 't'})[:400]}",
              flush=True)

    def close(self):
        self.halt.set()
        self.join(5)
        if self.stages:
            self.stages[-1][2] = time.time()
        self.log.close()


def held(sampler, secs, deadline, still=None):
    """Stay in the current stage at least *secs*, failing if *still* stops holding."""
    end = time.time() + secs
    while time.time() < end:
        if time.time() > deadline:
            check(f"{sampler.stage}: within 30 minutes", False, "gave up", fatal=True)
        if still is not None and not still():
            return False
        time.sleep(5)
    return True


# --- the build -----------------------------------------------------------------------------------


class Build:
    def __init__(self, ctx):
        self.ctx, base = ctx, ctx["base"]
        self.title = f"PR host drive {STAMP}"
        self.doc = f"spec/changes/pr-host-drive-{STAMP}/spec.json"
        quoted = urllib.parse.quote(self.doc)
        code, out = api("POST", f"{base}/project/documents",
                        {"title": self.title, "kind": "change-spec", "path": self.doc})
        check("setup: document created", code == 201, f"{code} {out}", fatal=True)
        code, out = api("PUT", f"{base}/project/documents/{self.doc}/content",
                        {"document": payload(self.title)})
        check("setup: document saves", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        # Approval is refused until every criterion has a current confirmation; the Checker
        # records it through a run of its own, released before the build starts.
        run_id, token = hold(ctx["pid"], CHECKER, with_token=True)
        code, out = api("POST", "/agent-actions/spec/documents/confirm-criteria",
                        {"path": self.doc, "confirmations": [{"criterion": "has-line",
                                                              "kind": "new"}]}, key=token)
        release(run_id)
        check("setup: the criterion is confirmed", code == 200, f"{code} {str(out)[:400]}",
              fatal=True)
        _, read = api("GET", f"{base}/project/spec?path={quoted}")
        version = read.get("content_version") if isinstance(read, dict) else None
        code, out = api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                        {"reason": "drive", "approve_anyway": True, "content_version": version})
        check("setup: document approved", code == 200, f"{code} {str(out)[:400]}", fatal=True)
        ctx["hold"] = hold(ctx["pid"], CHECKER)
        code, out = api("POST", f"{base}/project/documents/build?path={quoted}",
                        {"driver": "flow", "level": "reviewed", "builder": BUILDER,
                         "checker": CHECKER, "landing": "pull_request"})
        check("the build starts with landing 'pull request'", code == 200,
              f"{code} {str(out)[:600]}", fatal=True)
        self.build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
        (doc_id,) = ro("select id from spec_documents where project_id=? and path=?",
                       (ctx["pid"], self.doc))[0]
        ((self.task_id, loop_id),) = ro(
            "select id, loop_id from tasks where spec_document_id=?", (doc_id,))
        self.job_id = ro("select job_id from loops where id=?", (loop_id,))[0][0]
        print(f"build {self.build_id}, task {self.task_id}, job {self.job_id}", flush=True)

    def view(self):
        quoted = urllib.parse.quote(self.doc)
        _, read = api("GET", f"{self.ctx['base']}/project/spec?path={quoted}", timeout=60)
        rows = ((read or {}).get("builds") or []) if isinstance(read, dict) else []
        return next((b for b in rows if b.get("id") == self.build_id), {})

    def pr(self):
        return (self.view() or {}).get("pull_request") or {}

    def status(self):
        rows = ro("select status from tasks where id=?", (self.task_id,))
        return rows[0][0] if rows else None

    def live_runs(self):
        return ro("select id from runs where project_id=? and status in ('running', 'pending') "
                  "and id not like 'run-prhost-%'", (self.ctx["pid"],))

    def work(self, deadline):
        """Fire the flow until Builder's real Haiku turn finishes the task."""
        end = min(deadline, time.time() + TURN_WAIT)
        fired = 0
        while time.time() < end and self.status() not in DONE:
            if not self.live_runs():
                code, out = api("POST", f"{self.ctx['base']}/jobs/{self.job_id}/run")
                fired += 1
                print(f"  fired {self.job_id}: {code} {str(out)[:160]}", flush=True)
            time.sleep(20)
        check("a real Haiku turn of Builder's finishes the task", self.status() in DONE,
              f"{self.status()} after {fired} firing(s)", fatal=True)
        poll(lambda: not self.live_runs(), 180)

    def approve(self):
        base = self.ctx["base"]
        code, rows = api("GET", f"{base}/project/spec/evidence?review_state=awaiting")
        rows = rows.get("evidence", []) if isinstance(rows, dict) else rows or []
        for row in rows:
            decided, out = api("POST", f"{base}/project/spec/evidence/{row['id']}/decision",
                               {"decision": "accepted", "reason": "the drive's operator"})
            print(f"  evidence {row['id']} accepted: {decided} "
                  f"{'' if decided == 200 else str(out)[:200]}", flush=True)
        code, out = api("POST", f"{base}/tasks/{self.task_id}/land")
        check("the operator approves the task", code == 200 and self.status() == "approved",
              f"{code} {self.status()} {'' if code == 200 else str(out)[:400]}", fatal=True)

    def landing(self):
        _, out = api("GET", f"{self.ctx['base']}/tasks/{self.task_id}/checks")
        return (out or {}).get("landing") or {} if isinstance(out, dict) else {}

    def check_now(self):
        return api("POST", f"{self.ctx['base']}/project/builds/{self.build_id}/pull-request/check"
                           "?wait=true", {}, timeout=300)


# --- the drive -----------------------------------------------------------------------------------


def refused_on_auto(ctx, sampler, deadline):
    base = ctx["base"]
    sampler.enter("refused-on-auto")
    current = settings(base)
    has_setting = check("the project's settings carry pr_host, reading 'auto'",
                        current.get("pr_host") == "auto",
                        f"pr_host = {current.get('pr_host', '<absent>')!r}")
    code, out = api("PUT", f"{base}/settings", {"pr_landing": True})
    detail = out.get("detail") if isinstance(out, dict) else None
    detail = detail if isinstance(detail, dict) else {}
    message = str(detail.get("message") or "")
    refused = check(
        "on 'auto', turning PR landing on is refused with no_host_remote naming GitHub and gh",
        code == 400 and detail.get("code") == "no_host_remote" and detail.get("host") == "github"
        and detail.get("cli") == "gh" and "GitHub" in message and "`gh`" in message,
        f"{code} code={detail.get('code')!r} host={detail.get('host')!r} "
        f"cli={detail.get('cli')!r} message={message[:300]!r}")
    if not (has_setting and refused):
        raise Stop("refused-on-auto")
    still_off = held(sampler, HOLD, deadline, lambda: settings(base).get("pr_landing") is False)
    check("PR landing stays off on 'auto' for the stage", still_off, fatal=True)


def drive(ctx):
    owner = gh_signed_in()
    name = ensure_scratch(owner)
    ensure_deploy_key(name)
    add_host_block()
    ctx["host_block"] = True
    ssh_alias_works()
    ctx["hub"] = start_hub()

    root = clone(name)
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"pr-host-{STAMP}"})
    check("setup: the scratch project opens", code in (200, 201), f"{code} {project}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    ctx.update(pid=pid, base=base, root=root)
    print(f"project {pid} at {root}", flush=True)
    api("PATCH", base, {"main_branch": MAIN})
    code, out = api("PUT", f"{base}/settings", {"allow_agent_jobs": True})
    check("setup: agent jobs allowed", code == 200, f"{code} {str(out)[:300]}", fatal=True)
    code, haiku = api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude",
                                                   "model": HAIKU})
    check("setup: a Haiku runner", code in (200, 201), f"{code} {haiku}", fatal=True)
    for agent in (BUILDER, CHECKER):
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": haiku["id"]})
        check(f"setup: agent {agent}", code in (200, 201), f"{code} {out}", fatal=True)

    sampler = Sampler(ctx)
    ctx["sampler"] = sampler
    sampler.start()
    ctx["reached"] = True
    deadline = time.time() + GIVE_UP

    # 1. auto: refused, naming the host and its CLI.
    refused_on_auto(ctx, sampler, deadline)

    # 2. host github.
    sampler.enter("host-github")
    code, out = api("PUT", f"{base}/settings", {"pr_host": "github"})
    check("the host is set to github", code == 200 and settings(base).get("pr_host") == "github",
          f"{code} {str(out)[:300]}", fatal=True)

    # 3. PR landing on.
    sampler.enter("pr-landing-on")
    code, out = api("PUT", f"{base}/settings", {"pr_landing": True})
    check("on 'github', PR landing turns on", code == 200 and settings(base).get("pr_landing"),
          f"{code} {str(out)[:400]}", fatal=True)
    # Only with PR landing on can the PR's CI be the full check.
    code, out = api("PUT", f"{base}/settings",
                    {"pr_ci_full_check": True, "pr_ci_check_names": [CHECK],
                     "pr_ci_interval_minutes": 1, "pr_ci_cutoff_minutes": 25})
    check(f"CI counts {CHECK}, asked every minute", code == 200, f"{code} {str(out)[:300]}",
          fatal=True)
    held(sampler, HOLD, deadline)

    # 4. The build, its task done by a real turn and approved; a draft PR opens.
    build = Build(ctx)
    ctx["build"] = build
    build.work(deadline)
    build.approve()
    sampler.enter("draft-pr")
    url = poll(lambda: build.pr().get("url"), max(0, deadline - time.time()), 10)
    check("a pull request opens for the build", bool(url), str(build.pr()), fatal=True)
    ctx["pr_url"] = url
    seen = gh_json("pr", "view", url, "--json", "isDraft,state,baseRefName,headRefName")
    check(f"it is a draft on {name} against main",
          seen.get("isDraft") is True and seen.get("state") == "OPEN"
          and seen.get("baseRefName") == MAIN and f"github.com/{name}/pull/" in url,
          f"{url} {seen}", fatal=True)

    # 5. CI read.
    sampler.enter("ci-read")
    names = poll(lambda: [c.get("name") for c in ((build.pr().get("ci") or {}).get("checks")
                                                  or [])], max(0, deadline - time.time()), 10)
    check(f"the Hub shows the PR's CI, counting {CHECK}", names and CHECK in names,
          str(build.pr().get("ci")), fatal=True)
    held(sampler, HOLD, deadline)

    # 6. Ready, then merged by the drive.
    ready = poll(lambda: build.pr().get("state") == "ready"
                 and gh_json("pr", "view", url, "--json", "isDraft")["isDraft"] is False,
                 max(0, deadline - time.time()), 10)
    check("the Hub readies the PR once CI passed", ready, str(build.pr()), fatal=True)
    sampler.enter("ready")
    held(sampler, HOLD, deadline)
    run(ctx["root"], "gh", "pr", "merge", url, "--merge")
    merged = gh_json("pr", "view", url, "--json", "state,mergeCommit")
    sha = (merged.get("mergeCommit") or {}).get("oid", "")
    check("the drive merged the PR with gh pr merge", merged.get("state") == "MERGED" and sha,
          str(merged), fatal=True)

    # 7. Landed, and the local main follows.
    sampler.enter("landed")
    if not poll(lambda: build.pr().get("state") == "merged", 120, 5):
        code, out = build.check_now()
        print(f"  'check now': {code} {str(out)[:200]}", flush=True)
    landing = poll(lambda: build.landing() if build.landing().get("state") == "landed" else None,
                   max(0, deadline - time.time()), 10) or build.landing()
    check("the task reads landed naming the merge commit",
          landing.get("state") == "landed" and landing.get("landed_sha") == sha,
          f"{landing.get('state')} {landing.get('landed_sha')} {landing.get('reason')!r}; "
          f"merge commit {sha}")
    follows = poll(lambda: run(ctx["root"], "git", "rev-parse", MAIN) == sha, 120, 5)
    check("the local main follows to the merge commit", follows,
          f"local {run(ctx['root'], 'git', 'rev-parse', MAIN)} merge {sha}")
    held(sampler, HOLD, deadline)


def report(ctx):
    sampler = ctx.get("sampler")
    if sampler is None:
        return
    sampler.close()
    print("\nstages (from the 30 s samples):")
    for stage, start, end in sampler.stages:
        print(f"  {stage}: {stamp(start)} -> {stamp(end)} ({end - start:.0f} s)")
    if ctx.get("pr_url"):
        print(f"pull request: {ctx['pr_url']}")


def tidy(ctx):
    build, base = ctx.get("build"), ctx.get("base")
    if ctx.get("hold"):
        release(ctx["hold"])
    if build is not None and base:
        code, _ = api("POST", f"{base}/project/builds/{build.build_id}/stop")
        print(f"stopped build {build.build_id}: {code}")


def main():
    global PORT, HUB
    parser = argparse.ArgumentParser(description=__doc__.splitlines()[0])
    parser.add_argument("--port", type=int, default=8020)
    port = parser.parse_args().port
    if port in (8000, 8010):
        sys.exit(f":{port} is not the drive's: :8000 is the operator's Hub and :8010 another spec's")
    PORT, HUB = port, f"http://127.0.0.1:{port}"
    if not shutil.which("gh"):
        print(f"check {CRITERION}: reached=no failed_at_assertion=no -- cannot run: gh is not "
              "installed")
        sys.exit(2)
    PROFILE.mkdir(parents=True, exist_ok=True)
    ctx = {}
    stopped_at = cannot = None
    try:
        drive(ctx)
    except Stop as exc:
        stopped_at = str(exc)
    except CannotRun as exc:
        cannot = str(exc)
        print(f"CANNOT RUN {exc}", flush=True)
    finally:
        try:
            report(ctx)
            tidy(ctx)
        finally:
            if ctx.get("hub") is not None:
                stop_hub(ctx["hub"])
            if ctx.get("host_block"):
                remove_host_block()
    bad = [name for name, ok in results if not ok]
    print(f"\n{len(results) - len(bad)} passed, {len(bad)} failed  (artefacts: {PROFILE})")
    reached = "yes" if ctx.get("reached") else "no"
    failed = "yes" if bad and ctx.get("reached") else "no"
    if cannot:
        detail = f"cannot run: {cannot}"
    elif bad:
        detail = f"first failure: {bad[0]}"
    else:
        detail = "every stage passed"
    if stopped_at and not ctx.get("reached"):
        detail = f"stopped before the first stage: {stopped_at}"
    print(f"check {CRITERION}: reached={reached} failed_at_assertion={failed} -- {detail}")
    sys.exit(2 if cannot else 1 if bad or stopped_at else 0)


if __name__ == "__main__":
    main()


# Observed on 3486140 (before the build), 2026-12-01, on :8020 (artefacts
# drive8020/pr-host-20261201-191657): every precondition held; stage refused-on-auto failed at its
# own assertions -- settings carry no pr_host, and PR landing on 'auto' is refused 400
# `no_github_remote` with no host or cli in the detail. 6 passed, 2 failed.
