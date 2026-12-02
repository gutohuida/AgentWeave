"""The Hub's pull-request hosts (`the-pull-request-host-is-one-interface`): one `PullRequestHost`
per host, chosen by `select`. `base` holds the interface and the selection; `github` is the only
host. A test registers a fake host by setting `base.HOSTS`."""

from .base import (
    AUTO,
    HOST_CLI_MISSING,
    HOST_CLI_NOT_SIGNED_IN,
    HOST_SETTING_VALUES,
    NO_HOST_REMOTE,
    CommitChecks,
    Problem,
    PullRequestHost,
    RequiredChecks,
    Selected,
    readiness,
    select,
)

__all__ = [
    "AUTO",
    "HOST_CLI_MISSING",
    "HOST_CLI_NOT_SIGNED_IN",
    "HOST_SETTING_VALUES",
    "NO_HOST_REMOTE",
    "CommitChecks",
    "Problem",
    "PullRequestHost",
    "RequiredChecks",
    "Selected",
    "readiness",
    "select",
]
