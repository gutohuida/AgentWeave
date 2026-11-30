"""Browser drive: the Build dialog keeps the operator's choices across refetches (AW-291), 2026-11-30.

Reuses `d1029_build_dialog_browser`'s scratch project on the trial Hub (:8010): Haiku-bound agents
Developer, QA, DeveloperOpus and QA2, and an approved document whose t1 names DeveloperOpus/QA2.
The UI is this checkout's, served by Vite (`AW_DEV_HUB=http://127.0.0.1:8010 npm run dev` in
hub/ui, port given by `AW_DRIVE_UI`, default http://127.0.0.1:5173), so the drive tests the code on
this branch whatever branch the :8010 Hub itself runs. Then, in Chromium:

  1. a real Haiku run of Developer is started, so run_* and agent stream events arrive;
  2. Build opens; t1's builder is changed to QA and the landing to Nowhere;
  3. 30 s later, after the page refetched the agent list or document at least once, both choices
     are still shown;
  4. closing and reopening shows the recommendation again (DeveloperOpus, the main branch).

    py -3.11 scripts/drive/d1130_build_dialog_refetch.py
"""

import os
import re
import sys
import urllib.parse

from playwright.sync_api import sync_playwright

import d1029_build_dialog_browser as b

d = b.d
d.TMP = d.TMP.parent / (d.STAMP + "-refetch")
UI = os.environ.get("AW_DRIVE_UI", "http://127.0.0.1:5173")


