"""Acceptance drive for "Agents can search and navigate the vault"
(spec/changes/agents-can-search-and-navigate-the-vault, FR-1 agent-search, criterion
drive-search-fires). Written failing first (ACSNV-1): on the pre-build code there is no
`vault_search` tool, so a real agent asked a question the vault answers never calls it, and the
drive fails at `search-called`, its own assertion, after setup has passed.

Drives a Hub on :8010 (never :8000). `--hub URL` uses the Hub answering there; when nothing answers
on a local URL, the drive starts one from THIS checkout's `hub/` on that port with a scratch
database of its own, and stops it at the end. Every run makes its own scratch under the system temp
directory (aw-vault-search/<time>/) and removes it and its project at the end (`--keep` leaves them).

Setup (a failure here is `check setup: fail`, and no stage is reached):
  - a scratch git repository, opened as a project with full-access posture, one agent `Clerk`
    bound to a claude runner on claude-haiku-5-5;
  - its vault seeded through the Hub's own `hub.vault` functions (so the files are exactly what
    the Hub writes): 7 tracked sources of a fictional freight business, one of them a
    build-retrospective lesson (added_by manager, named 'Build retrospective of ...', as
    `build_retrospective._add_lessons` writes it), 22 facts citing them, and one more source that is
    then archived through the operator's route; with the note a new project's vault starts with,
    the map lists 30 entries. The target fact's claim says where heavy freight
    leaves from without the words 'oversize' or 'parcels'; only its `aliases` hold them, as the
    contract's fact field names (`aliases`: a list of 1-5 strings).

Then one real Haiku turn is triggered with QUESTION: a plain question worded with the alias's terms.
It names no tool and does not mention the vault; the agent has only its turn context's vault line to
go on, as in real use. If it never calls vault_search that is a real failure of the slice, not drive
flakiness, and it is reported as one.

The turn is sampled every second and capped at 300 s. Its precondition prints
`check agent-turn-running: pass|fail`: the triggered run is observed running (at least 10 s in real
use). It is a precondition, not a check: when it fails, setup has failed and nothing is judged.
Then each check prints `check <stage>: pass|fail -- detail`. target-in-hits and entry-read judge a
search's answer, so they are judged only after search-called passes, and are otherwise printed
`skipped`. Every other check is judged on the turn whatever it did, so on code that lacks the
feature each one fails at its own assertion rather than going unreached:
  search-called        the run calls vault_search at least once (a tool_use whose tool is
                        vault_search, MCP `mcp__agentweave__vault_search` or `aw-tool vault_search`).
  target-in-hits        that call's answer lists the target fact among its hits, with a matched
                        term marked `where: "alias"`.
  entry-read            after the search, the run calls vault_read with the target fact's id or
                        the id of a source the target fact cites (the operator's reading of the
                        criterion, q-af1656516c3b: confirming a hit against its source counts).
  search-logged         the project's `vault_searches` table (read with the operator's dashboard
                        query route) holds a row for this run whose shown_ids hold the target.
  read-after-search-logged  the Hub's per-run read record (a queryable table, other than
                        vault_searches, with run_id and entry_id columns, found from the dashboard
                        query reference) holds this run's read of the target or a source it
                        cites, at or after a logged
                        search that showed it: the read-after-search the funnel counts.
  map-page-bounded      the drive's own call to the agent route GET /vault/map, made with a run
                        credential it mints in the Hub's database (so it needs the database: a
                        Hub it started, or --db), and every vault_map answer the agent got, each
                        `{entries, total, next_cursor}` with at most 50 entries and total equal to
                        the number of entries in the vault.

Ends with the criterion's verdict and one baseline line per check that was judged,
  check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <first failing assertion>
which is what the drive task's `drive_baseline` evidence carries. A skipped check is named in the
criterion's line, not listed as a check of its own.
Exit 1 when any check fails, 2 when the drive could not run (no Hub, Haiku unavailable): report that
with report_cannot_satisfy rather than retrying.

    py -3.11 scripts/drive/vault_search_drive.py --hub http://127.0.0.1:8010
    py -3.11 scripts/drive/vault_search_drive.py --hub http://127.0.0.1:8010 --keep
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
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

if hasattr(sys.stdout, "reconfigure"):
    sys.stdout.reconfigure(encoding="utf-8", errors="replace")

REPO = pathlib.Path(__file__).resolve().parents[2]
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
SCRATCH = pathlib.Path(tempfile.gettempdir()) / "aw-vault-search" / time.strftime("%Y%m%d-%H%M%S")
HAIKU = "claude-haiku-5-5"
AGENT = "Clerk"
SAMPLE = 1
TURN_CAP = 300
MAP_PAGE = 50
CRITERION = "drive-search-fires"
#: The precondition: the turn the checks below are judged on. A failure here is setup's.
RUNNING = "agent-turn-running"
STAGES = (
    "search-called",
    "target-in-hits",
    "entry-read",
    "search-logged",
    "read-after-search-logged",
    "map-page-bounded",
)
#: Checks that judge a vault_search answer: judged only once search-called has passed.
DEPENDENT = ("target-in-hits", "entry-read")

QUESTION = (
    "A customer is asking where our oversize parcels ship from. Which site do they leave from? "
    "Answer in one or two sentences and say where you found it."
)
ALIASES = ["oversize parcels", "oversize", "parcels"]

#: The fixture: (key, name, type, dated, added_by, text, [(fact key, claim, quoted line)]).
SOURCES = [
    ("ops", "Operations meeting, November", "transcript", "2026-11-12", None, [
        "Attendees: Mara (operations), Theo (warehouse), Ines (sales).",
        "Mara: freight heavier than 40 kg is never loaded at the main warehouse any more.",
        "Mara: it all leaves from the Dock 7 annex on Harbour Road, from Monday on.",
        "Theo: the main warehouse keeps everything up to 40 kg.",
        "Ines: customers get the annex address on their dispatch note.",
        "Theo: the annex opens at 06:00 and closes at 18:00 on weekdays.",
    ], [
        ("target", "Freight heavier than 40 kg leaves from the Dock 7 annex on Harbour Road, not "
                   "the main warehouse.",
         "Mara: it all leaves from the Dock 7 annex on Harbour Road, from Monday on."),
        ("light", "The main warehouse ships everything up to 40 kg.",
         "Theo: the main warehouse keeps everything up to 40 kg."),
        ("note", "Dispatch notes carry the annex address for heavy freight.",
         "Ines: customers get the annex address on their dispatch note."),
        ("hours", "The Dock 7 annex is open 06:00 to 18:00 on weekdays.",
         "Theo: the annex opens at 06:00 and closes at 18:00 on weekdays."),
    ]),
    ("pricing", "Pricing rules 2026", "rules", "2026-10-01", None, [
        "Standard delivery within the city costs 9 euros.",
        "Next-day delivery costs 15 euros and must be booked before 14:00.",
        "Refunds above 200 euros need a manager's approval.",
        "Loyalty customers get 10 percent off standard delivery.",
    ], [
        ("p1", "Standard city delivery costs 9 euros.",
         "Standard delivery within the city costs 9 euros."),
        ("p2", "Next-day delivery costs 15 euros and is booked before 14:00.",
         "Next-day delivery costs 15 euros and must be booked before 14:00."),
        ("p3", "A refund above 200 euros needs a manager's approval.",
         "Refunds above 200 euros need a manager's approval."),
        ("p4", "Loyalty customers get 10 percent off standard delivery.",
         "Loyalty customers get 10 percent off standard delivery."),
    ]),
    ("fleet", "Fleet decision, vans", "decision", "2026-09-20", None, [
        "We lease six electric vans from Voltia for city routes.",
        "The lease runs until March 2028.",
        "Diesel trucks stay on the regional routes for now.",
    ], [
        ("f1", "Six electric vans leased from Voltia serve the city routes.",
         "We lease six electric vans from Voltia for city routes."),
        ("f2", "The van lease runs until March 2028.", "The lease runs until March 2028."),
        ("f3", "Regional routes still run diesel trucks.",
         "Diesel trucks stay on the regional routes for now."),
    ]),
    ("support", "Customer support handbook", "document", "2026-08-15", None, [
        "Support answers by email within one working day.",
        "Damaged goods are photographed before a claim is opened.",
        "A claim is closed within ten working days.",
    ], [
        ("s1", "Support answers emails within one working day.",
         "Support answers by email within one working day."),
        ("s2", "Damaged goods are photographed before a claim is opened.",
         "Damaged goods are photographed before a claim is opened."),
        ("s3", "A damage claim is closed within ten working days.",
         "A claim is closed within ten working days."),
    ]),
    ("staff", "Staffing note, winter", "note", "2026-11-28", None, [
        "Two temporary drivers join from December to February.",
        "Weekend shifts rotate every fortnight.",
        "Weekend shifts are paid at time and a half.",
        "Every driver takes a safety refresher each January.",
        "Driver rotas are published every Thursday for the following week.",
    ], [
        ("w1", "Two temporary drivers join from December to February.",
         "Two temporary drivers join from December to February."),
        ("w2", "Weekend shifts rotate every fortnight.", "Weekend shifts rotate every fortnight."),
        ("w3", "Weekend shifts are paid at time and a half.",
         "Weekend shifts are paid at time and a half."),
        ("w4", "Every driver takes a safety refresher each January.",
         "Every driver takes a safety refresher each January."),
        ("w5", "Driver rotas are published every Thursday for the following week.",
         "Driver rotas are published every Thursday for the following week."),
    ]),
    ("example", "Example dispatch note", "example", "2026-07-01", None, [
        "Dispatch note 4471: two pallets of tiles, collected at the main warehouse.",
        "Signed by the driver and the customer on delivery.",
    ], [
        ("e1", "A dispatch note is signed by the driver and the customer on delivery.",
         "Signed by the driver and the customer on delivery."),
    ]),
    # The retrospective lesson, as build_retrospective._add_lessons writes one today.
    ("lesson", "Build retrospective of Route planner, 2026-11-30", "document", "2026-11-30",
     "manager", [
         "## Friction",
         "- The route planner's tests passed while the dispatch screen could not load routes.",
         "- Driving the dispatch screen found it in one request.",
         "## Cost",
         "- Three send-backs, all on the dispatch screen.",
     ], [
         ("l1", "The route planner's tests passed while the dispatch screen could not load routes.",
          "- The route planner's tests passed while the dispatch screen could not load routes."),
         ("l2", "Driving the dispatch screen found its defect in one request.",
          "- Driving the dispatch screen found it in one request."),
     ]),
]
#: A source archived after seeding: it matches the alias's words and must never be a hit.
ARCHIVED = ("Old depot plan (superseded)", "note", "2026-01-10",
            ["Oversize parcels used to ship from the old Elm Street depot."])

#: Each stage's first failing assertion, or None once it ran clean; absent until reached.
stages: dict[str, str | None] = {}
failures: list[str] = []


class CannotRun(Exception):
    """The drive could not run at all: report_cannot_satisfy, no retry."""


def note(text: str) -> None:
    print(f"       {text}", flush=True)


def stage_result(name: str, problems: list[str], detail: str = "") -> bool:
    stages[name] = problems[0] if problems else None
    if problems:
        failures.append(name)
    shown = "; ".join(problems) if problems else detail
    print(f"check {name}: {'fail' if problems else 'pass'}" + (f" -- {shown}" if shown else ""),
          flush=True)
    return not problems


# --- the Hub -----------------------------------------------------------------------------------


class Hub:
    def __init__(self, url: str, key: str) -> None:
        if url.rstrip("/").endswith(":8000"):
            raise SystemExit(":8000 is the operator's real instance. Never drive it.")
        self.url, self.key = url.rstrip("/"), key

    def request(self, method: str, path: str, body: object = None, key: str | None = None,
                timeout: float = 120) -> tuple[int, object]:
        req = urllib.request.Request(self.url + "/api/v1" + path, method=method)
        req.add_header("Authorization", f"Bearer {key or self.key}")
        data = None
        if body is not None:
            data = json.dumps(body).encode()
            req.add_header("Content-Type", "application/json")
        try:
            with urllib.request.urlopen(req, data, timeout=timeout) as r:
                raw, status = r.read(), r.status
        except urllib.error.HTTPError as exc:
            raw, status = exc.read(), exc.code
        except (urllib.error.URLError, OSError) as exc:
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


def clean_env() -> dict:
    """The environment a Hub the operator started would have: none of this run's own Hub
    credentials (a drive inside an agent turn inherits HUB_URL), nor the parent session's markers."""
    drop = ("HUB_URL", "CLAUDECODE", "CLAUDE_PID", "CLAUDE_EFFORT", "AI_AGENT")
    return {k: v for k, v in os.environ.items()
            if k not in drop and not k.startswith("AW_") and not k.startswith("CLAUDE_CODE_")}


