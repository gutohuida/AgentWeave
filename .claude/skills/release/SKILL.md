---
name: release
description: Cut a new AgentWeave version from what is merged on master and see it deployed — choose the version, bump both packages, write the CHANGELOG section from the PRs merged since the last tag, update README and docs for behaviour that changed, open and merge the release PR once CI is green, tag, create the GitHub release, and watch PyPI, the GHCR image and the docs site until a clean install of the new version works. Use when the operator says "release", "cut a release", "new version", "generate a new version", "publish", "ship 2.x", or "deploy a new version". Accepts an optional version ("2.6.0") or level ("patch", "minor", "major").
---

Cut a release of AgentWeave and do not stop until it is **installed and verified**, not merely
uploaded. The canonical process is `docs/contributing/release-process.md`; this skill is that
process plus what this repository needs on top. If the two disagree, fix the page in the same PR.

Calling this skill **is** the operator's authorization to merge the release PR into `master`, tag,
and publish. That authorization covers this release only. Everything else in `CLAUDE.md` still
holds: never touch the `:8000` Hub or its database, never restart a Hub, never `git add -A`.

**A version on PyPI can never be reused.** Every step before the tag is reversible; nothing after it
is. Read both `pyproject.toml` files before tagging.

---

## Step 1 — Establish the baseline

