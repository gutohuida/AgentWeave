"""Ratchets for the two measured surfaces in `DECISIONS.md` R-1.

R-1, quoted: *"the repo writes a check, and the check freezes today's count as a ceiling that may
shrink and may never grow."* And, load-bearing: *"Existing instances are not repaired before the
check may pass."* So these tests assert `<=`, never `==`, and nothing here fixes a single one of
the routes or call sites it counts.

The measurements themselves already exist as reports under `scripts/drive/`. Each is loaded by
path and its own functions are called, in the manner of `tests/test_skill_sync.py`, so the gate
counts what the report prints instead of restating the classification and drifting from it.

**Skip-when-absent, on purpose.** `n10` reaches the route table by importing `hub.main` in a
subprocess; on a checkout where that import cannot resolve, the honest result is "not measured",
not "red". A permanently red gate is one nobody reads.

The ceilings below were measured on 2026-09-10 by running both scripts. They are **not** copied
from any earlier note: the route total had already moved 187 -> 188 and the MISREPORT count
51 -> 52 since those numbers were first written down.
"""

from __future__ import annotations

import importlib.util
import shutil
import warnings
from pathlib import Path
from types import ModuleType

import pytest

REPO_ROOT = Path(__file__).resolve().parents[2]
DRIVE = REPO_ROOT / "scripts" / "drive"