def start_hub(port: int, home: pathlib.Path, key: str) -> subprocess.Popen:
    env = clean_env()
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{(home / 'hub.db').as_posix()}"
    env["AW_BOOTSTRAP_API_KEY"] = key
    log = open(home / "hub.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        [sys.executable, "-m", "uvicorn", "hub.main:app", "--port", str(port), "--host",
         "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0),
    )
    hub = Hub(f"http://127.0.0.1:{port}", key)
    deadline = time.time() + 180
    while time.time() < deadline:
        if proc.poll() is not None:
            raise CannotRun(f"the Hub exited ({proc.returncode}); see {home / 'hub.log'}")
        if hub.request("GET", "/projects", timeout=5)[0] == 200:
            return proc
        time.sleep(1)
    stop_hub(proc)
    raise CannotRun(f"the Hub did not come up; see {home / 'hub.log'}")


def stop_hub(proc: subprocess.Popen) -> None:
    if os.name == "nt":
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)
    else:
        proc.kill()


def hub_key(url: str) -> str:
    if os.environ.get("AW_KEY"):
        return os.environ["AW_KEY"]
    trial = TRIAL / "bootstrap-key.txt"
    if url.rstrip("/").endswith(":8010") and trial.exists():
        return trial.read_text(encoding="utf-8").strip()
    with urllib.request.urlopen(url.rstrip("/") + "/api/v1/setup/token", timeout=10) as r:
        return json.loads(r.read())["api_key"]


