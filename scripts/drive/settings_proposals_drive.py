"""Acceptance drive for `agents-propose-settings-changes-the-operator-edits-and-applies` (APSCO-1):
criterion `drive-propose-edit-apply` of FR-1, written before anything is built. APSCO-5 runs it green.

Drives the trial Hub (:8010) with a real browser and a real Haiku agent; it never drives :8000 and
refuses it. The Hub must already be running and serving the built UI (`hub/hub/static/ui`, or this
checkout's, see --ui); the drive neither starts nor restarts one.

Seeding: a scratch project (a fresh git directory under the temp folder, registered with
`POST /projects/open`) whose settings hold one check, `unit-tests`, with timeout_seconds 120, and
`generated_files` unset; a Haiku runner (reused if the project has one) and an agent `proposer` on
it. The scratch project is left in the Hub, named `aw-sprop-drive-<time>`; it costs one or two Haiku
turns per run.

The steps, in order. After seed and ask every one runs, whether or not the one before passed, so a
baseline names each check's own failure:
  health         GET /health on the Hub answers.
  seed           the project, its check and its agent exist; the settings read 120 and unset.
  ask            the operator's message is accepted (POST /agent/trigger) into a conversation.
  proposal-open  within 180 s, polled every 5 s, GET /settings-proposals lists an open proposal from
                 the agent. None: fails naming that the agent did not call propose_settings_change.
  in-conversation the card (`settings-proposal`, data-proposal-id) is in the conversation timeline.
  in-overview    the same proposal is in Overview's list (`settings-proposals`).
  badge-one      the Overview tab's badge reads 1. All three are read before anything is pressed.
  edit-apply     in Overview: the timeout row is edited to 240, the generated-files row is removed,
                 Apply is pressed.
  settings       the project's settings read timeout 240 and generated_files still unset.
  shows-applied  the card shows applied with who and when, in the conversation and on Overview, and
                 the badge is gone.
  agent-answers  the operator asks whether the change was applied; the agent's answer names 240
                 (it reads that with read_settings).

The page contract it probes is the design's: `settings-proposal` (data-status, data-proposal-id),
`settings-proposal-row` (data-setting), `settings-proposal-apply`, `settings-proposals`, and the
tab `project-tab-overview` whose `.aw-topbar-tab-count` holds the badge. Settings are addressed
`project.checks.unit-tests.timeout_seconds` and `project.generated_files` (design D2).

Prints one line per criterion check in the `drive_baseline` shape (health, seed and ask are
preconditions and print as `setup <key>: ok|FAILED -- ...` lines):
    check <key>: reached=<yes|no> failed_at_assertion=<yes|no> -- <detail>
and exits 1 if any failed (with --assert). Screenshots go to testbed/ui-judge/settings-proposals/drive/.

    py -3.11 scripts/drive/settings_proposals_drive.py --assert
"""

import argparse
import json
import pathlib
import re
import subprocess
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request

sys.stdout.reconfigure(encoding="utf-8")

REPO = pathlib.Path(__file__).resolve().parents[2]
OUT = REPO / "testbed" / "ui-judge" / "settings-proposals" / "drive"
TRIAL = pathlib.Path.home() / ".agentweave" / "hub" / "profiles" / "trial"
HAIKU = "claude-haiku-4-5-20251001"
AGENT = "proposer"
CHECK = "unit-tests"
TIMEOUT_SETTING = f"project.checks.{CHECK}.timeout_seconds"
GENERATED_SETTING = "project.generated_files"
POLL_EVERY = 5
POLL_FOR = 180
ANSWER_FOR = 180
SETUP = ("health", "seed", "ask")  # preconditions, reported as `setup` lines, not criterion checks
ORDER = [
    "health",
    "seed",
    "ask",
    "proposal-open",
    "in-conversation",
    "in-overview",
    "badge-one",
    "edit-apply",
    "settings",
    "shows-applied",
    "agent-answers",
]
ASK = (
    f"Please propose a settings change for me, using your propose_settings_change tool: set the "
    f"timeout of the check named {CHECK} to 300 seconds, and declare dist/** as generated files. "
    "Give each setting a one-line purpose. Do not apply anything; I will review it."
)
ASK_APPLIED = (
    "Was that settings change applied? Read the project's settings with your read_settings tool "
    f"and tell me what the timeout of the {CHECK} check is now, as a number of seconds."
)