# Measured 2026-09-10. Lower these when the count drops; never raise one.
CLIENTLESS_ROUTE_CEILING = 46  # 40 -> 46 2026-12-07: ETCSV-2 (spdoc-07d71a407e58) added the operator's vault index routes, GET /vault/index, POST /vault/index/pins, DELETE /vault/index/pins/{entry_id}, POST /vault/index/holds, DELETE /vault/index/holds/{entry_id} and PUT /vault/index/size, whose client is the index view of ETCSV-4: it owes 46 -> 40 back; 40 -> 41 2026-12-04: APSCO-3 (spdoc-178f14a4c0b6) added POST /settings-proposals/{id}/apply and /discard; with APSCO-2's GET /settings-proposals and GET /settings-proposals/{id}, the four have their client in the proposal card, Overview list and badge of APSCO-4: it owes 41 -> 37 back; 38 -> 40 2026-12-04: merging master (ESBSW) into the OpenCode build measured 40: OCFR-3 (spdoc-ce9b5272cd5a) added GET /opencode/sign-ins and POST and DELETE /opencode/providers, the project's OpenCode sign-ins, whose client is OpenCodeAccess of OCFR-6: it owes 40 -> 38 back; 39 -> 38 2026-12-03: ESBSW-8 added the client of POST /manager/jobs/send-back-classifier/run, the Label past send-backs button (api/manager.ts); 37 -> 39 2026-12-03: ESBSW-3 (spdoc-7ac9ef4ee560) added PUT /tasks/{id}/send-backs/{transition_id}/side, the operator's overrule, whose Change side control is ESBSW-5: it owes 39 -> 38 back; and POST /manager/jobs/send-back-classifier/run, the Label past send-backs button, which no task of that document builds yet: it owes 38 -> 37 back; 39 -> 37 2026-12-01: PURHO-4 retired GET /main/github and POST /main/update, the aliases the UI no longer called; LRMSS-5 2026-11-30: GET and POST /main/sync now have their client (api/mainSync.ts); 37 -> 39 2026-11-30: LRMSS-2 (spdoc-173c97bbc241) added GET and POST /main/sync, whose client is the sync state and Sync now of LRMSS-5: it owes 39 -> 37 back; 39 -> 37 2026-11-23: BWYCS-8 measured 37 (its GET /api/v1/builds has its client in api/projectBuilds.ts); 42 -> 39 2026-11-23: BWYCS-3 added the clients of the three manager run routes (api/manager.ts); 40 -> 42 2026-11-23: OGDBT-3 (spdoc-c9ca0074770f) added POST /overview/visit and POST /manager/jobs/overview-note/run, the visit record and Refresh note, whose client is the live Briefing of OGDBT-5: it owes 42 -> 40 back; 37 -> 40 2026-11-23: BWYCS-2 (spdoc-be1dc6fc31ed) added GET /manager/runs/running, GET /manager/runs/unseen-failures and POST /manager/runs/seen, whose client is the manager icon and top-bar indicator of BWYCS-3: it owes 40 -> 37 back; 36 -> 39 2026-11-20: merging FDAOP-2 onto ESEPL-4 measured 39, each branch having counted under master's slack. FDAOP-2 (spdoc-70f63e0ae27e) added GET /agents/{name}, the one-agent read of the design's contract, and GET and POST /agents/{name}/fold, the fold preview and the fold (POST's api/agents.ts client calls through a wildcard), whose client is the Fold into... dialog of FDAOP-5: it owes 39 -> 36 back; ESEPL-4 also added GET /conversations/{id}/spec-documents and PUT /conversations/{id}/spec-document, which its note below did not count; 35 -> 36 2026-11-20: ESEPL-4 (spdoc-9721546de1a5) added POST /conversations/{id}/spec-documents/answer, whose client is the notice of ESEPL-6: it owes 36 -> 35 back; 32 -> 35 2026-11-18: SCROP-2 (spdoc-66a1ecef42fb) added GET /checks/quarantine and PUT and DELETE /checks/quarantine/marks, whose client is the quarantine UI of SCROP-3: it owes 35 -> 32 back; 33 -> 32 2026-11-18: BVSET-3 wired the build view's client (api/buildRead.ts); 32 -> 33 2026-11-17: BVSET-2 (spdoc-5e3db1547aeb) added GET /project/builds/{id}/tasks, the build view's read, whose client is BVSET-3: it owes 33 -> 32 back; 30 -> 32 2026-11-17: LTTFA-2 (spdoc-db21625d61cc, FR-10) added GET and PUT /api/v1/hub-settings, the check concurrency; the slice rules out a UI change, so a Settings section owes 32 -> 30 back; 31 -> 30 2026-11-16: RMSTA-4 added the Check panel client of POST /documents/acknowledge; 30 -> 31 2026-11-16: RMSTA-2 (spdoc-6387e8a3fcb0) added POST /documents/acknowledge, whose client is the Check panel of RMSTA-4: it owes 31 -> 30 back; 35 -> 30 2026-11-14: TSP-3 added the Terminal tab client of the terminal routes; 30 -> 35 2026-11-14: TSP-2 (spdoc-9e125c617710) added the terminal routes (the shell menu, list, open, close, restart), whose Terminal tab client is TSP-3: it owes 35 -> 30 back; 29 -> 30 2026-11-14: CDA-2 (spdoc-8b630b916bcf) added POST /projects/{pid}/dashboards/{id}/undo, whose Undo button is CDA-3: it owes 30 -> 29 back; 31 -> 29 2026-11-13: AAADG-4 added the clients of the dashboards list and run routes; 24 -> 31 2026-11-13: AAADG-3 (spdoc-0d8c0e384a38) added the operator dashboards routes of the contract; their screen is AAADG-4, which owes back the ones it reaches (list, read, run, delete); 25 -> 24 2026-11-13: SPSCT-3 added the Changes tab's client; 24 -> 25 2026-11-13: SPSCT-2 added the Changes routes, whose tab client is SPSCT-3; 23 -> 24 2026-11-12: TOFMF-2 added POST /tasks/close, whose board client is TOFMF-3: it owes 24 -> 23 back; 24 -> 23 2026-11-12: CNCC-3 added the client of PUT /documents/{path}/capabilities; 23 -> 24 2026-11-12: CNCC-2 (spdoc-f214c91aac0e) added that route; 18 -> 23 2026-11-09: AOTCT-2 (spdoc-d9f38f8d3017) added the hold, archive-batch and tidy-acts routes, whose page is AOTCT-4: it owes 23 -> 18 back; 19 -> 18 2026-11-06: FAKAL-4 retired GET /checks/flaky and POST /checks/flaky/handled; 21 -> 19 2026-10-22: F906, the route table is now read (it read 0 under Starlette 1.x); 22 -> 21 2026-10-10: F568 retired GET /agents/context (the POST /context-usage one had a CLI client)
UNHANDLED_SITE_CEILING = 60  # 61 -> 60 2026-11-22: PSPNC-4 retired the separate profile-settings screen, whose subtitle runner read left with it; the Profiles page reads its errors; 64 -> 61 2026-11-20: PTBE-4 replaced AgentTree and RecencyView with ProjectThreadsAndBuilds, whose threads and builds sites read their errors; 63 -> 64 2026-11-12: the task card's useTaskChecks site (TaskDetailDrawer, from the Architect's merge) was never classified; it owes 64 -> 63 back; 67 -> 63 2026-11-10: SASSW-2 (the Quality and Runners sections left); 68 -> 67 2026-10-27: slice D2 merge (the proposals panel left); 75 -> 68 2026-10-27: the redesigned spec page reads its errors (slice F); 76 -> 75 2026-10-23: the vault warnings sites read their errors; 92 -> 76 2026-10-20: ui-finesse applied; the old pages' sites left with their files, and the new screens read their errors (QueryErrorNotice, the settings sections' Retry, job run history); 95 -> 92 2026-10-12: the dead Messages UI subtree is deleted (F260), its three DEAD sites with it; 97 -> 95 2026-10-11: Settings reads its query's error (F197); 100 -> 97 2026-09-23: Logs reads both its errors (F252, F256); so does the resolved-questions list
# Re-measured 2026-09-22, the one exception to "never raise". The 52 of 2026-09-10 was counted
# through a table keyed by line number, and by then 5 of its MISREPORT rows already named lines
# with no call site. Those 5 surfaces had dropped out of the count while still misreporting, and 3
# more followed by 2026-09-21, which read as "dropped to 49" (F396). Keyed by hook and occurrence,
# the same classifications give 55: 49 plus the 6 lost rows whose sites are still live. The other 2
# were real repairs, and their rows were removed.
MISREPORT_CEILING = 23  # 30 -> 23 2026-11-20: PTBE-4 deleted AgentTree and RecencyView (four MISREPORT rows); only the archived threads site carries over; 32 -> 30 2026-10-27: the old document panel and Spec page left (slice F); 50 -> 32 2026-10-20: ui-finesse applied; the old pages that misreported (OverviewPage, JobsPage, RunnersPage, ChartersPage, StatusBar, the dependency board…) are deleted and their replacements name their errors; 53 -> 50 2026-10-11: Settings reads its query's error (F197); 55 -> 53 2026-09-23: the same two sites, their MISREPORT rows retired