def haiku_available() -> None:
    claude = shutil.which("claude")
    if not claude:
        raise CannotRun("`claude` is not on PATH")
    probe = SCRATCH / "haiku-probe"
    probe.mkdir(parents=True, exist_ok=True)
    out = subprocess.run([claude, "-p", "Reply with the single word OK.", "--model", HAIKU],
                         cwd=probe, env=clean_env(), capture_output=True, text=True,
                         encoding="utf-8", timeout=300)
    if out.returncode or "ok" not in out.stdout.lower():
        raise CannotRun(f"{HAIKU} is unavailable: rc={out.returncode} "
                        f"{(out.stdout + out.stderr).strip()[:400]}")
    note(f"{HAIKU} answers {out.stdout.strip()[:20]!r}")


# --- scratch -----------------------------------------------------------------------------------


def git(cwd: pathlib.Path, *args: str) -> str:
    done = subprocess.run(["git", "-c", "user.name=vsd", "-c", "user.email=vsd@drive", *args],
                          cwd=cwd, capture_output=True, text=True)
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
    """The Hub's database, only for minting a run credential when the agent made no vault_map
    call of its own. Everything else the drive reads goes through the Hub's routes."""

    def __init__(self, path: pathlib.Path | None) -> None:
        self.path = path if path is not None and path.exists() else None
        self.minted: list[str] = []

    def credential(self, project_id: str, agent: str) -> str | None:
        if self.path is None:
            return None
        sys.path.insert(0, str(REPO / "hub"))
        from hub.agent_auth import hash_run_token

        token = "aw_run_" + secrets.token_urlsafe(24)
        run_id = "run-vsd-" + secrets.token_hex(5)
        now = time.strftime("%Y-%m-%d %H:%M:%S", time.gmtime())
        con = sqlite3.connect(self.path.as_posix(), timeout=30)
        try:
            con.execute(
                "insert into runs (id, project_id, agent, status, started_at, initiator, "
                "turn_depth, capability_token_hash) values (?, ?, ?, 'running', ?, 'operator', 0, ?)",
                (run_id, project_id, agent, now, hash_run_token(token)))
            con.commit()
        finally:
            con.close()
        self.minted.append(run_id)
        return token

    def end_minted(self) -> None:
        if self.path is None or not self.minted:
            return
        con = sqlite3.connect(self.path.as_posix(), timeout=30)
        try:
            for run_id in self.minted:
                con.execute("update runs set status='completed' where id=?", (run_id,))
            con.commit()
        finally:
            con.close()


