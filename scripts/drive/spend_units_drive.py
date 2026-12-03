"""Acceptance drive of `spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate` (SSEHS-1),
criterion drive-three-harnesses (FR-7), 2026-12-02. Written failing first, before the build: on
master ab4db5d no `spend` object, estimate column, price table, usage-windows route or worked example
exists, so every check below fails at its own assertion. SSEHS-8 runs it green on the built branch,
and fixes only the drive where the build legitimately named something differently.

What it does, on the trial Hub :8010 only (never :8000):
  1. Uses the Hub already answering on :8010, or starts one from THIS checkout's `hub/` on the trial
     database (`~/.agentweave/hub/profiles/trial/agentweave.db`) and stops it at the end. The Hub it
     starts has no ANTHROPIC_API_KEY, so the Claude turn runs on the operator's subscription.
  2. Opens a scratch git repository as a project with three profiles -- ClaudeDev (claude, Haiku),
     CopilotDev (copilot, claude-haiku-4.5) and CodexDev (codex, gpt-6-luna) -- and an approved
     three-task change document, one one-line task per profile.
  3. Builds it as a flow at level fast with a $25 cap, fires the flow, waits until every task is
     completed (or further) and no run is busy, then stops the build.
  4. Reads the build read (`/project/builds/{id}/tasks`), `/accounting`, `/overview`,
     `GET /api/v1/usage-windows` and the conversation's reads, compares them with the turn_usage rows
     (through the Dashboards query route, as `run_dashboard_query` reads them, and the database
     read-only for the Hub-wide newest reading), and opens the build view, the Overview and the
     Claude conversation's context gauge hover in a browser, screenshotting each.

The contract it holds the build to is the design's Contract section:
  columns       turn_usage.estimated_usd_micros, price_ref, billing
  spend         {usd_micros, approximate, unpriced_turns, parts: [{runner, usd_micros, approximate,
                ai_nano_aiu, tokens: {total, input, cached_input, output, reasoning}, unpriced_turns}]}
                on the build read (top level, or under `build`/`totals`) and on each of its tasks
  windows       GET /api/v1/usage-windows -> {reading: {observed_at, source_project_id,
                five_hour: {utilization, resets_at}, seven_day: {...}}}
  pricing       hub/hub/pricing.py CODEX_PRICES[model] = CodexPrice(input_per_mtok_usd,
                cached_input_per_mtok_usd, output_per_mtok_usd); COPILOT_USD_PER_AI_CREDIT = 0.01
  data note     hub/hub/data_notes.py EXAMPLES holds one whose question names "cost per task by model"

The page contract (the spend-figure and usage-windows tasks may rename; then fix the drive here):
  build view    `[data-testid=build-view]`, total `[data-testid=build-cost]`, hover -> `[role=tooltip]`
                (or the figure's `title`), task rows `li#build-task-<task id>`
  context       `?project=<id>&agent=<agent>&conversation=<id>`, `[data-testid=context-usage]`, hover
                -> `[role=tooltip]` holding "5-hour" and "7-day" with their percentages
  overview      `?project=<id>&tab=overview`, text holding "5-hour" and "7-day" with percentages

Prints one line per check in the `drive_baseline` shape and exits 1 if any check failed:
    check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>
A harness that cannot run is a setup failure (reached=no): report it with report_cannot_satisfy,
naming the harness, with no retry and no substitute fixture (the criterion's own rule).

    py -3.11 scripts/drive/spend_units_drive.py                 # start or reuse :8010
    py -3.11 scripts/drive/spend_units_drive.py --keep          # keep the scratch repository
    py -3.11 scripts/drive/spend_units_drive.py --self-test     # the drive's own logic only
Screenshots and checks.json go to testbed/spend-units-drive/<HHMMSS>/.
"""

from __future__ import annotations

import argparse
import datetime as dt
import json
import os
import pathlib
import re
import shutil
import sqlite3
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
STAMP = time.strftime("%H%M%S")
OUT = REPO / "testbed" / "spend-units-drive" / STAMP
SCRATCH = pathlib.Path(tempfile.gettempdir()) / "drive-spend-units" / STAMP
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
TRIAL_DB = TRIAL / "agentweave.db"
PORT = 8010
CAP_USD = 25.0
TURN_WAIT = 15 * 60

#: One profile per harness: (agent, cli, model). Each model is one the price table must hold.
PROFILES = (
    ("ClaudeDev", "claude", "claude-haiku-4-5-20251001"),
    ("CopilotDev", "copilot", "claude-haiku-4.5"),
    ("CodexDev", "codex", "gpt-6-luna"),
)
WORDS = {"ClaudeDev": "claude", "CopilotDev": "copilot", "CodexDev": "codex"}
ORDER = ["build-total", "build-hover-parts", "copilot-task-figure", "codex-task-figure",
         "claude-task-approx", "context-hover-bars", "overview-bars", "dashboard-example",
         "no-zero-dollars"]

HUB = ""
KEY = ""
checks: dict[str, tuple[bool, bool, str]] = {}


class Setup(Exception):
    """The scenario could not be built: the check was not reached."""


def record(key, ok, detail, reached=True):
    checks[key] = (reached, not ok, detail)
    print(f"{'PASS' if ok else 'FAIL'} {key} -- {detail}", flush=True)
    return ok


