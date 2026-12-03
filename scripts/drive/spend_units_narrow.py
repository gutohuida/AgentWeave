"""Layout-narrow pass of `spend-shown-in-each-harness-s-own-unit-with-a-dollar-estimate`, criterion
layout-narrow (FR-13), 2026-12-03 (SSEHS-8). Opens every changed surface of a project at a 960px
window -- the narrowest the app's own CSS is written for (story.css, traces.css) -- screenshots it,
and measures each visible `[data-testid=spend-figure]`. A figure fails when any of these holds:

  zero-width    its headline's box is narrower than 2px (the partial build tile, SSEHS-9)
  wraps         its headline's text takes more than one line
  clipped       its headline is narrower than its content (scrollWidth > clientWidth, ellipsis or
                not), or its text runs past an ancestor within five levels that clips
  overflows     its text runs past an ancestor within five levels that does not clip
  overlaps      the headline's text rectangles intersect any other visible text in the same row
                (`li`, `tr`, `dl`, `[role=row]`), e.g. a send-backs '0' painted over '7.21 AI credits'
  inline-hover  its breakdown popover is visible before it is hovered

Prints `ok`/`FAIL` per surface with each failing figure, writes report.json and the screenshots, and
exits 1 when any figure failed. It reads the trial Hub on :8010 (starting one from `--repo`'s `hub/`
when none answers, and stopping it after), never :8000.

    py -3.11 scripts/drive/spend_units_narrow.py <project id> <build id> [--repo <checkout>] [--out <dir>]
"""

from __future__ import annotations

import argparse
import json
import pathlib
import sys

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parent))
import spend_units_drive as d  # noqa: E402 -- the drive's Hub, key and page helpers

MEASURE = r"""() => {
  const textRects = (root) => {
    const out = []; const walk = document.createTreeWalker(root, NodeFilter.SHOW_TEXT);
    while (walk.nextNode()) {
      const node = walk.currentNode; if (!node.textContent.trim()) continue;
      const el = node.parentElement; if (!el || !el.offsetParent || el.closest('[role=tooltip]')) continue;
      const range = document.createRange(); range.selectNodeContents(node);
      for (const r of range.getClientRects()) if (r.width > 0.5 && r.height > 0.5) out.push({r, el, text: node.textContent.trim()});
    }
    return out;
  };
  const meet = (a, b) => Math.min(a.right, b.right) - Math.max(a.left, b.left) > 1 && Math.min(a.bottom, b.bottom) - Math.max(a.top, b.top) > 1;
  return [...document.querySelectorAll('[data-testid=spend-figure]')].filter(e => e.offsetParent).map(e => {
    const h = e.querySelector('.aw-spend-headline') || e; const problems = [];
    const box = h.getBoundingClientRect();
    if (box.width < 2) problems.push(`zero-width headline (${box.width.toFixed(1)}px)`);
    const own = textRects(h); const tops = new Set(own.map(t => Math.round(t.r.top)));
    if (tops.size > 1) problems.push(`wraps onto ${tops.size} lines`);
    if (h.scrollWidth > h.clientWidth + 1) problems.push(`headline clipped ${h.scrollWidth}>${h.clientWidth}${getComputedStyle(h).textOverflow === 'ellipsis' ? ' (ellipsis)' : ''}`);
    let n = e;
    for (let i = 0; i < 5 && n && n !== document.body; i++, n = n.parentElement) {
      // Only the figure's own text leaving the box counts: a neighbour's overflow is not this figure's.
      const cs = getComputedStyle(n); const tag = `${n.tagName.toLowerCase()}.${String(n.className).split(' ')[0]}`;
      const nb = n.getBoundingClientRect();
      const out = own.filter(t => t.r.right > nb.right + 1 || t.r.left < nb.left - 1);
      if (!out.length) continue;
      problems.push(`${['hidden', 'clip'].includes(cs.overflowX) ? 'clipped by' : 'overflows'} ${tag} (text to ${Math.max(...out.map(t => t.r.right)).toFixed(0)}, box ${nb.left.toFixed(0)}-${nb.right.toFixed(0)})`);
      break;
    }
    const row = e.closest('li, tr, dl, [role=row]');
    if (row) for (const other of textRects(row)) {
      if (e.contains(other.el)) continue;
      if (own.some(t => meet(t.r, other.r))) { problems.push(`overlaps '${other.text.slice(0, 30)}'`); break; }
    }
    const tip = e.querySelector('[role=tooltip]');
    if (tip) { const cs = getComputedStyle(tip); if (cs.visibility !== 'hidden' && cs.display !== 'none' && cs.opacity !== '0') problems.push('breakdown shown without hover'); }
    return {text: h.innerText, problems};
  });
}"""