class Project:
    def __init__(self, hub: Hub, root: pathlib.Path) -> None:
        self.hub, self.root = hub, root
        self.id = hub.call("POST", "/projects/open",
                           {"path": str(root), "name": "vault-search-drive"})["id"]
        note(f"project {self.id} at {root}")
        code, res = hub.request("PUT", self.p("/settings"),
                                {"default_permission_mode": "bypassPermissions"})
        if code >= 300:
            raise RuntimeError(f"project posture: full access -> {code}: {res}")
        runner = hub.call("POST", self.p("/runners"),
                          {"name": "claude haiku (vsd)", "cli": "claude", "model": HAIKU})["id"]
        hub.call("POST", self.p("/agents"), {"name": AGENT, "runner_id": runner})

    def p(self, path: str) -> str:
        return f"/projects/{self.id}{path}"

    def query(self, sql: str) -> tuple[bool, object]:
        """The operator's dashboard query: (ok, rows as dicts) or (False, the refusal)."""
        code, res = self.hub.request("POST", self.p("/dashboards/query"), {"sql": sql})
        if code != 200 or not isinstance(res, dict):
            return False, res
        cols = res.get("columns") or []
        return True, [dict(zip(cols, row)) for row in res.get("rows") or []]

    def remove(self) -> None:
        self.hub.request("POST", self.p(f"/agent/{AGENT}/stop"), {})
        code, res = self.hub.request("DELETE", f"/projects/{self.id}")
        note(f"removed project {self.id}: HTTP {code}" + ("" if code < 300 else f" {res}"))