# --------------------------------------------------------------------------- figures


def compact(n):
    """How the spend figure is expected to print a count: 340, 12.4K, 1.8M."""
    n = float(n)
    for size, suffix in ((1e9, "B"), (1e6, "M"), (1e3, "K")):
        if abs(n) >= size:
            return f"{n / size:.1f}".rstrip("0").rstrip(".") + suffix
    return f"{int(round(n)):,}"


def parse_count(text):
    """`1.8M` -> 1_800_000, `12,345` -> 12345."""
    found = re.fullmatch(r"([\d,]+(?:\.\d+)?)\s*([KMB]?)", text.strip())
    if not found:
        return None
    return float(found.group(1).replace(",", "")) * {"": 1, "K": 1e3, "M": 1e6, "B": 1e9}[found.group(2)]


def near(shown, expected, rel=0.06, absolute=1.0):
    """A shown count matches its expected value within the rounding a compact figure carries."""
    return shown is not None and abs(shown - expected) <= max(absolute, rel * abs(expected))


def dollars(micros):
    return None if micros is None else micros / 1e6


MONEY = r"\$([\d,]+(?:\.\d+)?)"
# An estimate under a cent reads "<$0.01", never "$0.00" (hub/ui/src/lib/format.ts formatMoney).
CREDITS_FIGURE = re.compile(r"([\d,.]+[KMB]?) AI credits \(≈ <?" + MONEY + r"\)")
TOKENS_FIGURE = re.compile(r"([\d,.]+[KMB]?) tokens \(≈ <?" + MONEY + r"\)")
HOVER_PARTS = re.compile(MONEY + r" · ([\d,.]+[KMB]?) AI credits · ([\d,.]+[KMB]?) tokens")
ZERO_PART = re.compile(r"\$0\.00\b|(?<![\d.,])0 AI credits|(?<![\d.,])0 tokens")


def bar_percent(utilization, resets_at, now):
    """What a usage bar must read (FR-18): 0 once its reset has passed, else its utilization."""
    if resets_at is not None and resets_at <= now:
        return 0
    return round(float(utilization) * 100)


def self_test():
    cases = [
        (compact(1_800_000) == "1.8M", "compact 1.8M"),
        (compact(340) == "340", "compact 340"),
        (compact(12_400) == "12.4K", "compact 12.4K"),
        (parse_count("1.8M") == 1_800_000, "parse 1.8M"),
        (parse_count("12,345") == 12345, "parse 12,345"),
        (near(parse_count("1.8M"), 1_812_345), "near"),
        (HOVER_PARTS.search("$3.80 · 340 AI credits · 1.8M tokens") is not None, "hover parts"),
        (CREDITS_FIGURE.search("340 AI credits (≈ $3.40)") is not None, "credits figure"),
        (TOKENS_FIGURE.search("1.8M tokens (≈ $2.05)") is not None, "tokens figure"),
        (TOKENS_FIGURE.search("34.5K tokens (≈ <$0.01)") is not None, "tokens figure under a cent"),
        (ZERO_PART.search("≈ $9.25 · 340 AI credits") is None, "no zero part"),
        (ZERO_PART.search("$0.00") is not None and ZERO_PART.search("0 tokens") is not None, "zero part"),
        (ZERO_PART.search("10 tokens") is None, "10 is not 0"),
        (bar_percent(0.8, 100, 200) == 0 and bar_percent(0.47, 300, 200) == 47, "reset to 0"),
    ]
    for ok, name in cases:
        print(f"{'ok  ' if ok else 'FAIL'} {name}")
    return all(ok for ok, _ in cases)


# --------------------------------------------------------------------------- Hub


def api(method, path, body=None, timeout=60):
    data = json.dumps(body).encode() if body is not None else None
    req = urllib.request.Request(HUB + "/api/v1" + path, data,
                                 {"Authorization": "Bearer " + KEY, "Content-Type": "application/json"},
                                 method=method)
    try:
        with urllib.request.urlopen(req, timeout=timeout) as response:
            return response.status, json.loads(response.read() or b"null")
    except urllib.error.HTTPError as exc:
        text = exc.read().decode(errors="replace")[:4000]
        try:
            return exc.code, json.loads(text)
        except ValueError:
            return exc.code, text
    except (urllib.error.URLError, OSError) as exc:
        return 0, str(exc)


def ro(sql, args=()):
    con = sqlite3.connect(f"file:{TRIAL_DB.as_posix()}?mode=ro", uri=True, timeout=30)
    con.row_factory = sqlite3.Row
    try:
        return [dict(r) for r in con.execute(sql, args).fetchall()]
    finally:
        con.close()


def poll(fn, secs=15.0, every=0.5):
    end = time.time() + secs
    while time.time() < end:
        try:
            value = fn()
            if value:
                return value
        except Exception:  # noqa: BLE001 -- a row not yet written, a page mid-render
            pass
        time.sleep(every)
    return None