checks = {}  # key -> (reached, failed, detail)


class Stop(Exception):
    """A step failed in a way that leaves the later ones nothing to stand on."""


def record(key, reached, ok, detail):
    checks[key] = (reached, not ok, detail)
    print(f"{'PASS' if ok else 'FAIL'} {key} -- {detail}", flush=True)


class Hub:
    def __init__(self, url, key):
        self.url, self.key = url.rstrip("/"), key
        self.pid = None

    @property
    def base(self):
        return f"/projects/{self.pid}"

    def call(self, method, path, body=None, timeout=90):
        data = json.dumps(body).encode() if body is not None else None
        headers = {"Authorization": "Bearer " + self.key, "Content-Type": "application/json"}
        request = urllib.request.Request(self.url + "/api/v1" + path, data, headers, method=method)
        try:
            with urllib.request.urlopen(request, timeout=timeout) as response:
                return response.status, json.loads(response.read() or b"null")
        except urllib.error.HTTPError as exc:
            text = exc.read().decode(errors="replace")[:2000]
            try:
                return exc.code, json.loads(text)
            except ValueError:
                return exc.code, text
        except (urllib.error.URLError, OSError) as exc:
            return 0, str(exc)

    def settings(self):
        code, out = self.call("GET", f"{self.base}/settings")
        if code != 200:
            raise Stop(f"GET settings: {code} {str(out)[:300]}")
        return out

    def proposals(self, status="open"):
        """`(code, proposals)`: the route's rows, or [] where the route is not there."""
        code, out = self.call("GET", f"{self.base}/settings-proposals?status={status}")
        rows = out.get("proposals", []) if code == 200 and isinstance(out, dict) else []
        return code, rows


def poll(predicate, seconds, every=1.0):
    end = time.time() + seconds
    while True:
        got = predicate()
        if got:
            return got
        if time.time() + every > end:
            return None
        time.sleep(every)


def check_of(settings):
    return next((c for c in settings.get("checks") or [] if c.get("name") == CHECK), None)


# --------------------------------------------------------------------------- seeding


def seed(hub):
    name = "aw-sprop-drive-" + time.strftime("%m%d-%H%M%S")
    path = pathlib.Path(tempfile.mkdtemp(prefix=name + "-")).resolve()
    subprocess.run(["git", "init", "-q", str(path)], check=True)
    subprocess.run(["git", "-C", str(path), "-c", "user.name=drive", "-c", "user.email=drive@example.invalid",
                    "commit", "-q", "--allow-empty", "-m", "scratch"], check=True)
    code, out = hub.call("POST", "/projects/open", {"path": str(path), "name": name})
    if code not in (200, 201):
        raise Stop(f"create the scratch project: {code} {str(out)[:300]}")
    hub.pid = out["id"]
    settings = hub.settings()
    settings["checks"] = [{"name": CHECK, "command": "echo ok", "timeout_seconds": 120}]
    settings["generated_files"] = None
    code, out = hub.call("PUT", f"{hub.base}/settings", settings)
    if code != 200:
        raise Stop(f"save the check: {code} {str(out)[:400]}")
    code, out = hub.call("GET", f"{hub.base}/runners")
    runner = next(
        (r for r in (out if isinstance(out, list) else (out or {}).get("runners", []))
         if r.get("cli") == "claude" and "haiku" in str(r.get("model") or "").lower()),
        None,
    ) if code == 200 else None
    if runner is None:
        code, runner = hub.call("POST", f"{hub.base}/runners", {"name": "Haiku (settings-proposals drive)", "cli": "claude", "model": HAIKU})
        if code not in (200, 201):
            raise Stop(f"create a Haiku runner: {code} {str(runner)[:300]}")
    code, out = hub.call("POST", f"{hub.base}/agents", {"name": AGENT, "runner_id": runner["id"]})
    if code not in (200, 201):
        raise Stop(f"create the agent: {code} {str(out)[:300]}")
    now = hub.settings()
    found = check_of(now)
    if not found or found.get("timeout_seconds") != 120 or now.get("generated_files"):
        raise Stop(f"seed did not hold: check={found} generated_files={now.get('generated_files')}")
    return f"{name} ({hub.pid}); {CHECK} timeout 120, generated_files unset; agent {AGENT} on {runner['id']}"


