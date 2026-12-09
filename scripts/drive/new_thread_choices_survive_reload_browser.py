"""Acceptance drive: ac-choices-survive-reopen (UI polish spec, FR-13).

On the trial Hub UI the operator chooses an agent, a model, an effort and a permission on the new
conversation screen, starts a thread, reloads the app, presses New thread, and the same four are
selected with explore off. Seeds the agent roster through the API; no real turn is awaited (the
start is accepted, nothing more). Env: AW_HUB (the trial Hub, :8010 -- never :8000), AW_KEY. Prints one `check <key>: reached=.. failed_at_assertion=..` line per check.
"""

import sys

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
    print(f"setup failed: cannot seed project: {code} {project}")
    for k in ("agent_kept", "model_kept", "effort_kept", "permission_kept"):
        print(f"check {k}: reached=no failed_at_assertion=no -- not reached: setup failed")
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


def choose_other(page, label, prefer=None):
    """Open the pill, pick an option that is not the active one (a `prefer` match first, so the
    model is a cheap one); return the new aria-label."""
    p = pill(page, label)
    if not p.count():
        return None
    before = p.get_attribute("aria-label")
    p.click(); page.wait_for_timeout(400)
    opts = page.locator("[role='listbox'] [role='option']")
    order = list(range(opts.count()))
    if prefer:
        order.sort(key=lambda i: prefer.lower() not in (opts.nth(i).inner_text() or "").lower())
    for i in order:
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
            chosen[key] = choose_other(page, label, "haiku" if key == "model" else None)
        missing = [k for k, v in chosen.items() if not v]
        print(f"setup: chosen={chosen} missing={missing}")
        if missing:
            raise RuntimeError(f"controls not found: {missing}")
        page.get_by_test_id("composer-input").fill("acceptance drive: choices survive reload")
        page.get_by_role("button", name="Send message").click(); page.wait_for_timeout(4000)
        print("setup: send pressed")
        # The drive tests the screen, not a turn: stop the run the start launched, and say so.
        stopped = None
        for _ in range(40):
            code, body = api("POST", f"/projects/{PROJ}/agent/{AGENT}/stop")
            if code == 200:
                stopped = body
                break
            page.wait_for_timeout(500)
        print(f"setup: run stopped={stopped is not None} {stopped if stopped else ''}")
        setup_ok = True
    except Exception as e:  # a control the drive cannot find means the real checks are not reached
        print(f"setup failed: {type(e).__name__}: {str(e)[:160]}")
        setup_ok = False

    if setup_ok:
        page.reload(wait_until="domcontentloaded"); page.wait_for_timeout(3500)
        open_new_thread()
        seen = {k: read(page, l) for k, l in (("model", "Model"), ("effort", "Effort"), ("permission", "Permissions"))}
        headline = page.get_by_test_id("new-conversation-headline")
        agent_text = headline.inner_text() if headline.count() else ""
        stop = page.get_by_test_id("composer-stop-exploring")
        explore_off = stop.count() == 0
        # Explore-off is part of each kept assertion: the criterion wants all of it at once.
        record("agent_kept", True, AGENT not in agent_text or not explore_off,
               f"headline={agent_text!r} want={AGENT} explore_off={explore_off}")
        for k in ("model", "effort", "permission"):
            record(f"{k}_kept", True, seen[k] != chosen[k] or not explore_off,
                   f"seen={seen[k]!r} want={chosen[k]!r} explore_off={explore_off}")
    else:
        for k in ("agent_kept", "model_kept", "effort_kept", "permission_kept"):
            record(k, False, False, "not reached: setup failed")
    b.close()

for k, (r, f, d) in checks.items():
    print(f"check {k}: reached={r} failed_at_assertion={f} -- {d}")