def start_hub():
    env = {k: v for k, v in os.environ.items()
           if k not in ("HUB_URL", "ANTHROPIC_API_KEY") and not k.startswith("AW_")}
    env["PATH"] = os.pathsep.join(p for p in env.get("PATH", "").split(os.pathsep)
                                  if "tool-server" not in p.replace("\\", "/"))
    env["DATABASE_URL"] = f"sqlite+aiosqlite:///{TRIAL_DB.as_posix()}"
    OUT.mkdir(parents=True, exist_ok=True)
    log = open(OUT / f"hub-{PORT}.log", "w", encoding="utf-8")  # noqa: SIM115 -- the child's stdout
    proc = subprocess.Popen(
        ["py", "-3.11", "-m", "uvicorn", "hub.main:app", "--port", str(PORT), "--host", "127.0.0.1"],
        cwd=str(REPO / "hub"), env=env, stdout=log, stderr=subprocess.STDOUT,
        creationflags=getattr(subprocess, "CREATE_NEW_PROCESS_GROUP", 0) | 0x08000000)
    if not poll(lambda: api("GET", "/projects")[0] == 200, 300, every=1):
        proc.kill()
        raise Setup(f"the trial Hub on :{PORT} did not come up; see {OUT / f'hub-{PORT}.log'}")
    print(f"started the trial Hub on :{PORT} from {REPO / 'hub'} on {TRIAL_DB}", flush=True)
    return proc


def stop_hub(proc):
    if proc is not None:
        subprocess.run(["taskkill", "/PID", str(proc.pid), "/T", "/F"], capture_output=True)


def query(pid, sql):
    """The Dashboards query route, as `run_dashboard_query` runs it. (rows as dicts, error)."""
    code, out = api("POST", f"/projects/{pid}/dashboards/query", {"sql": sql})
    if code != 200 or not isinstance(out, dict) or "rows" not in out:
        return None, f"{code} {str(out)[:300]}"
    cols = out.get("columns") or []
    rows = [r if isinstance(r, dict) else dict(zip(cols, r)) for r in out["rows"]]
    return rows, None


# --------------------------------------------------------------------------- the scenario


def payload():
    def task(agent, checker):
        word = WORDS[agent]
        return {"key": word, "title": f"Add {word}.txt", "requirements": [word], "files": [f"{word}.txt"],
                "description": f"Create the file {word}.txt at the repository root holding the single line "
                               f"`{word}`. Change nothing else.",
                "builder": agent, "checker": checker}
    words = list(WORDS.values())
    return {
        "schema_version": 1, "kind": "change-spec", "title": "Three notes",
        "summary": "Three one-line files, one per harness.", "problem": "The repository has no notes.",
        "scope": {"in_scope": [f"{w}.txt" for w in words], "non_goals": ["Anything else"]},
        "requirements": [{"key": w, "modal": "MUST", "statement": f"The repository MUST hold {w}.txt reading {w}."}
                         for w in words],
        # No acceptance criteria: approval would need each confirmed by an agent's run, and the
        # drive is about what three real turns cost, not about the document.
        "tasks": [task("ClaudeDev", "CopilotDev"), task("CopilotDev", "ClaudeDev"), task("CodexDev", "ClaudeDev")],
        "delivery": {"mode": "flow", "agent": "ClaudeDev", "stop_when_queue_empties": True, "cron": "0 0 1 1 *",
                     "reasons": {"mode": "Three tasks.", "agent": "Each task names its builder."}},
    }


def setup(state):
    root = SCRATCH / "project"
    root.mkdir(parents=True, exist_ok=True)

    def git(*args):
        subprocess.run(["git", "-c", "user.email=d@example.invalid", "-c", "user.name=d", *args],
                       cwd=root, check=True, capture_output=True)
    git("init", "-q", "-b", "main")
    (root / "README.md").write_text("A scratch project for the spend-units drive.\n", encoding="utf-8")
    git("add", "README.md")
    git("commit", "-q", "-m", "seed")
    code, project = api("POST", "/projects/open", {"path": str(root), "name": f"spend-units-{STAMP}"})
    if code not in (200, 201):
        raise Setup(f"open the project: {code} {project}")
    pid = project["id"]
    base = f"/projects/{pid}"
    state.update(pid=pid, base=base)
    api("PATCH", base, {"main_branch": "main"})
    api("PUT", f"{base}/settings", {"allow_agent_jobs": True})
    for agent, cli, model in PROFILES:
        code, runner = api("POST", f"{base}/runners", {"name": f"{cli} {model}", "cli": cli, "model": model})
        if code not in (200, 201):
            raise Setup(f"the {cli} runner on {model} cannot be made: {code} {str(runner)[:300]}")
        code, out = api("POST", f"{base}/agents", {"name": agent, "runner_id": runner["id"]})
        if code not in (200, 201):
            raise Setup(f"agent {agent} ({cli}): {code} {str(out)[:300]}")
    doc = "spec/changes/three-notes/spec.json"
    quoted = urllib.parse.quote(doc)
    for method, path, body in (("POST", f"{base}/project/documents", {"title": "Three notes", "kind": "change-spec", "path": doc}),
                               ("PUT", f"{base}/project/documents/{doc}/content", {"document": payload()})):
        code, out = api(method, path, body)
        if code not in (200, 201):
            raise Setup(f"{method} {path}: {code} {str(out)[:400]}")
    _, read = api("GET", f"{base}/project/spec?path={quoted}")
    code, out = api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                    {"reason": "drive", "approve_anyway": True,
                     "content_version": read.get("content_version") if isinstance(read, dict) else None})
    if code != 200:
        raise Setup(f"approve: {code} {str(out)[:400]}")
    code, out = api("POST", f"{base}/project/documents/build?path={quoted}",
                    {"driver": "flow", "level": "fast", "builders": [a for a, _, _ in PROFILES],
                     "landing": "main", "budget_cap_usd": CAP_USD})
    if code != 200:
        raise Setup(f"build: {code} {str(out)[:400]}")
    build_id = ((out.get("build_outcome") or {}).get("build") or {}).get("id")
    rows = ro("select t.id, t.readable_id, t.spec_task_key, t.loop_id, t.assignee from tasks t join spec_documents d "
              "on d.id=t.spec_document_id where d.project_id=? and d.path=?", (pid, doc))
    tasks = {r["spec_task_key"]: r for r in rows}
    loop = next((r["loop_id"] for r in rows if r["loop_id"]), None)
    job = ro("select job_id from loops where id=?", (loop,))[0]["job_id"] if loop else None
    if not (build_id and job and len(tasks) == 3):
        raise Setup(f"the build runs no flow over all three tasks: build={build_id} job={job} tasks={list(tasks)}")
    state.update(build=build_id, job=job, tasks=tasks)
    print(f"project {pid}, build {build_id} (cap ${CAP_USD:.0f}), job {job}, tasks "
          f"{ {k: v['readable_id'] for k, v in tasks.items()} }", flush=True)