def ask(hub, message, conversation_id=None):
    body = {"agent": AGENT, "message": message}
    if conversation_id:
        body["conversation_id"] = conversation_id
    code, out = hub.call("POST", f"{hub.base}/agent/trigger", body)
    if code not in (200, 201, 202) or not isinstance(out, dict) or not out.get("conversation_id"):
        raise Stop(f"POST /agent/trigger: {code} {str(out)[:300]}")
    return out["conversation_id"]


def agent_texts(hub, conversation_id):
    code, out = hub.call("GET", f"{hub.base}/agent/{AGENT}/chat/{conversation_id}")
    if code != 200:
        return []
    return [str(e.get("content") or "") for e in out.get("entries", []) if e.get("kind") == "agent_output" and e.get("output_kind") == "text"]


# --------------------------------------------------------------------------- browser


def new_page(browser, hub):
    context = browser.new_context(viewport={"width": 1440, "height": 940})
    context.add_init_script(
        "try { sessionStorage.setItem('agentweave-session', JSON.stringify({apiKey: %s, hubUrl: %s}));"
        "localStorage.setItem('agentweave-selected-project', %s); } catch (e) {}"
        % (json.dumps(hub.key), json.dumps(hub.url), json.dumps(hub.pid))
    )
    return context.new_page()


def go(page, hub, **params):
    query = urllib.parse.urlencode({"project": hub.pid, **params})
    page.goto(f"{hub.url}/?{query}", wait_until="domcontentloaded", timeout=60000)


def shot(page, name):
    OUT.mkdir(parents=True, exist_ok=True)
    page.screenshot(path=str(OUT / f"{name}.png"))


def card(page, proposal_id=None):
    """The card for one proposal, or any settings-proposal card when none was ever created."""
    pick = f'[data-proposal-id="{proposal_id}"]' if proposal_id else ""
    return page.locator(f'[data-testid="settings-proposal"]{pick}')


def see(page, proposal_id=None, seconds=30):
    try:
        card(page, proposal_id).first.wait_for(state="visible", timeout=seconds * 1000)
        return True
    except Exception:  # noqa: BLE001 -- not there is the answer
        return False


def badge(page, seconds=30):
    """The Overview tab's badge text, or None when the tab shows none. The top bar draws only once
    the project list has loaded, which can come seconds after Overview's cards, so wait for the tab
    itself first: reading before it exists would see no badge on a page that has one."""
    page.locator('[data-testid="project-tab-overview"]').first.wait_for(state="visible", timeout=seconds * 1000)
    tab = page.locator('[data-testid="project-tab-overview"] .aw-topbar-tab-count')
    return tab.first.inner_text().strip() if tab.count() else None


# --------------------------------------------------------------------------- the drive