def drive(state):
    root = d.TMP / "proj"
    root.mkdir(parents=True)
    d.git(root, "init", "-q", "-b", "main")
    (root / "README.md").write_text("A scratch project for the Build dialog refetch drive.\n", encoding="utf-8")
    d.git(root, "add", "README.md")
    d.git(root, "commit", "-q", "-m", "seed")
    code, project = d.api("POST", "/projects/open", {"path": str(root), "name": f"refetch-{d.STAMP}"})
    d.check("setup: the project opens", code in (200, 201), f"{code}", fatal=True)
    pid = project["id"]
    base = f"/projects/{pid}"
    state.update(base=base)
    d.api("PATCH", base, {"main_branch": "main"})
    code, haiku = d.api("POST", f"{base}/runners", {"name": "Haiku", "cli": "claude", "model": d.HAIKU})
    d.check("setup: a Haiku runner", code in (200, 201), f"{code} {haiku}", fatal=True)
    for name in b.AGENTS:
        code, out = d.api("POST", f"{base}/agents", {"name": name, "runner_id": haiku["id"]})
        d.check(f"setup: agent {name}", code in (200, 201), f"{code} {out}", fatal=True)
    quoted = urllib.parse.quote(d.DOC)
    code, out = d.api("POST", f"{base}/project/documents", {"title": "Hello file", "kind": "change-spec", "path": d.DOC})
    d.check("setup: the document is created", code == 201, f"{code} {out}", fatal=True)
    code, out = d.api("PUT", f"{base}/project/documents/{d.DOC}/content", {"document": b.payload()})
    d.check("setup: the document saves", code == 200, f"{code} {str(out)[:600]}", fatal=True)
    code, out = d.as_agent(pid, b.DEFAULT_CHECKER, "POST", "/spec/documents/confirm-criteria", {
        "path": d.DOC, "confirmations": [{"criterion": c, "kind": "new"} for c in ("says-hello", "says-bye")]})
    d.check("setup: the criteria are confirmed", code == 200, f"{code} {str(out)[:400]}")
    _, read = d.api("GET", f"{base}/project/spec?path={quoted}")
    version = read.get("content_version") if isinstance(read, dict) else None
    code, out = d.api("POST", f"{base}/project/documents/phase?path={quoted}&to=approved",
                      {"reason": "drive", "approve_anyway": True, "content_version": version})
    d.check("setup: the document is approved", code == 200, f"{code} {str(out)[:600]}", fatal=True)

    seed = ("sessionStorage.setItem('agentweave-session', JSON.stringify({apiKey: %r, hubUrl: %r}));"
            " localStorage.setItem('agentweave-selected-project', %r);" % (d.KEY, UI, pid))
    refetches = []
    with sync_playwright() as p:
        browser = p.chromium.launch()
        page = browser.new_page(viewport={"width": 1600, "height": 1000})
        page.add_init_script(seed)
        page.goto(f"{UI}/?project={pid}&tab=spec&document={quoted.replace('/', '%2F')}", wait_until="domcontentloaded")
        build = page.get_by_role("button", name="Build…").first
        try:
            build.wait_for(timeout=60000)
        except Exception:
            page.screenshot(path=str(d.TMP / "no_build_button.png"), full_page=True)
            d.check("0 the spec page offers Build", False, "see no_build_button.png", fatal=True)

        build.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(timeout=10000)

        def shown_by(name):
            return dialog.get_by_role("button", name=name, exact=True).inner_text().strip()

        def landing_checked(label):
            return dialog.get_by_role("radio", name=label, exact=True).get_attribute("aria-checked") == "true"

        d.check("2a the dialog opens on the recommendation",
                shown_by("Add hello.txt: builder") == b.T1_BUILDER and landing_checked("The main branch"),
                shown_by("Add hello.txt: builder"))
        dialog.get_by_role("button", name="Add hello.txt: builder", exact=True).click()
        page.get_by_role("menuitemradio").filter(
            has=page.locator("span.block", has_text=re.compile(rf"^{b.DEFAULT_CHECKER}$"))).click()
        dialog.get_by_role("radio", name="Nowhere", exact=True).click()
        d.check("2b the operator's changes show", shown_by("Add hello.txt: builder") == b.DEFAULT_CHECKER
                and landing_checked("Nowhere"), shown_by("Add hello.txt: builder"))

        reads = []
        page.on("request", lambda r: reads.append(r.url.split("/api/v1", 1)[-1].split("?")[0])
                if r.method == "GET" and "/api/" in r.url else None)
        page.on("request", lambda r: refetches.append(r.url) if r.method == "GET"
                and f"/api/v1/projects/{pid}/" in r.url and ("/agents" in r.url or "/project/spec?" in r.url or "/settings" in r.url) else None)
        code, out = d.api("POST", f"{base}/agent/trigger", {
            "agent": b.DEFAULT_BUILDER,
            "message": "Reply with the single word done. Use no tools.",
        }, timeout=90)
        d.check("3 with the dialog open, a real Haiku run of Developer starts", code in (200, 201, 202), f"{code} {str(out)[:300]}")

        page.wait_for_timeout(30000)
        page.screenshot(path=str(d.TMP / "after_30s.png"), full_page=True)
        print("API reads during the wait:", sorted(set(reads)))
        runs = d.ro("select status from runs where project_id=? and agent=?", (pid, b.DEFAULT_BUILDER))
        d.check("3a the page refetched while the dialog was open", len(refetches) > 0,
                f"{len(refetches)} refetches; runs {runs}; e.g. {refetches[:4]}")
        d.check("3b 30 s later the changed builder and landing are still shown",
                shown_by("Add hello.txt: builder") == b.DEFAULT_CHECKER and landing_checked("Nowhere"),
                f"builder {shown_by('Add hello.txt: builder')!r}, nowhere {landing_checked('Nowhere')}")

        page.keyboard.press("Escape")
        dialog.wait_for(state="hidden", timeout=10000)
        build.click()
        dialog = page.get_by_role("dialog")
        dialog.wait_for(timeout=10000)
        d.check("4 reopening shows the recommendation again",
                shown_by("Add hello.txt: builder") == b.T1_BUILDER and landing_checked("The main branch"),
                shown_by("Add hello.txt: builder"))
        page.screenshot(path=str(d.TMP / "reopened.png"), full_page=True)
        browser.close()


def main():
    proc = d.start_hub()
    state = {}
    d.TMP.mkdir(parents=True, exist_ok=True)
    try:
        drive(state)
    except d.Stop:
        pass
    finally:
        try:
            d.tidy(state)
        finally:
            d.stop_hub(proc)
    bad = [name for name, ok in d.results if not ok]
    print(f"\n{len(d.results) - len(bad)} passed, {len(bad)} failed  (artefacts: {d.TMP})")
    sys.exit(1 if bad else 0)


if __name__ == "__main__":
    main()

# Observed 2026-11-30 on task-a535b3aba843's branch, UI served by Vite from this checkout against the
# trial Hub :8010 (artefacts drive1029-build-plan-in-spec/094353-refetch): 16 passed, 0 failed; the
# run's start and end refetched the agent list 8 times while the dialog was open and the changed
# builder (QA) and landing (Nowhere) stayed. The same drive with the old BuildPlanDialog.tsx
# (094438-refetch): 3b FAILED -- builder 'DeveloperOpus', landing back on the main branch.