def runs_of(pid, task_id=None):
    sql = "select id, agent, task_id, status, conversation_id, started_at from runs where project_id=?"
    args = [pid]
    if task_id:
        sql += " and task_id=?"
        args.append(task_id)
    return ro(sql + " order by started_at", args)


def busy(pid):
    return [r for r in runs_of(pid) if r["status"] in ("running", "queued", "starting")]


def status_of(task_id):
    return ro("select status from tasks where id=?", (task_id,))[0]["status"]


DONE = ("completed", "under_review", "approved")


def run_build(state):
    pid, base, job, tasks = state["pid"], state["base"], state["job"], state["tasks"]
    end = time.time() + TURN_WAIT
    while time.time() < end:
        if all(status_of(t["id"]) in DONE for t in tasks.values()) and not busy(pid):
            break
        if not busy(pid):
            code, out = api("POST", f"{base}/jobs/{job}/run")
            print(f"  fired {job}: {code} {str(out)[:160]}", flush=True)
            time.sleep(20)
        time.sleep(5)
    for word, t in tasks.items():
        status = status_of(t["id"])
        if status not in DONE:
            failed = [r for r in runs_of(pid, t["id"]) if r["status"] not in ("completed", "running")]
            why = ro("select error from runs where id=?", (failed[-1]["id"],))[0]["error"] if failed else "no run"
            raise Setup(f"the {word} harness did not finish {t['readable_id']} within {TURN_WAIT}s "
                        f"(status {status}; last failed run: {str(why)[:300]})")
    for word, t in tasks.items():
        if not ro("select 1 from turn_usage u join runs r on r.id=u.run_id where r.task_id=?", (t["id"],)):
            raise Setup(f"the {word} harness's run of {t['readable_id']} recorded no turn_usage reading")
    code, _ = api("POST", f"{base}/project/builds/{state['build']}/stop")
    print(f"all three tasks done; stopped build {state['build']}: {code}", flush=True)


# --------------------------------------------------------------------------- reads


def spend_of(obj):
    if not isinstance(obj, dict):
        return None
    for holder in (obj, obj.get("build"), obj.get("totals"), obj.get("summary")):
        if isinstance(holder, dict) and isinstance(holder.get("spend"), dict):
            return holder["spend"]
    return None


def part(spend, runner):
    return next((p for p in (spend or {}).get("parts") or [] if p.get("runner") == runner), None)


def task_turns(state, word):
    """The turn_usage rows of a task's runs, as the Dashboards query route returns them."""
    task_id = state["tasks"][word]["id"]
    rows, error = query(state["pid"],
                        "select u.runner, u.model, u.input_tokens, u.cache_read_tokens, u.output_tokens, "
                        "u.reasoning_tokens, u.total_tokens, u.ai_nano_aiu, u.api_equivalent_usd_micros, "
                        "u.estimated_usd_micros, u.price_ref, u.billing from turn_usage u join runs r "
                        f"on r.id = u.run_id where r.task_id = '{task_id}'")
    return rows, error


def oracle_task_spend(read, task_id):
    for t in (read or {}).get("tasks") or []:
        if t.get("id") == task_id or (t.get("task") or {}).get("id") == task_id:
            return spend_of(t)
    return None


def pricing_module():
    sys.path.insert(0, str(REPO / "hub"))
    try:
        import hub.pricing as pricing  # noqa: PLC0415 -- the price table this branch ships
        return pricing, None
    except Exception as exc:  # noqa: BLE001 -- absent before the build
        return None, f"hub/hub/pricing.py cannot be imported: {exc!r}"


# --------------------------------------------------------------------------- the page