Work on your own branch cut from `origin/master`, never in the main checkout (it may hold the
Hub's uncommitted `spec/` state; leave it alone).

```bash
git fetch origin --tags
git log --oneline -1 origin/master
LAST=$(git describe --tags --abbrev=0 origin/master)        # e.g. v2.4.0
git log -1 --format=%ci "$LAST"
grep -n '^version' pyproject.toml hub/pyproject.toml          # must equal $LAST without the v
gh pr list --state open --json number,title                   # anything the operator expects in?
```

Stop and ask (in your reply) if `origin/master` has nothing since `$LAST`, or if the versions in the
two files disagree with each other or with `$LAST`.

## Step 2 — Find out what shipped

The PR descriptions are the best summary: each build PR lists its requirements, and Tier 0 PRs say
what they fix.

```bash
git log --merges --first-parent --format='%ad %s%n    %b' --date=short "$LAST"..origin/master | grep -v '^    $'
for n in <PR numbers merged since $LAST>; do
  gh pr view $n --json title,body --jq '.title + "\n" + .body' | grep -E '^(- \*\*FR|[A-Z])' | cut -c1-260
done
```

Also look for direct commits to master that are not in a PR
(`git log --no-merges --first-parent "$LAST"..origin/master`). Leave out repository-only work
(hooks in `.claude/`, `scripts/`, CI tweaks, findings bookkeeping): the CHANGELOG is for users of
the product.

## Step 3 — Choose the version

SemVer, from what Step 2 found: a removed command, a raised Python floor or a changed default that
breaks existing use is **major**; new features are **minor**; fixes only are **patch**. Removing
internal Hub routes or a setting whose stored value is now ignored is not major. An argument to the
skill overrides this. State the version and the reason in your first message; do not ask unless the
call is genuinely unclear.

## Step 4 — Bump, CHANGELOG, docs

1. **Versions** — three edits, nothing else (`__version__` comes from package metadata):
   ```bash
   sed -i 's/^version = "OLD"/version = "NEW"/' pyproject.toml hub/pyproject.toml
   sed -i 's/"agentweave-hub>=OLD"/"agentweave-hub>=NEW"/' pyproject.toml
   ```
2. **CHANGELOG.md** — a `## [NEW] - YYYY-MM-DD` section under `## [Unreleased]` (move anything
   already under Unreleased into it). Match the previous release's voice: a short paragraph of what
   the release is about, then **Added / Changed / Removed / Fixed**, each item a bold sentence a
   user would recognise, then detail. Name settings by their UI label.
3. **Docs** — for each user-visible change, `grep -rn` `docs/` (not `docs/archive/`) and `README.md`
   for the behaviour it changed, and fix every sentence that is now false before adding new ones.
   Take labels from the UI source (`grep -rn 'label=' hub/ui/src/components/settings`), not from the
   spec's wording. Link new sections from **Project settings** in `docs/guides/the-app.md`.
4. **Build the docs strictly**, as `docs.yml` does:
   ```bash
   py -3.11 -m mkdocs build --strict -d /tmp/aw-site
   ```
5. **Tests** — `py -3.11 -m pytest tests/ -q`. `test_skill_sync`'s *Codex (user-level)* case fails
   when `~/.codex/skills` is stale on this machine; `py -3.11 scripts/sync_skills.py` fixes it. If
   you added or changed a skill, run that sync anyway.

## Step 5 — Release PR, CI green, merge

```bash
git add pyproject.toml hub/pyproject.toml CHANGELOG.md README.md docs/<files you changed> .claude/skills/<if any>
git commit -m "Release NEW: bump both packages, CHANGELOG, docs for what shipped since OLD"
git push -u origin HEAD
gh pr create --base master --title "Release NEW" --body-file <notes>
gh pr checks <PR> --watch --interval 60      # every job must finish green
```

A red job: read its log (`gh run view <run-id> --log-failed`). A failure the release introduced is
fixed on this branch. One already failing on master is fixed as its own Tier 0 commit on this branch
with a failing-first test, and named in the PR — 2.4.0's CI found F1213 this way. A known flake
(`scripts/drive/FINDINGS.md`) may be re-run once (`gh run rerun <id> --failed`); a second failure is
not a flake.

Then merge, keeping the merge commit as every other PR here does:

```bash
gh pr merge <PR> --merge
git fetch origin && git log --oneline -1 origin/master       # the commit you will tag
```

## Step 6 — Tag and release

```bash
git tag -a vNEW -m "AgentWeave NEW" <merge commit>
git push origin vNEW
# notes = the CHANGELOG section's body, without its heading
py -3.11 - <<'EOF'
import os, re; s = open("CHANGELOG.md", encoding="utf-8").read()
m = re.search(r"## \[NEW\][^\n]*\n(.*?)\n---\n", s, re.S)
open(os.path.join(os.environ["TEMP"], "aw-notes.md"), "w", encoding="utf-8").write(m.group(1).strip() + "\n")
EOF
test -s "$TEMP/aw-notes.md" && gh release create vNEW --title "AgentWeave vNEW" --notes-file "$TEMP/aw-notes.md" --verify-tag
```

Write the notes file from Python with `encoding="utf-8"`. Printing to a redirected stdout on
Windows uses cp1252, which dies on the first arrow or ellipsis, and `gh release create` then
publishes an **empty** body (it happened on 2.5.0). A body that went up wrong is fixed with
`gh release edit vNEW --notes-file ...`, which re-fires no workflow.

Creating the release fires `publish.yml` (`publish-hub` first, then `publish`, which needs it).
The tag push fires `hub-image.yml`. The merge fired `docs.yml`.

## Step 7 — Watch until deployed

```bash
gh run list --limit 10 --json workflowName,headBranch,status,conclusion,databaseId,url
gh run watch <run-id> --exit-status
```

Watch `Publish to PyPI` (both jobs), `Publish Hub Docker image` (tag pushes build it: every 2.x tag has) and `Docs` (from the merge; it deploys GitHub Pages). The
`check-build` skill gives a one-screen table (`skill: check-build, args: vNEW`).

On a failure:
- **`publish-hub` failed** — nothing reached PyPI; fix, then `gh run rerun <id>`. If the fix needs
  a code change, it is a new commit on master, and the tag must move *before* anything is uploaded:
  delete and recreate the release and tag on the fixed commit.
- **`publish-hub` succeeded, `publish` failed** — the Hub `NEW` is on PyPI and immutable. Re-run the
  failed job if the cause was transient. If code must change, release `NEW+1` (patch); never try to
  re-upload `NEW`.
- **The Docker image failed** — independent of PyPI; fix and re-run with `workflow_dispatch` on the
  tag (`gh workflow run hub-image.yml --ref vNEW`).

## Step 8 — Verify the artefact, not the workflow

PyPI's index can lag a minute or two after the upload.

```bash
py -3.11 -m venv "$TEMP/aw-verify-NEW"
"$TEMP/aw-verify-NEW/Scripts/python" -m pip install --no-cache-dir agentweave-ai==NEW
"$TEMP/aw-verify-NEW/Scripts/agentweave" --version                 # says NEW
"$TEMP/aw-verify-NEW/Scripts/python" -m pip show agentweave-hub    # Version: NEW
"$TEMP/aw-verify-NEW/Scripts/agentweave" doctor                    # reads no project state
docker manifest inspect ghcr.io/gutohuida/agentweave-hub:NEW >/dev/null && echo image-ok   # if docker is present
curl -s https://gutohuida.github.io/AgentWeave/<a page you changed>/ | grep -c "<a heading you added>"   # the site has no changelog page
```

Remove the verify venv afterwards. Do not install into, or restart, anything the operator runs.

## Step 9 — Report

Tell the operator: the version and why that level, the PR and merge commit, the tag and release
URL, each workflow's result, what the clean install printed, and anything that went wrong and how it
was fixed. If this run found a step that this skill or `release-process.md` gets wrong, fix both in
a follow-up PR and say so.
