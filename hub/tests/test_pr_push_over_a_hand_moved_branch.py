"""A build branch moved by hand to the content the Hub pushes is not a foreign push (LOCDN-10).

LOCDN-7's landing stuck at did_not_land: the build branch on GitHub was fast-forwarded by hand to
the task's head, the Hub's single commit held that same tree, and the lease on the commit the Hub
last pushed refused it as "somebody else pushed". Real git against a local bare repository.
"""

from __future__ import annotations

from hub import pull_requests

from .test_task_integration import commit_on_branch, git, make_repo

BRANCH = "agentweave/build/build-x"
REF = f"refs/heads/{BRANCH}"


def _setup(tmp_path):
    bare = tmp_path / "remote.git"
    git(tmp_path, "init", "-q", "--bare", str(bare))
    repo = tmp_path / "repo"
    repo.mkdir()
    main = make_repo(repo)
    git(repo, "remote", "add", "origin", str(bare))
    git(repo, "push", "-q", "origin", "main")
    first = commit_on_branch(repo, "work", "alpha.py", "a = 1\n")
    pushed = pull_requests.push(
        repo, "origin", BRANCH, first, main, None, single_commit=True, message="build"
    )
    assert pushed.sha, pushed.error
    task_head = commit_on_branch(repo, "work", "beta.py", "b = 2\n", create=False)
    return bare, repo, main, pushed.sha, task_head


def _remote(bare):
    return git(bare, "rev-parse", "--verify", "--quiet", REF).stdout.strip()


def _move_by_hand(tmp_path, bare, sha_source_repo, sha):
    """Push *sha* to the build branch from a checkout that is not the Hub's."""
    git(sha_source_repo, "push", "-q", "--force", str(bare), f"{sha}:{REF}")


def test_a_branch_moved_by_hand_to_the_same_tree_is_replaced(tmp_path):
    bare, repo, main, last_pushed, task_head = _setup(tmp_path)
    _move_by_hand(tmp_path, bare, repo, task_head)
    assert _remote(bare) == task_head

    pushed = pull_requests.push(
        repo, "origin", BRANCH, task_head, main, last_pushed, single_commit=True, message="build"
    )

    assert pushed.sha, pushed.error
    assert not pushed.refused
    assert _remote(bare) == pushed.sha
    assert git(repo, "rev-parse", f"{pushed.sha}^").stdout.strip() == main
    tree = git(repo, "rev-parse", f"{task_head}^{{tree}}").stdout.strip()
    assert git(bare, "rev-parse", f"{pushed.sha}^{{tree}}").stdout.strip() == tree


def test_a_branch_moved_by_hand_to_other_content_is_still_refused(tmp_path):
    bare, repo, main, last_pushed, task_head = _setup(tmp_path)
    theirs = commit_on_branch(repo, "theirs", "theirs.py", "t = 1\n")
    _move_by_hand(tmp_path, bare, repo, theirs)

    pushed = pull_requests.push(
        repo, "origin", BRANCH, task_head, main, last_pushed, single_commit=True, message="build"
    )

    assert pushed.sha is None
    assert pushed.refused
    assert "refused the push" in pushed.error
    assert _remote(bare) == theirs