def new_page(browser, pid, width=1440, height=940):
    context = browser.new_context(viewport={"width": width, "height": height})
    context.add_init_script(
        "try { sessionStorage.setItem('agentweave-session', JSON.stringify({apiKey: %s, hubUrl: %s}));"
        "localStorage.setItem('agentweave-selected-project', %s); } catch (e) {}"
        % (json.dumps(KEY), json.dumps(HUB), json.dumps(pid)))
    return context.new_page()


def shot(page, name):
    OUT.mkdir(parents=True, exist_ok=True)
    try:
        page.screenshot(path=str(OUT / f"{name}.png"), full_page=True)
    except Exception:  # noqa: BLE001 -- a screenshot is evidence, not a step
        pass


def hover_text(page, locator):
    """What hovering `locator` shows: a visible tooltip's text, else the element's title."""
    if not locator.count():
        return None
    try:
        locator.first.hover()
        page.wait_for_timeout(600)
    except Exception:  # noqa: BLE001 -- reported as no hover text
        return None
    tips = page.locator("[role=tooltip]:visible")
    if tips.count():
        return " | ".join(tips.nth(i).inner_text() for i in range(tips.count()))
    return locator.first.get_attribute("title")


def body_text(page):
    try:
        return page.locator("body").inner_text()
    except Exception:  # noqa: BLE001
        return ""


def screens(browser, state):
    """Open the three screens once; every UI check reads what they hold."""
    pid, build = state["pid"], state["build"]
    seen = {}
    page = new_page(browser, pid)
    page.goto(f"{HUB}/?project={pid}&tab=spec&view=build&focus={build}", wait_until="domcontentloaded")
    poll(lambda: page.locator("[data-testid=build-view]").count(), 30)
    page.wait_for_timeout(1500)
    cost = page.locator("[data-testid=build-cost]")
    seen["build_cost"] = cost.first.inner_text() if cost.count() else None
    seen["build_hover"] = hover_text(page, cost)
    # SpendFigure carries the one-line parts summary ("$3.80 · 340 AI credits · 1.8M tokens") as its
    # accessible name; its visible popover lists the same parts one row per harness (SSEHS-6).
    figure = page.locator("[data-testid=build-cost] [data-testid=spend-figure]")
    seen["build_label"] = figure.first.get_attribute("aria-label") if figure.count() else None
    for word, t in state["tasks"].items():
        row = page.locator(f"li#build-task-{t['id']}")
        seen[f"row_{word}"] = row.first.inner_text() if row.count() else None
    seen["build_text"] = body_text(page)
    shot(page, "build-view")
    page.context.close()

    page = new_page(browser, pid)
    page.goto(f"{HUB}/?project={pid}&tab=overview", wait_until="domcontentloaded")
    page.wait_for_timeout(4000)
    seen["overview_text"] = body_text(page)
    shot(page, "overview")
    page.context.close()

    claude = next((r for r in runs_of(pid, state["tasks"]["claude"]["id"]) if r["conversation_id"]), None)
    seen["conversation"] = claude["conversation_id"] if claude else None
    if claude:
        page = new_page(browser, pid)
        page.goto(f"{HUB}/?project={pid}&agent=ClaudeDev&conversation={claude['conversation_id']}",
                  wait_until="domcontentloaded")
        poll(lambda: page.locator("[data-testid=context-usage]").count(), 30)
        seen["context_hover"] = hover_text(page, page.locator("[data-testid=context-usage]"))
        shot(page, "context-hover")
        seen["conversation_text"] = body_text(page)
        page.context.close()
    state["seen"] = seen


# --------------------------------------------------------------------------- the checks


def check_build_total(state):
    key = "build-total"
    read, seen = state["read"], state["seen"]
    spend = spend_of(read)
    if spend is None:
        return record(key, False, f"the build read carries no spend object (keys: {sorted((read or {}).keys())[:12]})")
    problems = []
    if not spend.get("approximate"):
        problems.append("spend.approximate is not true")
    if not spend.get("usd_micros"):
        problems.append(f"spend.usd_micros is {spend.get('usd_micros')!r}")
    shown = seen.get("build_cost") or ""
    if not re.match(r"\s*≈\s*\$", shown):
        problems.append(f"the build view's total reads {shown!r}, not '≈ $…'")
    expected = dollars(spend.get("usd_micros"))
    found = re.search(MONEY, shown)
    if expected and (not found or abs(float(found.group(1).replace(",", "")) - expected) > 0.011):
        problems.append(f"shown {shown!r} is not the read's ${expected:.2f}")
    return record(key, not problems, "; ".join(problems) or f"reads {shown!r}, spend ${expected:.4f} approximate")