def drive(hub, browser, args):
    """Seed and ask are setup: if they fail nothing can be judged. Every step after them runs even
    when the one before failed, so a baseline on code without the feature shows each check failing
    at its own assertion (a step with nothing to act on fails naming what is missing)."""
    ctx = {"proposal": None, "pages": {}}

    def step(key, fn, fatal=False):
        try:
            ok, detail = fn()
        except Stop as exc:
            record(key, True, False, str(exc))
            if fatal:
                raise
            return
        except Exception as exc:  # noqa: BLE001 -- a broken step must not hide the others' report
            record(key, not fatal, False, f"{type(exc).__name__}: {str(exc)[:300]}")
            if fatal:
                raise Stop(key) from exc
            return
        record(key, True, ok, detail)
        if fatal and not ok:
            raise Stop(f"{key} failed")

    def page_for(which):
        """One page per place, opened when first needed and kept for the steps that follow."""
        if which not in ctx["pages"]:
            page = ctx["pages"][which] = new_page(browser, hub)
            if which == "conversation":
                go(page, hub, agent=AGENT, conversation=ctx["conv"])
            else:
                go(page, hub, tab="overview")
        return ctx["pages"][which]

    def proposal_id():
        return (ctx["proposal"] or {}).get("id")

    def wait_seconds():
        return 30 if proposal_id() else 8

    def s_seed():
        return True, seed(hub)

    def s_ask():
        ctx["conv"] = ask(hub, ASK)
        return True, f"asked {AGENT} in conversation {ctx['conv']}"

    def s_proposal():
        seen_codes = []

        def found():
            code, rows = hub.proposals("open")
            seen_codes.append(code)
            return next((p for p in rows if p.get("from_agent") == AGENT), None)

        proposal = poll(found, POLL_FOR, POLL_EVERY)
        if proposal is None:
            note = "" if 200 in seen_codes else f" (GET /settings-proposals answered {seen_codes[-1:]} -- the route is not there either)"
            return False, f"no open proposal from {AGENT} within {POLL_FOR} s: the agent did not call propose_settings_change{note}"
        ctx["proposal"] = proposal
        settings = sorted(e["setting"] for e in proposal["entries"])
        want = sorted([TIMEOUT_SETTING, GENERATED_SETTING])
        return settings == want, f"{proposal['id']} names {settings}" + ("" if settings == want else f", wanted {want}")

    def s_conversation():
        page = page_for("conversation")
        here = see(page, proposal_id(), seconds=wait_seconds())
        shot(page, "conversation-open")
        return here, "the card is in the conversation timeline" if here else "the proposal is missing from the conversation timeline"

    def s_overview():
        page = page_for("overview")
        here = see(page, proposal_id(), seconds=wait_seconds())
        list_here = page.locator('[data-testid="settings-proposals"]').count() > 0
        shot(page, "overview-open")
        if not (here and list_here):
            return False, "the proposal is missing from Overview's list"
        return True, "the card is in Overview's list"

    def s_badge():
        got = badge(page_for("overview"))
        return got == "1", f"the Overview badge reads {got!r}, wanted '1'"

    def s_edit():
        page = page_for("overview")
        if not see(page, proposal_id(), seconds=5):
            return False, "no card to edit on Overview"
        mine = card(page, proposal_id()).first
        timeout_input = mine.locator(f'[data-testid="settings-proposal-row"][data-setting="{TIMEOUT_SETTING}"] input.aw-sprop-input')
        timeout_input.fill("240", timeout=10000)
        mine.locator(f'[data-testid="settings-proposal-row"][data-setting="{GENERATED_SETTING}"] button[aria-label^="Remove"]').click(timeout=10000)
        shot(page, "overview-edited")
        mine.locator('[data-testid="settings-proposal-apply"]').click(timeout=10000)
        page.wait_for_function(
            "id => document.querySelector(`[data-proposal-id=\"${id}\"]`)?.dataset.status === 'applied'",
            arg=proposal_id(), timeout=30000,
        )
        shot(page, "overview-applied")
        return True, "timeout edited to 240, generated-files row removed, Apply pressed"

    def s_settings():
        now = hub.settings()
        found = check_of(now)
        timeout = found.get("timeout_seconds") if found else None
        unset = not now.get("generated_files")
        return timeout == 240 and unset, f"timeout_seconds={timeout} (wanted 240), generated_files {'unset' if unset else 'set: ' + str(now.get('generated_files'))}"

    def s_applied():
        problems = []
        decided_by = None
        if proposal_id():
            code, row = hub.call("GET", f"{hub.base}/settings-proposals/{proposal_id()}")
            decided_by = row.get("decided_by") if code == 200 and isinstance(row, dict) else None
        who = "you" if decided_by in (None, "operator", "user") else decided_by
        for where, which in (("Overview", "overview"), ("the conversation", "conversation")):
            page = page_for(which)
            # The conversation is a record, so a reload must still draw the decided card. Overview
            # lists open proposals and keeps one decided in front of the operator for the rest of
            # that page's session (design D6), so it is read as it stands, without a reload.
            if which == "conversation":
                page.reload(wait_until="domcontentloaded")
            if not see(page, proposal_id(), seconds=wait_seconds()):
                problems.append(f"{where}: no card")
                continue
            mine = card(page, proposal_id()).first
            status = mine.get_attribute("data-status")
            foot = mine.locator("footer").inner_text()
            by_operator = f"by {who}".lower() in foot.lower()
            has_time = re.search(r"\b\d{1,2}:\d{2}\b", foot) is not None
            if status != "applied" or not by_operator or not has_time:
                problems.append(f"{where}: status {status!r}, footer {foot!r} (wanted 'by {who}' and a time)")
        shot(page_for("conversation"), "conversation-applied")
        left = badge(page_for("overview"))
        if left:
            problems.append(f"the badge still reads {left!r}")
        return not problems, "applied with the operator and time in both places, badge gone" if not problems else "; ".join(problems)

    def s_answer():
        before = len(agent_texts(hub, ctx["conv"]))
        ask(hub, ASK_APPLIED, ctx["conv"])
        got = poll(lambda: next((t for t in agent_texts(hub, ctx["conv"])[before:] if "240" in t), None), ANSWER_FOR, POLL_EVERY)
        return bool(got), "the agent's answer names 240" if got else f"no answer naming 240 within {ANSWER_FOR} s"

    step("seed", s_seed, fatal=True)
    step("ask", s_ask, fatal=True)
    for key, fn in (
        ("proposal-open", s_proposal),
        ("in-conversation", s_conversation),
        ("in-overview", s_overview),
        ("badge-one", s_badge),
        ("edit-apply", s_edit),
        ("settings", s_settings),
        ("shows-applied", s_applied),
        ("agent-answers", s_answer),
    ):
        step(key, fn)