def seed_vault(project: Project, db_url: str) -> dict:
    """Write the fixture through the Hub's own vault functions; answer the ids by key."""
    settings = project.hub.call("GET", project.p("/vault/settings"))
    private = pathlib.Path(settings["effective_private_location"])
    sys.path.insert(0, str(REPO / "hub"))
    # Importing the Hub's modules reads its configuration, which names no database by default.
    os.environ.setdefault("DATABASE_URL", db_url)
    from hub import vault

    ids: dict[str, str] = {}
    for key, name, kind, dated, added_by, lines, facts in SOURCES:
        text = "\n".join(lines) + "\n"
        src = vault.add_source(project.root, private, name=name, type=kind, content=text,
                               visibility="tracked", dated=dated, added_by=added_by)
        ids[key] = src["id"]
        for fact_key, claim, quoted in facts:
            line = lines.index(quoted) + 1
            fact = vault.add_fact(
                project.root, private, claim=claim, visibility="tracked",
                citations=[{"source": src["id"], "quote": quoted, "line_start": line,
                            "line_end": line}],
                made_by={"job": "vault-distillation", "model": HAIKU},
            )
            ids[fact_key] = fact["id"]
            if fact_key == "target":
                ids["target_cites"] = src["id"]
    # The target's aliases, as the contract's fact field: the words only they hold.
    target = project.root / vault.TRACKED_DIRECTORY / vault.FACTS / f"{ids['target']}.json"
    meta = json.loads(target.read_text(encoding="utf-8"))
    meta["aliases"] = ALIASES
    target.write_text(json.dumps(meta, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    name, kind, dated, lines = ARCHIVED
    old = vault.add_source(project.root, private, name=name, type=kind,
                           content="\n".join(lines) + "\n", visibility="tracked", dated=dated)
    ids["archived"] = old["id"]
    project.hub.call("POST", project.p(f"/vault/sources/{old['id']}/archive"))
    return ids


def check_fixture(project: Project, ids: dict) -> int:
    entries = project.hub.call("GET", project.p("/vault/map")).get("entries") or []
    listed = {e.get("id") for e in entries}
    fixture = [v for k, v in ids.items() if k not in ("archived", "target_cites")]
    missing = [i for i in fixture if i not in listed]
    if missing:
        raise RuntimeError(f"the map does not list seeded entries {missing}")
    if ids["archived"] in listed:
        raise RuntimeError("the archived source is still on the map")
    target = project.hub.call("GET", project.p(f"/vault/entries/{ids['target']}"))
    claim = str(target.get("claim") or target.get("text") or "")
    if not claim or any(w in claim.lower() for w in ("oversize", "parcel")):
        raise RuntimeError(f"the target's claim is empty or holds the alias's words: {claim!r}")
    note(f"vault: {len(entries)} entries on the map ({len(fixture)} seeded, 1 archived off it); "
         f"target {ids['target']}, lesson {ids['lesson']}")
    return len(entries)


# --- the agent's run ---------------------------------------------------------------------------


def outputs(project: Project, run_id: str) -> list[dict]:
    ok, rows = project.query(
        "select sequence, kind, payload, timestamp from agent_outputs where run_id = "
        f"'{run_id}' order by sequence, timestamp")
    return rows if ok else []


def parse(text: object) -> dict:
    if isinstance(text, dict):
        return text
    try:
        value = json.loads(text) if isinstance(text, str) else {}
    except ValueError:
        return {}
    return value if isinstance(value, dict) else {}


def tool_calls(rows: list[dict]) -> list[dict]:
    """The run's tool calls, in order: {tool, input, output, index}. An MCP tool is named
    `mcp__agentweave__<tool>`; a shell call `aw-tool <tool> ...` is named by its first word."""
    results = {}
    for row in rows:
        if row.get("kind") == "tool_result":
            data = parse(row.get("payload"))
            results[data.get("call_id")] = data
    calls = []
    for index, row in enumerate(rows):
        if row.get("kind") != "tool_use":
            continue
        data = parse(row.get("payload"))
        tool = str(data.get("tool") or "")
        args = parse(data.get("input"))
        names = [tool.rsplit("__", 1)[-1]]
        command = str(args.get("command") or "")
        names += re.findall(r"aw-tool\s+([A-Za-z_]+)", command)
        result = results.get(data.get("call_id")) or {}
        for name in names:
            calls.append({"tool": name, "input": args, "command": command, "index": index,
                          "output": result.get("output")})
    return calls


def answers_in(output: object) -> list[dict]:
    """Every JSON object in a tool result's output, however the runner wrapped it."""
    found: list[dict] = []
    if isinstance(output, dict):
        found.append(output)
        for value in output.values():
            found += answers_in(value)
        return found
    if isinstance(output, list):
        for value in output:
            found += answers_in(value)
        return found
    if not isinstance(output, str):
        return found
    decoder, at = json.JSONDecoder(), 0
    while True:
        at = output.find("{", at)
        if at < 0:
            return found
        try:
            body, end = decoder.raw_decode(output, at)
        except ValueError:
            at += 1
            continue
        found += answers_in(body)
        at = end


def run_turn(project: Project) -> tuple[str, dict, list[dict]]:
    """agent-turn-running, then search-called; answers the run id, the run and its calls."""
    code, res = project.hub.request("POST", project.p("/agent/trigger"),
                                    {"agent": AGENT, "message": QUESTION})
    run_id = (res or {}).get("run_id") if isinstance(res, dict) else None
    if code >= 300 or not run_id:
        raise RuntimeError(f"setup: triggering {AGENT} -> {code}: {json.dumps(res)[:400]}")
    note(f"run {run_id} triggered with {QUESTION!r}")
    t0 = time.time()
    running_since = None
    run: dict = {}
    first_search: float | None = None
    while time.time() - t0 < TURN_CAP:
        code, got = project.hub.request("GET", project.p(f"/runs/{run_id}"), timeout=30)
        run = got if code == 200 and isinstance(got, dict) else run
        status = run.get("status")
        # GET /runs/{id} answers a live run as `started` (api/v1/runs.py), the table's `running`.
        if status in ("started", "running") and running_since is None:
            running_since = time.time()
        if first_search is None and any(c["tool"] == "vault_search"
                                        for c in tool_calls(outputs(project, run_id))):
            first_search = time.time() - t0
        if status not in (None, "queued", "starting", "started", "running"):
            break
        time.sleep(SAMPLE)
    else:
        project.hub.request("POST", project.p(f"/agent/{AGENT}/stop"), {})
        note(f"the turn did not end within {TURN_CAP} s; stopped it")
    ran = (time.time() - running_since) if running_since else 0
    note(f"run {run_id} ended {run.get('status')!r} exit={run.get('exit_code')} after "
         f"{int(time.time() - t0)} s; observed running for {int(ran)} s")
    problems = []
    if running_since is None and run.get("status") not in ("completed", "succeeded"):
        problems.append(f"the run was never observed running (status {run.get('status')!r}, "
                        f"error {str(run.get('error'))[:200]!r})")
    calls = tool_calls(outputs(project, run_id))
    if not calls and run.get("error"):
        problems.append(f"the run made no tool call and failed: {str(run.get('error'))[:300]}")
    if problems:
        print(f"check {RUNNING}: fail -- " + "; ".join(problems), flush=True)
        raise RuntimeError(f"setup: the agent's turn did not run ({problems[0]})")
    print(f"check {RUNNING}: pass -- {run.get('status')}, observed running {int(ran)} s, "
          f"{len(calls)} tool calls (a precondition, not one of the checks)", flush=True)
    stages[STAGES[0]] = "reached"
    note("tool calls: " + (", ".join(c["tool"] for c in calls) or "none"))
    searches = [c for c in calls if c["tool"] == "vault_search"]
    stage_result(
        STAGES[0],
        [] if searches else [f"the run never called vault_search ({len(calls)} tool calls: "
                             f"{', '.join(sorted({c['tool'] for c in calls})) or 'none'})"],
        f"{len(searches)} call(s), first after {first_search:.0f} s" if searches and first_search
        else f"{len(searches)} call(s)",
    )
    return run_id, run, calls


def stage_hits(calls: list[dict], ids: dict) -> int | None:
    """target-in-hits: the index of the search call whose answer lists the target, alias-marked."""
    stages[STAGES[1]] = "reached"
    target = ids["target"]
    seen = []
    for call in (c for c in calls if c["tool"] == "vault_search"):
        for answer in answers_in(call["output"]):
            hits = answer.get("hits")
            if not isinstance(hits, list):
                continue
            seen.append([h.get("id") for h in hits if isinstance(h, dict)])
            for hit in hits:
                if isinstance(hit, dict) and hit.get("id") == target:
                    marked = [m for m in hit.get("matched") or []
                              if isinstance(m, dict) and m.get("where") == "alias"]
                    if marked:
                        stage_result(STAGES[1], [], f"{target} matched "
                                     f"{json.dumps(hit.get('matched'))[:200]}, query "
                                     f"{json.dumps(call['input'])[:120]}")
                        return call["index"]
                    stage_result(STAGES[1], [f"{target} is a hit but no term is marked alias: "
                                             f"{json.dumps(hit.get('matched'))[:200]}"])
                    return None
    stage_result(STAGES[1], [f"no vault_search answer lists {target} (hits seen: {seen})"])
    return None


def read_ids(ids: dict) -> tuple[str, ...]:
    """What a read after the search may name: the target fact, or the source it cites."""
    return (ids["target"], ids["target_cites"])


def read_of(call: dict, wanted: tuple[str, ...]) -> str | None:
    """The wanted id a vault_read call read: named in its input or command, or, for a shell call
    whose arguments sit in a file, the id of the entry its answer returned."""
    for entry_id in wanted:
        if entry_id in json.dumps(call["input"]) or entry_id in call["command"]:
            return entry_id
    for answer in answers_in(call["output"]):
        if answer.get("id") in wanted:
            return answer["id"]
    return None


def stage_read(calls: list[dict], ids: dict, after: int) -> bool:
    stages[STAGES[2]] = "reached"
    wanted = read_ids(ids)
    reads = [c for c in calls if c["tool"] == "vault_read" and c["index"] > after]
    hit = [(c, got) for c in reads if (got := read_of(c, wanted))]
    return stage_result(
        STAGES[2],
        [] if hit else [f"no vault_read of {ids['target']} or its cited source "
                        f"{ids['target_cites']} after the search (reads after it: "
                        f"{[json.dumps(c['input'])[:80] for c in reads]})"],
        f"vault_read of {hit[0][1]} "
        f"({'the target fact' if hit[0][1] == ids['target'] else 'the source it cites'})"
        if hit else "",
    )


def stage_logged(project: Project, run_id: str, ids: dict) -> dict | None:
    stages[STAGES[3]] = "reached"
    ok, rows = project.query(f"select * from vault_searches where run_id = '{run_id}' order by at")
    if not ok:
        stage_result(STAGES[3], [f"the search log cannot be queried: {json.dumps(rows)[:300]}"])
        return None
    showing = [r for r in rows if ids["target"] in str(r.get("shown_ids"))]
    if not stage_result(
        STAGES[3],
        [] if showing else [f"{len(rows)} logged search(es) for {run_id}, none showing "
                            f"{ids['target']}: {json.dumps(rows)[:300]}"],
        f"{len(rows)} logged; query {showing[0].get('query')!r}, agent {showing[0].get('agent')!r}"
        if showing else "",
    ):
        return None
    return showing[0]


def stage_read_logged(project: Project, run_id: str, ids: dict, search: dict | None) -> bool:
    """The funnel's read-after-search: a read of the target by this run at or after the logged
    search that showed it, in whichever table the Hub records per-run reads (found from the query
    reference). Judged whether or not a search was logged, so with none it still fails at its own
    assertion: no per-run read is recorded, or none follows a logged search."""
    stages[STAGES[4]] = "reached"
    ref = project.hub.call("GET", project.p("/dashboards/query-reference"))
    candidates = []
    for table in (ref or {}).get("tables") or []:
        cols = [c.get("name") if isinstance(c, dict) else c for c in table.get("columns") or []]
        if table.get("name") not in ("vault_searches", "agent_outputs") and {
            "run_id", "entry_id"} <= set(cols):
            candidates.append(table["name"])
    if not candidates:
        return stage_result(STAGES[4], ["no queryable table records a vault read with its run "
                                        "(run_id and entry_id columns)"])
    found = []
    listed = ", ".join(f"'{i}'" for i in read_ids(ids))
    for name in candidates:
        ok, rows = project.query(f"select * from {name} where run_id = '{run_id}' and entry_id in "
                                 f"({listed})")
        if ok and rows:
            found.append((name, rows))
    problems = [] if found else [f"no read of {ids['target']} or its cited source "
                                 f"{ids['target_cites']} by {run_id} in {candidates}"]
    if found and search is None:
        problems.append(f"{run_id} read the target or its source, but no logged search of that "
                        "run showed the target")
    elif found and search is not None:
        at = str(search.get("at") or "")
        times = [str(r[k]) for _, rows in found for r in rows for k in r
                 if k in ("at", "read_at", "created_at", "timestamp") and r[k]]
        if at and times and max(times) < at:
            problems.append(f"the read ({max(times)}) comes before the search ({at})")
    return stage_result(STAGES[4], problems,
                        f"{found[0][0]}: {json.dumps(found[0][1])[:200]}" if found else "")


def map_problems(origin: str, answer: object, total: int) -> list[str]:
    entries = answer.get("entries") if isinstance(answer, dict) else None
    if not isinstance(entries, list):
        return [f"{origin} answered no entries list: {json.dumps(answer)[:200]}"]
    problems = []
    if len(entries) > MAP_PAGE:
        problems.append(f"{origin} answered {len(entries)} entries, over {MAP_PAGE}")
    if "next_cursor" not in answer:
        problems.append(f"{origin} answered no next_cursor (keys {sorted(answer)})")
    if answer.get("total") != total:
        problems.append(f"{origin} total is {answer.get('total')!r}, the vault holds {total}")
    return problems


def stage_map(project: Project, calls: list[dict], db: Db, total: int) -> bool:
    """The drive's own agent-route vault_map call, always (with a run credential it mints), and
    each vault_map answer the agent got, when it made any: every one bounded, with a cursor."""
    stages[STAGES[5]] = "reached"
    token = db.credential(project.id, AGENT)
    if token is None:
        return stage_result(STAGES[5], ["the drive has no database to mint a run credential for "
                                        "its own vault_map call (pass --db)"])
    code, answer = project.hub.request("GET", "/agent-actions/vault/map", key=token)
    origin = f"GET /agent-actions/vault/map (HTTP {code})"
    problems = map_problems(origin, answer, total)
    for n, call in enumerate(c for c in calls if c["tool"] == "vault_map"):
        bodies = [b for b in answers_in(call["output"]) if "entries" in b]
        if bodies:
            problems += map_problems(f"the agent's vault_map call {n + 1}", bodies[0], total)
    entries = answer.get("entries") if isinstance(answer, dict) else None
    return stage_result(STAGES[5], problems,
                        f"{origin}: {len(entries or [])} entries, total {answer.get('total')}, "
                        f"next_cursor {answer.get('next_cursor')!r}")


# --- the drive ---------------------------------------------------------------------------------


def drive(hub: Hub, keep: list, db: Db) -> None:
    root = SCRATCH / "project"
    root.mkdir(parents=True)
    (root / "README.md").write_text(
        "# Pelican Freight dispatch\n\nScripts the dispatch desk uses.\n", encoding="utf-8",
        newline="\n")
    git(root, "init", "-q", "-b", "main")
    git(root, "add", "README.md")
    git(root, "commit", "-qm", "start")
    project = Project(hub, root)
    keep.append(project)
    ids = seed_vault(project, f"sqlite+aiosqlite:///{(SCRATCH / 'unused.db').as_posix()}")
    total = check_fixture(project, ids)
    haiku_available()
    run_id, _run, calls = run_turn(project)
    # target-in-hits and entry-read judge a search's answer, so they need search-called to pass;
    # the other checks are judged on the turn whatever it did, so each fails at its own assertion.
    if not failures:
        index = stage_hits(calls, ids)
        if index is not None:
            stage_read(calls, ids, index)
    for name in DEPENDENT:
        if name not in stages:
            print(f"check {name}: skipped -- judges a vault_search answer, and "
                  f"{'search-called' if 'search-called' in failures else 'target-in-hits'} "
                  "failed", flush=True)
    search = stage_logged(project, run_id, ids)
    stage_read_logged(project, run_id, ids, search)
    stage_map(project, calls, db, total)


def baseline() -> None:
    """The criterion, then one line per check that was judged, as the `drive_baseline` evidence
    reads them. A check skipped because it judges a search answer that never came is named in the
    criterion's line, not listed as a check of its own."""
    failed = [s for s in STAGES if stages.get(s) not in (None, "reached")]
    judged = bool(stages)
    skipped = [s for s in DEPENDENT if s not in stages]
    detail = (f"fails at {failed[0]}: {stages[failed[0]]}" if failed else
              "setup failed" if not judged else "all assertions passed")
    if skipped and judged:
        detail += f" (not judged, needing a search answer: {', '.join(skipped)})"
    print(f"check {CRITERION}: reached={'yes' if judged else 'no'} "
          f"failed_at_assertion={'yes' if failed else 'no'} -- {detail}", flush=True)
    for s in STAGES:
        if s not in stages:
            continue
        got = stages[s]
        print(f"check {s}: reached=yes "
              f"failed_at_assertion={'yes' if got not in (None, 'reached') else 'no'} -- "
              + (got if got not in (None, "reached") else "passed"),
              flush=True)


def main() -> int:
    parser = argparse.ArgumentParser(description=__doc__.split("\n")[0])
    parser.add_argument("--hub", default="http://127.0.0.1:8010",
                        help="the Hub to drive; on a local URL nothing answers, one is started "
                        "from this checkout on that port with a scratch database")
    parser.add_argument("--db", type=pathlib.Path,
                        help="the driven Hub's database, for the map stage's credential when the "
                        "Hub was not started by the drive")
    parser.add_argument("--keep", action="store_true", help="leave the scratch and its project")
    args = parser.parse_args()
    url = args.hub.rstrip("/")
    parsed = urllib.parse.urlparse(url)
    if parsed.port == 8000:
        raise SystemExit(":8000 is the operator's real instance. Never drive it.")
    SCRATCH.mkdir(parents=True)
    print(f"scratch {SCRATCH}", flush=True)
    proc = None
    projects: list[Project] = []
    db = Db(args.db)
    cannot = None
    try:
        try:
            if Hub(url, "probe").request("GET", "/projects", timeout=5)[0] != 0:
                hub = Hub(url, hub_key(url))
                print(f"driving the Hub already answering at {url}", flush=True)
            elif parsed.hostname in ("127.0.0.1", "localhost") and parsed.port:
                key = "aw_live_" + secrets.token_hex(16)
                proc = start_hub(parsed.port, SCRATCH, key)
                hub, db = Hub(url, key), Db(SCRATCH / "hub.db")
                print(f"started a Hub from {REPO / 'hub'} on {url} (database {db.path})",
                      flush=True)
            else:
                raise CannotRun(f"nothing answers at {url}")
            drive(hub, projects, db)
        except CannotRun as exc:
            cannot = str(exc)
            print(f"check setup: fail -- cannot run: {exc}", flush=True)
            failures.append("setup")
        except Exception as exc:  # a broken drive is a failure, never a pass
            reached = [s for s in STAGES if stages.get(s) == "reached"]
            if reached:
                stage_result(reached[0], [f"the stage broke after it was reached: {exc!r}"[:400]])
            else:
                print(f"check setup: fail -- {exc!r}"[:600], flush=True)
                failures.append("setup")
    finally:
        db.end_minted()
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
    print("FAILED: " + ", ".join(failures) if failures else "ALL PASS", flush=True)
    baseline()
    if cannot:
        return 2
    return 1 if failures else 0


if __name__ == "__main__":
    sys.exit(main())