def check_hover_parts(state):
    key = "build-hover-parts"
    spend, hover = spend_of(state["read"]), state["seen"].get("build_hover") or ""
    problems = []
    runners = sorted(p.get("runner") for p in (spend or {}).get("parts") or [])
    if runners != ["claude", "codex", "copilot"]:
        problems.append(f"spend.parts names {runners}, not claude, copilot and codex")
    label = state["seen"].get("build_label") or ""
    found = HOVER_PARTS.search(hover) or HOVER_PARTS.search(label)
    if not found:
        problems.append(f"neither the total's hover {hover[:200]!r} nor its accessible name {label[:200]!r} "
                        "reads '$… · N AI credits · N tokens'")
    elif not (("$" + found.group(1)) in hover and f"{found.group(2)} AI credits" in hover
              and f"{found.group(3)} tokens" in hover):
        problems.append(f"the visible hover {hover[:200]!r} does not list each part of {found.group(0)!r}")
    if ZERO_PART.search(hover):
        problems.append(f"the hover prints a zero part: {hover[:200]!r}")
    if found and spend:
        claude, copilot, codex = part(spend, "claude"), part(spend, "copilot"), part(spend, "codex")
        if claude and abs(float(found.group(1)) - (dollars(claude.get("usd_micros")) or 0)) > 0.011:
            problems.append(f"hover's ${found.group(1)} is not Claude's part")
        if copilot and not near(parse_count(found.group(2)), (copilot.get("ai_nano_aiu") or 0) / 1e9):
            problems.append(f"hover's {found.group(2)} AI credits is not Copilot's part")
        if codex and not near(parse_count(found.group(3)), ((codex.get("tokens") or {}).get("total") or 0)):
            problems.append(f"hover's {found.group(3)} tokens is not Codex's part")
    return record(key, not problems, "; ".join(problems) or f"hover reads {found.group(0)!r}")


def check_copilot(state):
    key = "copilot-task-figure"
    rows, error = task_turns(state, "copilot")
    problems = []
    if error:
        problems.append(f"the turn_usage query with estimated_usd_micros/price_ref/billing failed: {error}")
        rows = []
    nano = sum(r.get("ai_nano_aiu") or 0 for r in rows)
    if rows and not nano:
        problems.append("the Copilot turns recorded no ai_nano_aiu")
    for r in rows:
        if r.get("ai_nano_aiu"):
            want = r["ai_nano_aiu"] / 1e5  # nano-AIU / 1e9 credits x $0.01 x 1e6 micros
            if r.get("estimated_usd_micros") is None or abs(r["estimated_usd_micros"] - want) > 1:
                problems.append(f"a turn of {r['ai_nano_aiu']} nano-AIU stores estimate {r.get('estimated_usd_micros')!r}, "
                                f"not {want:.0f} micros")
            if r.get("price_ref") != "copilot-credit:0.01":
                problems.append(f"price_ref {r.get('price_ref')!r}, not 'copilot-credit:0.01'")
    spend = oracle_task_spend(state["read"], state["tasks"]["copilot"]["id"])
    if part(spend, "copilot") is None:
        problems.append("the build read's Copilot task carries no spend with a copilot part")
    shown = state["seen"].get("row_copilot") or ""
    found = CREDITS_FIGURE.search(shown)
    if not found:
        problems.append(f"the Copilot task row reads {shown[:160]!r}, with no 'N AI credits (≈ $x)'")
    elif nano and not near(parse_count(found.group(1)), nano / 1e9):
        problems.append(f"its {found.group(1)} AI credits is not the recorded {nano / 1e9:.2f}")
    return record(key, not problems, "; ".join(problems) or f"reads {found.group(0)!r}")


def check_codex(state):
    key = "codex-task-figure"
    rows, error = task_turns(state, "codex")
    problems = []
    pricing, why = pricing_module()
    if why:
        problems.append(why)
    if error:
        problems.append(f"the turn_usage query with estimated_usd_micros/price_ref/billing failed: {error}")
        rows = []
    total = 0
    for r in rows:
        total += r.get("total_tokens") or ((r.get("input_tokens") or 0) + (r.get("output_tokens") or 0))
        price = getattr(pricing, "CODEX_PRICES", {}).get(r.get("model")) if pricing else None
        if pricing and price is None:
            problems.append(f"the price table has no entry for the Codex turn's model {r.get('model')!r}")
            continue
        if price is not None:
            cached = r.get("cache_read_tokens") or 0
            want = ((r.get("input_tokens") or 0) - cached) * price.input_per_mtok_usd \
                + cached * price.cached_input_per_mtok_usd + (r.get("output_tokens") or 0) * price.output_per_mtok_usd
            if r.get("estimated_usd_micros") is None or abs(r["estimated_usd_micros"] - want) > 1:
                problems.append(f"a Codex turn stores estimate {r.get('estimated_usd_micros')!r}, not {want:.0f} micros")
            if not str(r.get("price_ref") or "").endswith(f":{r.get('model')}"):
                problems.append(f"price_ref {r.get('price_ref')!r} does not name {r.get('model')!r}")
    if rows and not total:
        problems.append("the Codex turns recorded no tokens")
    spend = oracle_task_spend(state["read"], state["tasks"]["codex"]["id"])
    codex = part(spend, "codex")
    if codex is None or not (codex.get("tokens") or {}).get("total"):
        problems.append("the build read's Codex task carries no spend with a codex part and its tokens")
    shown = state["seen"].get("row_codex") or ""
    found = TOKENS_FIGURE.search(shown)
    if not found:
        problems.append(f"the Codex task row reads {shown[:160]!r}, with no 'N tokens (≈ $x)'")
    elif total and not near(parse_count(found.group(1)), total):
        problems.append(f"its {found.group(1)} tokens is not the recorded {total} ({compact(total)})")
    return record(key, not problems, "; ".join(problems) or f"reads {found.group(0)!r}")


