"""Acceptance drive for "Spec turns get the vault entries their document needs"
(spec/changes/spec-turns-get-the-vault-entries-their-document-needs, FR-1, criterion
acceptance-drive-spec-turn-cites-a-fact). Written failing first (STGVE-1): on master the
requirements step's duty carries no search instruction and the per-document funnel query does not
exist, so the drive fails at `duty-line` and `funnel-row`, their own assertions, after setup passed.

Which Hub (the criterion's runs_on). It never waits for somebody else to start one, never uses
:8000 and stops any Hub it started:
  1. GET http://127.0.0.1:8010/health answers (the criterion says /api/v1/health, which is a 404) and its `branch` is this checkout's: drive it;
  2. nothing answers on :8010: start the trial Hub from this checkout's hub/ in the background
     (py -3.11 -m uvicorn hub.main:app --port 8010 --host 127.0.0.1, DATABASE_URL naming the trial
     profile, `.claude/reference/hubs.md`), poll health for up to 3 minutes;
  3. :8010 answers but runs another checkout: leave it alone and start one from this checkout on a
     free port with a fresh scratch database and key.
A Hub it started that exits or does not answer in 3 minutes ends the drive with exit 3 and a line
`CANNOT SATISFY: ... <startup log>`: the agent running it then calls `report_cannot_satisfy`.

Then, in a throwaway project: a rules source about empty states and error copy is added to the vault
and distilled (when the Hub's distillation job yields no fact for it within DISTIL_WAIT seconds, the
same facts are written through this checkout's own `hub.vault.add_fact`, and the drive says so); a
change document 'Empty lists say what to do next' is created, sized small and moved to
requirements-and-acceptance; agent `Author` is bound to Haiku; one composer message (a trigger
carrying the document, as the spec workspace sends it) asks for the requirements; the turn is waited
for up to TURN_CAP seconds. Each clause of the criterion's `then` is then judged on its own and
printed in the `drive_baseline` shape:

  check <key>: reached=yes failed_at_assertion=<yes|no> -- <detail>

  duty-line         the run's assembled context carries the search instruction, naming the title
  facts-first       a vault_searches row for the run whose shown_ids begin with facts (fct-), all
                    before any src- (a turn that never searched fails here and says so)
  passage-pointers  the fact hits of the search's answer carry citations: source, line_start and
                    offset (FR-5)
  fact-used         one of those pointer-carrying fact hits, or the source it points at, was read
                    after the search (vault_reads) or cited by a saved requirement that exists
  funnel-row        the data note's per-document query, run as quoted, answers this document with
                    at least 1 search and 1 cited fact

Printed beside them as `observation <key>:` lines, never checks: whether the author searched, what
it read after searching, and whether it saved requirements and which facts they cite.

Exit 0 all pass, 1 any failed (or setup stopped), 3 no Hub could be had.
`--keep` leaves the throwaway project and its scratch directory for inspection.

    py -3.11 scripts/drive/spec_turn_vault_search_drive.py          # about 3-12 min
    py -3.11 scripts/drive/spec_turn_vault_search_drive.py --keep   # leave the throwaway project
"""

from __future__ import annotations

import argparse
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
import tempfile
import time
import urllib.error
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
STAMP = time.strftime("%Y%m%d-%H%M%S")
SCRATCH = pathlib.Path(tempfile.gettempdir()) / "aw-spec-turn-vault-search" / STAMP
HAIKU = "claude-haiku-5-5"
AGENT = "Author"
TITLE = "Empty lists say what to do next"
TRIAL_PORT = 8010
HEALTH_WAIT = 180
DISTIL_WAIT = 90
TURN_CAP = 600
SAMPLE = 2
NOTE_ID = "src-27723331ae1d"  # the data note that quotes the funnel queries
LIVE = ("queued", "starting", "started", "running")
KEYS = (
    "duty-line",
    "facts-first",
    "passage-pointers",
    "fact-used",
    "funnel-row",
)

RULES_LINES = [
    "# Rules for empty states and error copy",
    "",
    "An empty list always tells the user what to do next, with one button that does it.",
    "An empty state never shows only the word empty or a blank panel.",
    "Error copy names what failed and what the user can do about it, in plain words.",
    "Error copy never blames the user and never shows a raw status code on its own.",
    "A search with no results suggests a broader query before it offers anything else.",
    "Every empty state and error message is written once and reused across screens.",
]
FACTS = [
    ("An empty list always says what to do next and offers one button that does it.", 3),
    ("Error copy names what failed and what the user can do about it.", 5),
    ("An empty state is never a blank panel or the bare word empty.", 4),
]