def report(assert_):
    print()
    for key in ORDER:
        reached, failed, detail = checks.get(key, (False, False, "not reached: an earlier step failed"))
        if key in SETUP:
            print(f"setup {key}: {'ok' if reached and not failed else 'FAILED'} -- {detail}")
            continue
        print(f"check {key}: reached={'yes' if reached else 'no'} failed_at_assertion={'yes' if reached and failed else 'no'} -- {detail}")
    failed = [k for k, (_r, f, _d) in checks.items() if f]
    print(f"\nscreenshots: {OUT}")
    print(f"{len(checks) - len(failed)} passed, {len(failed)} failed" + (f": {failed}" if failed else ""))
    return 1 if (failed or len(checks) < len(ORDER)) and assert_ else 0


def main():
    parser = argparse.ArgumentParser(description=__doc__.split("\n\n")[0])
    parser.add_argument("--assert", dest="assert_", action="store_true", help="exit 1 if any step fails")
    parser.add_argument("--hub", default="http://127.0.0.1:8010", help="the trial Hub")
    parser.add_argument("--key", default="", help="the Hub's key (default: the trial profile's bootstrap key)")
    parser.add_argument("--headed", action="store_true")
    args = parser.parse_args()

    if urllib.parse.urlparse(args.hub).port == 8000:
        sys.exit("REFUSING: :8000 is the operator's real instance")
    key = args.key or (TRIAL / "bootstrap-key.txt").read_text(encoding="utf-8").strip()
    hub = Hub(args.hub, key)

    try:
        with urllib.request.urlopen(hub.url + "/health", timeout=10) as response:
            record("health", True, response.status == 200, f"{hub.url}/health answers {response.status}")
    except (urllib.error.URLError, OSError) as exc:
        record("health", False, False, f"{hub.url}/health does not answer: {exc}")
        return report(args.assert_)

    from playwright.sync_api import sync_playwright

    with sync_playwright() as pw:
        browser = pw.chromium.launch(headless=not args.headed)
        try:
            drive(hub, browser, args)
        except Stop as exc:
            print(f"stopped: {exc}", flush=True)
        finally:
            browser.close()
    return report(args.assert_)


if __name__ == "__main__":
    sys.exit(main())