def check_claude(state):
    key = "claude-task-approx"
    rows, error = task_turns(state, "claude")
    problems = []
    if error:
        problems.append(f"the turn_usage query with billing failed: {error}")
        rows = []
    billing = sorted({str(r.get("billing")) for r in rows})
    if rows and billing != ["subscription"]:
        problems.append(f"the subscription Claude turns record billing {billing}, not subscription")
    spend = oracle_task_spend(state["read"], state["tasks"]["claude"]["id"])
    claude = part(spend, "claude")
    if claude is None or not claude.get("approximate"):
        problems.append(f"the build read's Claude task part is {claude!r}, not approximate")
    shown = state["seen"].get("row_claude") or ""
    if not re.search(r"≈\s*\$[\d.]+", shown):
        problems.append(f"the Claude task row reads {shown[:160]!r}, with no '≈ $x'")
    return record(key, not problems, "; ".join(problems) or f"billing subscription; row {shown[:80]!r}")


def newest_reading():
    """The newest Claude turn_usage row Hub-wide whose allowance carries unifiedWindows (D5)."""
    rows = ro("select allowance, observed_at, project_id from turn_usage where runner='claude' "
              "and allowance like '%unifiedWindows%' order by observed_at desc limit 1")
    if not rows:
        return None
    windows = json.loads(rows[0]["allowance"])["unifiedWindows"]
    return {"observed_at": rows[0]["observed_at"], "project_id": rows[0]["project_id"],
            "five_hour": windows.get("five_hour"), "seven_day": windows.get("seven_day")}


def epoch(value):
    if value is None:
        return None
    if isinstance(value, (int, float)):
        return float(value)
    when = dt.datetime.fromisoformat(str(value).replace("Z", "+00:00"))
    return (when if when.tzinfo else when.replace(tzinfo=dt.timezone.utc)).timestamp()


def expected_bars(reading):
    now = time.time()
    return {name: bar_percent(reading[name]["utilization"], reading[name].get("resetsAt"), now)
            for name in ("five_hour", "seven_day")}


def bars_in(text):
    """The percentages printed beside '5-hour' and '7-day' in a text, or None for one missing."""
    out = {}
    for name, label in (("five_hour", r"5-hour"), ("seven_day", r"7-day")):
        found = re.search(label + r"[^%\d]{0,40}(\d{1,3})\s*%", text or "")
        out[name] = int(found.group(1)) if found else None
    return out


def check_context(state):
    key = "context-hover-bars"
    reading = newest_reading()
    if reading is None:
        raise Setup("no Claude turn on the Hub carries unifiedWindows: the subscription reading did not arrive")
    want = expected_bars(reading)
    problems = []
    code, out = api("GET", "/usage-windows")
    got = (out or {}).get("reading") if code == 200 and isinstance(out, dict) else None
    if got is None:
        problems.append(f"GET /api/v1/usage-windows answered {code} {str(out)[:160]}")
    else:
        for name in ("five_hour", "seven_day"):
            w = got.get(name) or {}
            if abs(float(w.get("utilization", -1)) - float(reading[name]["utilization"])) > 1e-9:
                problems.append(f"{name} utilization {w.get('utilization')!r} is not the newest reading's "
                                f"{reading[name]['utilization']}")
            if epoch(w.get("resets_at")) != float(reading[name]["resetsAt"]):
                problems.append(f"{name} resets_at {w.get('resets_at')!r} is not {reading[name]['resetsAt']}")
        if got.get("source_project_id") != reading["project_id"]:
            problems.append(f"source_project_id {got.get('source_project_id')!r} is not {reading['project_id']!r}")
    conversation = state["seen"].get("conversation")
    if not conversation:
        raise Setup("the Claude task's run has no conversation to open")
    # The conversation route's ConversationResponse carries claude_billing (hub/hub/api/v1/agent_chat.py).
    _, listed = api("GET", f"/projects/{state['pid']}/agent/ClaudeDev/conversations")
    conversations = listed if isinstance(listed, list) else []
    row = next((c for c in conversations if isinstance(c, dict) and c.get("id") == conversation), None)
    billing = (row or {}).get("claude_billing")
    if billing not in ("subscription", "overage"):
        problems.append(f"the conversation read's claude_billing is {billing!r}, not subscription")
    hover = state["seen"].get("context_hover") or ""
    shown = bars_in(hover)
    if shown != want:
        problems.append(f"the context hover shows {shown} (hover {hover[:160]!r}), not the newest reading's {want}")
    return record(key, not problems, "; ".join(problems) or f"hover bars {shown} equal the newest reading")


def check_overview(state):
    key = "overview-bars"
    reading = newest_reading()
    if reading is None:
        raise Setup("no Claude turn on the Hub carries unifiedWindows")
    want, shown = expected_bars(reading), bars_in(state["seen"].get("overview_text"))
    return record(key, shown == want, f"the Overview shows {shown}, the newest reading is {want}")