def _load(name: str) -> ModuleType:
    """Import a `scripts/drive/` report by path -- `scripts/` is not a package."""
    path = DRIVE / f"{name}.py"
    if not path.exists():
        pytest.skip(f"{path.relative_to(REPO_ROOT).as_posix()} is absent; nothing to measure")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _ratchet(count: int, ceiling: int, subject: str) -> None:
    """Fail when the count grew; say so when it shrank, so the ceiling can be tightened."""
    assert count <= ceiling, (
        f"{subject}: {count}, ceiling {ceiling}.\n"
        f"This is a ratchet -- R-1 froze today's count as a number that may shrink and may "
        f"never grow. Something new was added to this surface. Reach it from a client (or "
        f"handle its error) rather than raising the ceiling."
    )
    if count < ceiling:
        warnings.warn(
            f"{subject} dropped to {count} from a ceiling of {ceiling}. Lower the constant in "
            f"{Path(__file__).name} so the ratchet holds the new floor.",
            stacklevel=2,
        )


def test_no_new_route_without_a_client() -> None:
    """No route may join the set that no client anywhere in the repo calls."""
    n10 = _load("n10_route_reachability")
    try:
        rows = n10.route_rows()
    except SystemExit as exc:  # declared_routes() could not import the Hub app
        pytest.skip(f"the Hub route table is not readable here: {exc}")
    # F906: a count of 0 from a table that was never read is not a repair. The route table came
    # back empty on Starlette 1.x (`app.routes` holds wrappers, not routes) and the ratchet passed
    # at 0 for weeks. A readable table that holds no `/api/v1` route fails here rather than skips.
    assert rows, "the Hub app imported but n10 read no declared /api/v1 route -- nothing measured"
    orphans = n10.clientless_routes(rows)
    _ratchet(len(orphans), CLIENTLESS_ROUTE_CEILING, "routes with no client anywhere")


def test_no_new_query_call_site_ignores_its_error() -> None:
    """No call site may join the set that never binds and uses its query's error.

    This is the count of new offenders. The MISREPORT test below refuses to read its count while
    any site is unclassified, so a new offender also has to be classified there. This count
    reads no classification at all.
    """
    n11 = _load("n11_query_error_surface")
    if not (REPO_ROOT / "hub" / "ui" / "src").is_dir():
        pytest.skip("hub/ui/src is absent; nothing to measure")
    unhandled = n11.unhandled_sites()
    _ratchet(len(unhandled), UNHANDLED_SITE_CEILING, "query call sites that ignore their error")


def test_no_new_misreporting_surface() -> None:
    """No surface may join the set that shows an operator something false on a failed query.

    Growth here means a hand classification was added or worsened -- which is exactly how this
    number moves, since `n11.RENDERS` is where a site becomes MISREPORT rather than UNCLASSIFIED.
    """
    n11 = _load("n11_query_error_surface")
    if not (REPO_ROOT / "hub" / "ui" / "src").is_dir():
        pytest.skip("hub/ui/src is absent; nothing to measure")
    unhandled = n11.unhandled_sites()
    _assert_every_row_and_site_is_matched(n11, unhandled)
    live = n11.operator_reachable_misreports(unhandled)
    _ratchet(len(live), MISREPORT_CEILING, "operator-reachable MISREPORT surfaces")


