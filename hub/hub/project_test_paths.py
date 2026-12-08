"""Which of a project's files are tests (`evidence-is-shown-to-fail-without-the-change-and-test-
edits-are-visible`, FR-13, D8).

A test report does not reliably name a test's file (pytest's xunit2 leaves it empty), so which
files are tests is stated once per project, in any language, as a list of globs: `Project.test_paths`,
NULL meaning `DEFAULT_TEST_PATHS`. The fails-on-base probe lays the branch's test files over the
old code by it, and the reviewer's test-edit list reads removed lines only from them. The globs are
`project_checks.path_matches`'s: `**` crosses directories, `*` and `?` do not.
"""

from __future__ import annotations

from typing import Any, Iterable, List, Optional, Sequence

from .project_checks import path_matches

#: The patterns a project whose `test_paths` is NULL has.
DEFAULT_TEST_PATHS = ("tests/**", "**/test_*", "**/*_test.*", "**/*.test.*", "**/*.spec.*")


def patterns_of(project: Optional[Any]) -> List[str]:
    """*project*'s test-file patterns: its own, or `DEFAULT_TEST_PATHS` where it has none."""
    stored = getattr(project, "test_paths", None) if project is not None else None
    if isinstance(stored, list) and stored:
        return [str(pattern) for pattern in stored]
    return list(DEFAULT_TEST_PATHS)


def is_test_file(path: str, patterns: Sequence[str]) -> bool:
    """Whether the repository-relative *path* is a test file by *patterns*."""
    path = path.replace("\\", "/")
    return any(path_matches(pattern, path) for pattern in patterns)


def among(paths: Iterable[str], patterns: Sequence[str]) -> List[str]:
    """The test files among *paths*, in their order."""
    return [path for path in paths if is_test_file(path, patterns)]