def check_dashboard(state):
    key = "dashboard-example"
    sys.path.insert(0, str(REPO / "hub"))
    import hub.data_notes as notes  # noqa: PLC0415 -- the note this branch ships

    example = next((sql for _, q, sql in notes.EXAMPLES if "cost per task by model" in q.lower()), None)
    if example is None:
        return record(key, False, "hub/hub/data_notes.py EXAMPLES holds no 'cost per task by model' example")
    rows, error = query(state["pid"], example)
    if error:
        return record(key, False, f"the worked example fails in Dashboards: {error}")
    models = {r["model"] for r in ro("select distinct u.model from turn_usage u join runs r on r.id=u.run_id "
                                     "where r.project_id=? and u.model is not null", (state["pid"],))}
    problems = []
    if len(rows) != len(models):
        problems.append(f"{len(rows)} rows for {len(models)} models {sorted(models)}")
    for r in rows:
        money = [v for k, v in r.items() if re.search(r"usd|\$|cost|dollar", k, re.I)]
        if not money or any(v is None for v in money):
            problems.append(f"row {r} has no non-null dollar figure")
    return record(key, not problems, "; ".join(problems) or f"{len(rows)} rows, one per model, each priced")


def check_no_zero(state):
    key = "no-zero-dollars"
    seen = state["seen"]
    hits = [name for name in ("build_text", "overview_text", "conversation_text", "build_hover", "context_hover")
            if "$0.00" in (seen.get(name) or "")]
    spend = spend_of(state["read"])
    zero_parts = [p.get("runner") for p in (spend or {}).get("parts") or []
                  if not (p.get("usd_micros") or p.get("ai_nano_aiu") or (p.get("tokens") or {}).get("total"))]
    problems = []
    if hits:
        problems.append(f"$0.00 printed on {hits}")
    if zero_parts:
        problems.append(f"spend parts with nothing recorded: {zero_parts}")
    if spend is None:
        problems.append("no spend object to hold to the no-zero rule")
    return record(key, not problems, "; ".join(problems) or "no $0.00 and no empty part on any screen")


STEPS = {"build-total": check_build_total, "build-hover-parts": check_hover_parts,
         "copilot-task-figure": check_copilot, "codex-task-figure": check_codex,
         "claude-task-approx": check_claude, "context-hover-bars": check_context,
         "overview-bars": check_overview, "dashboard-example": check_dashboard,
         "no-zero-dollars": check_no_zero}


def guarded(key, fn, *args):
    try:
        fn(*args)
    except Setup as exc:
        print(f"SETUP {key}: {exc}", flush=True)
        checks.setdefault(key, (False, False, f"not reached: {exc}"))
    except Exception as exc:  # noqa: BLE001 -- a step that broke before its assertion
        print(f"BROKE {key}: {exc!r}", flush=True)
        checks.setdefault(key, (False, False, f"broke before its assertion: {str(exc)[:240]}"))


# --------------------------------------------------------------------------- main


def main():
    global HUB, KEY
    parser = argparse.ArgumentParser()
    parser.add_argument("--self-test", action="store_true", help="the drive's own logic only; no Hub")
    parser.add_argument("--key", default="", help="an operator key (default: the trial bootstrap key)")
    parser.add_argument("--keep", action="store_true", help="keep the scratch repository")
    args = parser.parse_args()
    if args.self_test:
        sys.exit(0 if self_test() else 1)

    HUB = f"http://127.0.0.1:{PORT}"
    KEY = args.key or (TRIAL / "bootstrap-key.txt").read_text(encoding="utf-8").strip()
    SCRATCH.mkdir(parents=True, exist_ok=True)
    proc, state, setup_error = None, {}, None
    try:
        if api("GET", "/projects")[0] == 0:
            proc = start_hub()
        else:
            print(f"using the Hub already answering on :{PORT} (it must run this branch from source)", flush=True)
        if api("GET", "/projects")[0] != 200:
            raise Setup("the trial key is refused by the Hub on :8010")
        setup(state)
        run_build(state)
        code, state["read"] = api("GET", f"{state['base']}/project/builds/{state['build']}/tasks")
        if code != 200:
            raise Setup(f"the build read answered {code}")
        from playwright.sync_api import sync_playwright

        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            try:
                screens(browser, state)
            finally:
                browser.close()
        for key in ORDER:
            guarded(key, STEPS[key], state)
        OUT.mkdir(parents=True, exist_ok=True)
        (OUT / "checks.json").write_text(json.dumps({"checks": checks, "state": {
            k: v for k, v in state.items() if k in ("pid", "build", "tasks", "seen")}}, indent=1, default=str),
            encoding="utf-8")
    except Setup as exc:
        setup_error = str(exc)
        print(f"SETUP: {exc}", flush=True)
    finally:
        if state.get("build") and state.get("base"):
            api("POST", f"{state['base']}/project/builds/{state['build']}/stop")
        stop_hub(proc)
        if not args.keep:
            for _ in range(5):
                time.sleep(3)
                shutil.rmtree(SCRATCH, ignore_errors=True)
                if not SCRATCH.exists():
                    break
            else:
                print(f"left behind (delete by hand): {SCRATCH}")
    print("\n== drive_baseline")
    failed = False
    for key in ORDER:
        reached, failed_here, detail = checks.get(key, (False, False, setup_error or "not run"))
        failed = failed or failed_here or not reached
        print(f"check {key}: reached={'yes' if reached else 'no'} "
              f"failed_at_assertion={'yes' if failed_here else 'no'} -- {detail}")
    print(f"output: {OUT}")
    sys.exit(1 if failed or setup_error else 0)


if __name__ == "__main__":
    main()