checks: dict[str, tuple[bool, str]] = {}
state: dict = {}


class Stop(Exception):  # noqa: N818 -- the drive's own stop signal
    """Something the rest of the drive depends on failed."""


class CannotSatisfy(Exception):  # noqa: N818
    """No Hub could be had, or no `claude` to run Haiku."""


def say(text: str) -> None:
    print("  " + text, flush=True)


def record(key: str, ok: bool, detail: str) -> None:
    checks[key] = (not ok, detail)
    print(f"{'PASS' if ok else 'FAIL'} {key} -- {detail}", flush=True)


# --------------------------------------------------------------------------- the Hub


class Hub:
    def __init__(self, port: int, key: str = "") -> None:
        if port == 8000:
            raise SystemExit(":8000 is the operator's real instance. Never drive it.")
        self.port, self.key = port, key
        self.url = f"http://127.0.0.1:{port}"

    def request(self, method, path, body=None, timeout=120, prefix="/api/v1"):
        data = json.dumps(body).encode() if body is not None else None
        req = urllib.request.Request(self.url + prefix + path, data, method=method)
        req.add_header("Authorization", "Bearer " + self.key)
        req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, timeout=timeout) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (urllib.error.URLError, OSError) as exc:
            return 0, str(exc)
        try:
            return status, json.loads(raw or b"null")
        except ValueError:
            return status, raw.decode("utf-8", "replace")

    def call(self, method, path, body=None):
        code, out = self.request(method, path, body)
        if code >= 300 or code == 0:
            raise Stop(f"{method} {path} -> {code}: {json.dumps(out)[:600]}")
        return out

    def health(self):
        code, out = self.request("GET", "/health", timeout=5, prefix="")
        if code == 200 and isinstance(out, dict):
            return out
        return None


def branch_here() -> str:
    done = subprocess.run(
        ["git", "rev-parse", "--abbrev-ref", "HEAD"], cwd=REPO, capture_output=True, text=True
    )
    return done.stdout.strip()


def free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


