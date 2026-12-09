"""Acceptance drive: ac-choices-survive-reopen (UI polish spec, FR-13).

On the trial Hub UI the operator chooses an agent, a model, an effort and a permission on the new
conversation screen, starts a thread, reloads the app, presses New thread, and the same four are
selected with explore off. Seeds the agent roster through the API; no real turn is awaited (the
start is accepted, nothing more). Env: AW_HUB (the trial Hub, :8010 -- never :8000), AW_KEY. Prints one `check <key>: reached=.. failed_at_assertion=..` line per check.
"""

import os, re, sys

sys.stdout.reconfigure(encoding="utf-8")

from aw import api, require_hub, require_key  # noqa: E402
from playwright.sync_api import sync_playwright  # noqa: E402

HUB = require_hub(); KEY = require_key()
if ":8000" in HUB:
    raise SystemExit("refusing: :8000 is the operator's Hub")

checks = {}  # key -> [reached, failed_at_assertion, detail]


def record(key, reached, failed, detail=""):
    checks[key] = ["yes" if reached else "no", "yes" if failed else "no", detail]


import subprocess, tempfile, time  # noqa: E402
from pathlib import Path  # noqa: E402
from aw import make_agent  # noqa: E402

# Seed through the API: a throwaway git project with one bound claude agent. No turn is awaited.
root = Path(tempfile.mkdtemp(prefix="aw-choices-"))
for cmd in (["init", "-q", "-b", "main"], ["config", "user.email", "d@x"], ["config", "user.name", "d"]):
    subprocess.run(["git", *cmd], cwd=root, check=True)
(root / "README.md").write_text("seed", encoding="utf-8")
subprocess.run(["git", "add", "."], cwd=root, check=True)
subprocess.run(["git", "commit", "-q", "-m", "seed"], cwd=root, check=True)
code, project = api("POST", "/projects/open", {"path": str(root), "name": f"choices-{int(time.time())}"})
if code not in (200, 201):
    print(f"check choices_made: reached=no failed_at_assertion=no -- cannot seed project: {code} {project}")
    sys.exit(1)
PROJ = project["id"]
AGENT = "chooser"
make_agent(PROJ, AGENT, bound=True)

SEED = f"""
sessionStorage.setItem('agentweave-session', JSON.stringify({{apiKey: {KEY!r}, hubUrl: {HUB!r}}}));
localStorage.setItem('agentweave-selected-project', {PROJ!r});
"""


def pill(page, label):
    return page.locator(f"[aria-label^='{label}:']").first


def read(page, label):
    p = pill(page, label)
    return p.get_attribute("aria-label") if p.count() else None


def choose_other(page, label):
    """Open the pill, pick the first option that is not the active one; return the new aria-label."""
    p = pill(page, label)
    if not p.count():
        return None
    before = p.get_attribute("aria-label")
    p.click(); page.wait_for_timeout(400)
    opts = page.locator("[role='listbox'] [role='option']")
    for i in range(opts.count()):
        o = opts.nth(i)
        if o.get_attribute("aria-selected") != "true" and o.get_attribute("data-active") != "true":
            o.click(); page.wait_for_timeout(500)
            break
    after = read(page, label)
    return after if after != before else None


with sync_playwright() as pw:
    b = pw.chromium.launch(); page = b.new_page(viewport={"width": 1500, "height": 950})
    page.add_init_script(SEED)
    page.goto(HUB, wait_until="domcontentloaded"); page.wait_for_timeout(3000)

    def open_new_thread():
        btn = page.locator("[aria-label='New thread']")
        (btn if btn.count() else page.get_by_text("Start a thread", exact=True)).first.click()
        page.wait_for_timeout(1500)

    chosen = {}
    try:
        open_new_thread()
        page.get_by_test_id(f"new-conversation-agent-{AGENT}").click(); page.wait_for_timeout(1000)
        for key, label in (("model", "Model"), ("effort", "Effort"), ("permission", "Permissions")):
            chosen[key] = choose_other(page, label)
        missing = [k for k, v in chosen.items() if not v]
        record("choices_made", not missing, False, f"chosen={chosen} missing={missing}")
        page.get_by_test_id("composer-input").fill("acceptance drive: choices survive reload")
        page.get_by_role("button", name="Send message").click(); page.wait_for_timeout(4000)
        record("thread_started", True, False, "send pressed")
    except Exception as e:  # a control the drive cannot find is not a reached check
        record("choices_made", False, False, f"drive could not drive the screen: {type(e).__name__}: {str(e)[:160]}")

    reached = "choices_made" in checks and checks["choices_made"][0] == "yes"
    if reached:
        page.reload(wait_until="domcontentloaded"); page.wait_for_timeout(3500)
        open_new_thread()
        seen = {k: read(page, l) for k, l in (("model", "Model"), ("effort", "Effort"), ("permission", "Permissions"))}
        headline = page.get_by_test_id("new-conversation-headline")
        agent_text = headline.inner_text() if headline.count() else ""
        stop = page.get_by_test_id("composer-stop-exploring")
        explore_off = stop.count() == 0
        record("agent_kept", True, AGENT not in agent_text, f"headline={agent_text!r} want={AGENT}")
        for k in ("model", "effort", "permission"):
            record(f"{k}_kept", True, seen[k] != chosen[k], f"seen={seen[k]!r} want={chosen[k]!r}")
        record("explore_off", True, not explore_off, f"stop-exploring present={not explore_off}")
    else:
        for k in ("agent_kept", "model_kept", "effort_kept", "permission_kept", "explore_off"):
            record(k, False, False, "not reached: choices could not be made")
    b.close()

for k, (r, f, d) in checks.items():
    print(f"check {k}: reached={r} failed_at_assertion={f} -- {d}")