def pages_of(pid, build):
    pages = {
        "build-view": f"tab=spec&view=build&focus={build}",
        "overview": "tab=overview",
        "activity": "tab=activity",
        "traces": "tab=traces",
        "spec-home": "tab=spec",
        "profiles": "tab=profiles",
        "budgets": "tab=environment&section=budgets",
    }
    conv = d.ro("select conversation_id from runs where project_id=? and conversation_id is not null "
                "order by started_at limit 1", (pid,))
    if conv:
        pages["conversation"] = f"conversation={conv[0]['conversation_id']}&agent=" + d.ro(
            "select agent from runs where conversation_id=? limit 1", (conv[0]["conversation_id"],))[0]["agent"]
    return pages


def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("project")
    parser.add_argument("build")
    parser.add_argument("--repo", default=str(d.REPO), help="the checkout whose hub/ to start when :8010 is down")
    parser.add_argument("--out", default="", help="where screenshots and report.json go")
    parser.add_argument("--width", type=int, default=960)
    args = parser.parse_args()
    d.REPO = pathlib.Path(args.repo).resolve()
    out = pathlib.Path(args.out) if args.out else d.OUT.parent / f"narrow-{args.project}-{d.STAMP}"
    out.mkdir(parents=True, exist_ok=True)
    d.OUT = out
    d.HUB = f"http://127.0.0.1:{d.PORT}"
    d.KEY = (d.TRIAL / "bootstrap-key.txt").read_text(encoding="utf-8").strip()
    proc = d.start_hub() if d.api("GET", "/projects")[0] == 0 else None
    report, failed = {}, False
    from playwright.sync_api import sync_playwright

    try:
        with sync_playwright() as pw:
            browser = pw.chromium.launch()
            for name, query in pages_of(args.project, args.build).items():
                page = d.new_page(browser, args.project, width=args.width, height=800)
                page.goto(f"{d.HUB}/?project={args.project}&{query}", wait_until="domcontentloaded")
                page.wait_for_timeout(5000)
                figures = page.evaluate(MEASURE)
                page.screenshot(path=str(out / f"{name}-{args.width}.png"), full_page=True)
                hoverable = page.locator("[data-testid=spend-figure][tabindex]:visible")
                if hoverable.count():
                    hoverable.first.hover()
                    page.wait_for_timeout(500)
                    page.screenshot(path=str(out / f"{name}-{args.width}-hover.png"))
                bad = [f for f in figures if f["problems"]]
                failed = failed or bool(bad)
                report[name] = {"query": query, "figures": figures}
                print(f"{'FAIL' if bad else 'ok  '} {name}: {len(figures)} figures", flush=True)
                for f in bad:
                    print(f"       {f['text']!r}: {'; '.join(f['problems'])}", flush=True)
                page.context.close()
            browser.close()
    finally:
        d.stop_hub(proc)
    (out / "report.json").write_text(json.dumps(report, indent=1, ensure_ascii=False), encoding="utf-8")
    print(f"output: {out}")
    sys.exit(1 if failed else 0)


if __name__ == "__main__":
    main()