def _assert_every_row_and_site_is_matched(n11: ModuleType, unhandled: list[dict]) -> None:
    """The count below is only a count while every row names a site and every site has a row.

    A stale row is a site repaired or renamed: its row must go, or the count falls with nothing
    reviewed (F396). An unclassified site is new, or was displaced by a new call of the same hook
    above it, which takes over its row. Classify it in n11's CLASSIFIED before the count is read.
    """
    stale = n11.stale_classifications(unhandled)
    assert not stale, (
        f"{len(stale)} row(s) in n11's CLASSIFIED name no unhandled call site: {stale}. A row "
        f"whose site was repaired must be deleted. A row whose hook was renamed must be re-keyed."
    )
    unclassified = [
        f"{s['file']}:{s['line']} {s['hook']} #{s['occurrence']}"
        for s in n11.unclassified_sites(unhandled)
    ]
    assert not unclassified, (
        f"{len(unclassified)} unhandled call site(s) have no row in n11's CLASSIFIED: "
        f"{unclassified}. Classify each one (MISREPORT, SUPPRESSED, BLANK or NAMED). If a new "
        f"call of the same hook went in above a classified one, the classified site is now the "
        f"higher occurrence: move its row."
    )


def _n11_over_a_copy(tmp_path: Path, edit) -> ModuleType:  # noqa: ANN001
    """`n11`, pointed at an edited copy of `hub/ui/src` rather than the tree itself."""
    n11 = _load("n11_query_error_surface")
    source = REPO_ROOT / "hub" / "ui" / "src"
    if not source.is_dir():
        pytest.skip("hub/ui/src is absent; nothing to measure")
    copy = tmp_path / "hub" / "ui" / "src"
    shutil.copytree(source, copy)
    edit(copy)
    n11.REPO, n11.UI_SRC, n11.API_DIR = tmp_path, copy, copy / "api"
    return n11


def test_the_misreport_count_does_not_move_when_lines_do(tmp_path: Path) -> None:
    """F396: an edit above a classified site must not change what the ratchet counts.

    Keyed by line, every row named a number that any edit higher in the file shifted. The row
    then matched nothing, and the site dropped out of the count while still misreporting. This
    inserts 40 lines at the top of every UI source file, re-scans, and requires the same result.
    Under the old line keys the same edit took the count from 49 to 0.
    """

    def shift(copy: Path) -> None:
        for path in copy.rglob("*.ts*"):
            path.write_bytes(b"\n" * 40 + path.read_bytes())

    n11 = _n11_over_a_copy(tmp_path, shift)
    unhandled = n11.unhandled_sites()
    _assert_every_row_and_site_is_matched(n11, unhandled)
    here = _load("n11_query_error_surface")
    assert len(n11.operator_reachable_misreports(unhandled)) == len(
        here.operator_reachable_misreports(here.unhandled_sites())
    )


def test_a_new_call_above_a_classified_one_is_refused_not_absorbed(tmp_path: Path) -> None:
    """A new unhandled `useAgents()` above App.tsx's own takes over that site's row.

    The MISREPORT count and the stale check cannot see it: the row still matches a site, just the
    wrong one. The displaced site is unclassified, and that is what the ratchet refuses.
    """
    anchor = "  const { data: agents = [], isLoading: agentsLoading } = useAgents()\n"

    def insert_above(copy: Path) -> None:
        app = copy / "App.tsx"
        text = app.read_text(encoding="utf-8")
        assert text.count(anchor) == 1, "App.tsx no longer has the call this test displaces"
        app.write_text(
            text.replace(anchor, "  const { data: extra = [] } = useAgents()\n" + anchor),
            encoding="utf-8",
            newline="",
        )

    n11 = _n11_over_a_copy(tmp_path, insert_above)
    unhandled = n11.unhandled_sites()
    assert [(s["file"], s["hook"], s["occurrence"]) for s in n11.unclassified_sites(unhandled)] == [
        ("hub/ui/src/App.tsx", "useAgents", 2)
    ]
    with pytest.raises(AssertionError, match="have no row"):
        _assert_every_row_and_site_is_matched(n11, unhandled)


def test_a_repaired_site_leaves_its_row_stale_rather_than_uncounted() -> None:
    """The other half of F396: a site that stops being unhandled must be reported, not dropped."""
    n11 = _load("n11_query_error_surface")
    if not (REPO_ROOT / "hub" / "ui" / "src").is_dir():
        pytest.skip("hub/ui/src is absent; nothing to measure")
    unhandled = n11.unhandled_sites()
    repaired = n11.operator_reachable_misreports(unhandled)[0]
    remaining = [site for site in unhandled if site is not repaired]
    assert n11.stale_classifications(remaining) == [n11.site_key(repaired)]