def clean_env() -> dict:
    drop = ("HUB_URL", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT")
    return {
        k: v
        for k, v in os.environ.items()
        if k not in drop and not k.startswith("AW_") and not k.startswith("CLAUDE_CODE_")
    }


def start_hub(port: int, database: pathlib.Path, key: str | None) -> subprocess.Popen:
    env = clean_env()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{database.as_posix()}"
    if key:
        env["AW_BOOTSTRAP_API_KEY"] = key
    SCRATCH.mkdir(parents=True, exist_ok=True)
    log_path = SCRATCH / f"hub-{port}.log"
    log = open(log_path, "w", encoding="utf-8")  # noqa: SIM115 -- the child's output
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
        stdout=log,
        stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    state["log"] = log_path
    probe = Hub(port)
    deadline = time.time() + HEALTH_WAIT
    while time.time() < deadline:
        if proc.poll() is not None:
            stop_hub(proc)
            raise CannotSatisfy(
                f"the Hub I started on :{port} exited ({proc.returncode}). Startup log:\n"
                + log_path.read_text(encoding="utf-8", errors="replace")[-2500:]
            )
        if probe.health():
            return proc
        time.sleep(2)
    stop_hub(proc)
    raise CannotSatisfy(
        f"the Hub I started on :{port} did not answer health within {HEALTH_WAIT} s. Startup log:\n"
        + log_path.read_text(encoding="utf-8", errors="replace")[-2500:]
    )


def stop_hub(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


def key_of(hub: Hub, profile_key: pathlib.Path | None) -> str:
    if profile_key and profile_key.exists():
        return profile_key.read_text(encoding="utf-8").strip()
    code, out = hub.request("GET", "/setup/token", timeout=10)
    if code != 200 or not isinstance(out, dict):
        raise CannotSatisfy(f":{hub.port} gave no key: {code} {str(out)[:200]}")
    return out["api_key"]


def acquire_hub() -> tuple[Hub, subprocess.Popen | None, pathlib.Path]:
    """The Hub to drive, the process if the drive started it, and its database."""
    if shutil.which("claude") is None:
        raise CannotSatisfy("no `claude` executable on PATH, so no Haiku turn can run")
    trial = Hub(TRIAL_PORT)
    health = trial.health()
    if health is None:
        say(f"nothing answers on :{TRIAL_PORT}: starting the trial Hub from {REPO / 'hub'}")
        database = TRIAL / "agentweave.db"
        proc = start_hub(TRIAL_PORT, database, None)
        trial.key = key_of(trial, TRIAL / "bootstrap-key.txt")
        return trial, proc, database
    here = branch_here()
    if health.get("branch") == here:
        say(f":{TRIAL_PORT} runs this checkout ({here}); driving it")
        trial.key = key_of(trial, TRIAL / "bootstrap-key.txt")
        return trial, None, TRIAL / "agentweave.db"
    say(
        f":{TRIAL_PORT} runs another checkout ({health.get('branch')!r}, not {here!r}); "
        "starting this one on a free port with a scratch database"
    )
    port, key = free_port(), "aw_live_" + secrets.token_hex(16)
    database = SCRATCH / "hub.db"
    proc = start_hub(port, database, key)
    return Hub(port, key), proc, database


# --------------------------------------------------------------------------- the project


def git(root: pathlib.Path, *args: str) -> None:
    subprocess.run(
        ["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
        cwd=root,
        check=True,
        capture_output=True,
    )


class Project:
    def __init__(self, hub: Hub, database: pathlib.Path):
        self.hub, self.database = hub, database
        root = SCRATCH / "project"
        root.mkdir(parents=True)
        git(root, "init", "-q", "-b", "main")
        (root / "README.md").write_text("A throwaway project for the spec-turn drive.\n")
        (root / ".gitignore").write_text(".agentweave/\n")
        git(root, "add", "README.md", ".gitignore")
        git(root, "commit", "-q", "-m", "seed")
        self.root = root
        out = hub.call("POST", "/projects/open", {"path": str(root), "name": f"stgve-{STAMP}"})
        self.id = out["id"]
        self.base = f"/projects/{self.id}"
        say(f"project {self.id} at {root}")
        hub.request("PATCH", self.base, {"main_branch": "main"})
        hub.request(
            "PUT", self.base + "/settings", {"default_permission_mode": "bypassPermissions"}
        )

    def query(self, sql: str):
        code, res = self.hub.request("POST", self.base + "/dashboards/query", {"sql": sql})
        if code != 200 or not isinstance(res, dict):
            return False, res
        cols = res.get("columns") or []
        return True, [dict(zip(cols, row)) for row in res.get("rows") or []]

    def author(self) -> None:
        runner = self.hub.call(
            "POST", self.base + "/runners", {"name": "Haiku", "cli": "claude", "model": HAIKU}
        )
        self.hub.call("POST", self.base + "/agents", {"name": AGENT, "runner_id": runner["id"]})
        say(f"agent {AGENT} bound to {HAIKU}")

    def vault(self) -> None:
        text = "\n".join(RULES_LINES) + "\n"
        source = self.hub.call(
            "POST",
            self.base + "/vault/sources",
            {"name": "Rules for empty states and error copy", "type": "document", "content": text},
        )
        self.source = source["id"]
        say(f"source {self.source} added; waiting up to {DISTIL_WAIT} s for its facts")
        end = time.time() + DISTIL_WAIT
        while time.time() < end:
            if self.facts():
                say(f"the Hub distilled {len(self.facts())} fact(s)")
                return
            time.sleep(3)
        say("no fact from distillation: writing the same facts through hub.vault.add_fact")
        settings = self.hub.call("GET", self.base + "/vault/settings")
        private = pathlib.Path(settings["effective_private_location"])
        os.environ["DATABASE_URL"] = f"sqlite+aiosqlite:///{self.database.as_posix()}"
        sys.path.insert(0, str(REPO / "hub"))
        from hub import vault  # noqa: PLC0415 -- needs the path and database set above

        for claim, line in FACTS:
            quoted = RULES_LINES[line]
            vault.add_fact(
                self.root,
                private,
                claim=claim,
                visibility="tracked",
                citations=[
                    {
                        "source": self.source,
                        "quote": quoted,
                        "line_start": line + 1,
                        "line_end": line + 1,
                    }
                ],
                made_by={"job": "vault-distillation", "model": HAIKU},
            )
        if not self.facts():
            raise Stop("the vault holds no fact for the rules source")

    def facts(self) -> list[str]:
        listing = self.hub.call("GET", self.base + "/vault/map")
        return [
            e["id"] for e in listing.get("entries") or [] if str(e.get("id", "")).startswith("fct-")
        ]

    def document(self) -> str:
        doc = self.hub.call(
            "POST", self.base + "/project/documents", {"title": TITLE, "kind": "change-spec"}
        )
        path = doc["path"]
        self.doc_id = doc.get("id")
        quoted = urllib.request.quote(path, safe="")
        self.hub.call(
            "POST",
            f"{self.base}/project/documents/journey?path={quoted}",
            {"size": "small", "reason": "the drive's change is small"},
        )
        self.hub.call(
            "POST",
            f"{self.base}/project/documents/journey?path={quoted}",
            {"step": "requirements-and-acceptance"},
        )
        say(f"document {path} is small, at requirements-and-acceptance")
        return path

    def current_path(self, path: str) -> str:
        """The document's path now: the author may rename it during the turn, as the step asks."""
        if not self.doc_id:
            return path
        ok, rows = self.query(f"select path from spec_documents where id = '{self.doc_id}'")
        if ok and rows and rows[0].get("path") and rows[0]["path"] != path:
            say(f"the author renamed the document: {path} -> {rows[0]['path']}")
            return rows[0]["path"]
        return path

    def stop(self, keep: bool) -> None:
        self.hub.request("POST", f"{self.base}/agent/{AGENT}/stop", {})
        if keep:
            say(f"kept project {self.id} at {self.root}")
            return
        for _ in range(10):
            code, out = self.hub.request("DELETE", f"/projects/{self.id}")
            if code != 409:
                break
            time.sleep(3)
        say(f"removed project {self.id}: {code}")


# --------------------------------------------------------------------------- the turn


def turn(project: Project, path: str) -> str:
    message = (
        f"Write the requirements and acceptance criteria for the open document, '{TITLE}': every "
        "list screen shows an empty state that tells the user what to do next, and errors say what "
        "failed. Save them to the document."
    )
    code, out = project.hub.request(
        "POST",
        project.base + "/agent/trigger",
        {"agent": AGENT, "message": message, "spec_document": path},
    )
    run_id = out.get("run_id") if isinstance(out, dict) else None
    if code >= 300 or not run_id:
        raise Stop(f"the composer message did not start a run: {code} {json.dumps(out)[:400]}")
    say(f"run {run_id} started; waiting up to {TURN_CAP} s")
    started, status, run = time.time(), None, {}
    while time.time() - started < TURN_CAP:
        code, got = project.hub.request("GET", f"{project.base}/runs/{run_id}", timeout=30)
        if code == 200 and isinstance(got, dict):
            run = got
            status = got.get("status")
            state["context"] = state.get("context") or context_of(project, got)
            if status not in (None, *LIVE):
                break
        time.sleep(SAMPLE)
    else:
        project.hub.request("POST", f"{project.base}/agent/{AGENT}/stop", {})
        say(f"the turn did not end within {TURN_CAP} s; stopped it")
    state["context"] = state.get("context") or context_of(project, run)
    say(f"run {run_id} ended {status!r} after {int(time.time() - started)} s")
    return run_id


def context_of(project: Project, run: dict) -> str | None:
    """The context file the Hub wrote for the run, found through `runs.workspace_dir`."""
    run_id = run.get("id")
    if not run_id or not project.database.exists():
        return None
    con = sqlite3.connect(f"file:{project.database.as_posix()}?mode=ro", uri=True, timeout=30)
    try:
        rows = con.execute("select workspace_dir from runs where id=?", (run_id,)).fetchall()
    finally:
        con.close()
    if not rows or not rows[0][0]:
        return None
    root = pathlib.Path(rows[0][0]) / ".agentweave" / "context"
    for name in (f"{AGENT}.{run_id}.md", f"{AGENT}.md"):
        if (root / name).exists():
            return (root / name).read_text(encoding="utf-8", errors="replace")
    return None


# --------------------------------------------------------------------------- the judging


def json_of(value):
    if isinstance(value, str):
        try:
            return json.loads(value)
        except ValueError:
            return value
    return value


def tool_answers(project: Project, run_id: str, tool: str) -> list:
    """The answers to the run's calls of `tool`, as an MCP tool or `aw-tool <tool>` in a shell."""
    ok, rows = project.query(
        "select kind, payload from agent_outputs where run_id = "
        f"'{run_id}' order by sequence, timestamp"
    )
    if not ok:
        observe("transcript", f"the agent_outputs query was refused: {json.dumps(rows)[:300]}")
        return []
    uses, results = [], {}
    for row in rows:
        data = json_of(row.get("payload"))
        if not isinstance(data, dict):
            continue
        if row.get("kind") == "tool_use":
            args = json_of(data.get("input"))
            command = str(args.get("command") or "") if isinstance(args, dict) else ""
            named = str(data.get("tool", "")).rsplit("__", 1)[-1] == tool
            if named or re.search(rf"aw-tool\s+{tool}\b", command):
                uses.append(data.get("call_id"))
        elif row.get("kind") == "tool_result":
            results[data.get("call_id")] = data.get("output")
    return [results.get(c) for c in uses if c in results]


def walk(value):
    value = json_of(value)
    if isinstance(value, dict):
        yield value
        for item in value.values():
            yield from walk(item)
    elif isinstance(value, list):
        for item in value:
            yield from walk(item)
    elif isinstance(value, str) and "{" in value:
        decoder, at = json.JSONDecoder(), 0
        while (at := value.find("{", at)) >= 0:
            try:
                body, end = decoder.raw_decode(value, at)
            except ValueError:
                at += 1
                continue
            yield from walk(body)
            at = end
    # other scalars hold nothing


def observe(key: str, detail: str) -> None:
    """Information the criterion's clauses are judged from, never a check of its own."""
    print(f"observation {key}: {detail}", flush=True)


def judge(project: Project, run_id: str, path: str) -> None:
    context = state.get("context")
    if context is None:
        record("duty-line", False, "no assembled context was captured for the run")
    else:
        windows = [
            context[max(0, m.start() - 300) : m.end() + 400]
            for m in re.finditer(r"search the vault", context, re.I)
        ]
        named = [w for w in windows if TITLE in w]
        record(
            "duty-line",
            bool(named),
            (
                "the context's duty tells the author to search the vault for the title"
                if named
                else (
                    "the context has no 'search the vault' instruction naming "
                    f"{TITLE!r} ({len(windows)} mention(s) of searching the vault; "
                    f"context {len(context)} characters)"
                )
            ),
        )

    ok, searches = project.query(
        f"select id, query, shown_ids, at from vault_searches where run_id = '{run_id}' order by at"
    )
    searches = searches if ok else []
    first = searches[0] if searches else None
    if first:
        observe("search", f"{len(searches)} search row(s); first query {first['query']!r}")
    else:
        observe("search", "the author did not search the vault: no vault_searches row for the run")

    shown = json_of(first.get("shown_ids")) if first else []
    lead = [str(i) for i in shown] if isinstance(shown, list) else []
    kinds = [i.startswith("fct-") for i in lead]
    ordered = bool(lead) and kinds[0] and kinds == sorted(kinds, reverse=True)
    record(
        "facts-first",
        ordered,
        (
            f"first search shown_ids {lead}"
            if first
            else "the author did not search, so no vault_searches row has facts first"
        ),
    )

    answers = tool_answers(project, run_id, "vault_search")
    fact_hits = [d for a in answers for d in walk(a) if str(d.get("id", "")).startswith("fct-")]
    pointed = [
        h
        for h in fact_hits
        if any(
            isinstance(c, dict) and c.get("source") and "offset" in c and "line_start" in c
            for c in h.get("citations") or []
        )
    ]
    record(
        "passage-pointers",
        bool(fact_hits) and len(pointed) == len(fact_hits),
        (
            f"{len(pointed)} of {len(fact_hits)} fact hit(s) carry citations with source, "
            "line_start and offset"
            if answers
            else "no vault_search answer in the run's transcript"
            + ("" if first else " (the author did not search)")
        ),
    )

    ok, reads = project.query(
        f"select entry_id, at from vault_reads where run_id = '{run_id}' order by at"
    )
    reads = reads if ok else []
    after = [r["entry_id"] for r in reads if first and str(r["at"]) >= str(first["at"])]
    observe("read-after-search", f"vault_reads after the search: {after}")

    ok, reqs = project.query(
        "select q.identifier, q.facts from spec_requirements q join spec_documents d on "
        f"d.id = q.document_id where d.path = '{path}' and q.state = 'active'"
    )
    reqs = reqs if ok else []
    cited = sorted({f for r in reqs for f in (json_of(r.get("facts")) or []) if isinstance(f, str)})
    existing = []
    for fact in cited:
        code, _ = project.hub.request("GET", f"{project.base}/vault/entries/{fact}")
        if code == 200:
            existing.append(fact)
    observe(
        "requirements",
        (
            f"{len(reqs)} active requirement(s) saved, citing {cited}; existing: {existing}"
            if reqs
            else "the author saved no requirements"
        ),
    )

    # The criterion's clause: one of the pointer-carrying fact hits is used, read or cited.
    pointed_ids = {h["id"] for h in pointed}
    sources = {
        c["source"]
        for h in pointed
        for c in h.get("citations") or []
        if isinstance(c, dict) and c.get("source")
    }
    used = sorted(pointed_ids & (set(after) | set(existing)) | sources & set(after))
    record(
        "fact-used",
        bool(used),
        (
            f"a pointer-carrying fact hit, or its source, was read or cited: {used}"
            if used
            else f"none of the {len(pointed_ids)} pointer-carrying fact hit(s) {sorted(pointed_ids)} "
            "(or their sources) was read after the search or cited by a requirement"
        ),
    )
    judge_funnel(project, path)


def judge_funnel(project: Project, path: str) -> None:
    code, entry = project.hub.request("GET", f"{project.base}/vault/entries/{NOTE_ID}")
    text = ""
    if code == 200 and isinstance(entry, dict):
        text = str(entry.get("text") or entry.get("content") or entry.get("body") or "")
    blocks = re.findall(r"```sql\n(.*?)```", text, re.S)
    per_doc = [b for b in blocks if "spec_documents" in b and "vault_searches" in b]
    if not per_doc:
        record(
            "funnel-row",
            False,
            f"the data note {NOTE_ID} holds no query joining spec_documents and vault_searches "
            f"({len(blocks)} sql block(s), note read {code})",
        )
        return
    ok, rows = project.query(per_doc[0])
    if not ok:
        record("funnel-row", False, f"the per-document query is refused: {json.dumps(rows)[:300]}")
        return
    mine = [r for r in rows if path in map(str, r.values()) or TITLE in map(str, r.values())]
    if not mine:
        record(
            "funnel-row",
            False,
            f"no row names {path}; {len(rows)} row(s): {json.dumps(rows)[:300]}",
        )
        return
    row = mine[0]
    number = lambda part: next(  # noqa: E731
        (v for k, v in row.items() if part in k.lower() and isinstance(v, (int, float))), 0
    )
    searches, cited = number("search"), number("cit")
    record("funnel-row", searches >= 1 and cited >= 1, f"{json.dumps(row)[:300]}")


def baseline() -> None:
    print("\nBASELINE (the drive_baseline shape)", flush=True)
    for key in KEYS:
        if key not in checks:
            print(f"check {key}: reached=no failed_at_assertion=no -- not judged", flush=True)
            continue
        failed, detail = checks[key]
        print(
            f"check {key}: reached=yes failed_at_assertion={'yes' if failed else 'no'} -- "
            f"{detail[:600]}",
            flush=True,
        )


def rmtree(path: pathlib.Path) -> None:
    def force(func, target, _exc):  # noqa: ANN001
        os.chmod(target, 0o700)
        func(target)

    if path.exists():
        shutil.rmtree(path, onerror=force)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--keep", action="store_true", help="leave the throwaway project")
    args = parser.parse_args()
    SCRATCH.mkdir(parents=True, exist_ok=True)
    proc, project = None, None
    try:
        hub, proc, database = acquire_hub()
        project = Project(hub, database)
        project.author()
        project.vault()
        path = project.document()
        run_id = turn(project, path)
        judge(project, run_id, project.current_path(path))
    except CannotSatisfy as exc:
        print(f"CANNOT SATISFY: {exc}", flush=True)
        return 3
    except Stop as exc:
        print(f"STOPPED in setup: {exc}", flush=True)
        return 1
    finally:
        if project is not None:
            try:
                project.stop(args.keep)
            except Exception as exc:  # noqa: BLE001 -- clean up regardless
                say(f"could not remove the project: {exc!r}")
        if proc is not None:
            stop_hub(proc)
            say("stopped the Hub the drive started")
        if not args.keep:
            time.sleep(2)
            rmtree(SCRATCH)
    baseline()
    failed = [k for k in KEYS if k not in checks or checks[k][0]]
    print(("FAILED: " + ", ".join(failed)) if failed else "ALL PASS", flush=True)
    return 1 if failed else 0


if __name__ == "__main__":
    sys.exit(main())
