"""SQLAlchemy ORM models — 5 tables, all scoped to project_id."""

from datetime import datetime, timezone
from typing import Any, Dict, List, Optional

from sqlalchemy import (
    JSON,
    BigInteger,
    Boolean,
    CheckConstraint,
    DateTime,
    Float,
    ForeignKey,
    Index,
    Integer,
    PrimaryKeyConstraint,
    String,
    Text,
    TypeDecorator,
    UniqueConstraint,
    text,
)
from sqlalchemy.orm import DeclarativeBase, Mapped, mapped_column, relationship, validates


def _now() -> datetime:
    return datetime.now(timezone.utc)


class UTCDateTime(TypeDecorator):
    """`DateTime(timezone=True)`, corrected for SQLite.

    SQLite has no timezone storage, so a value written aware comes back out of the DBAPI naive —
    even though every column using this type is declared timezone-aware and every value this
    codebase writes is already UTC (`_now()` above). Left alone, that naive value crosses the API
    boundary with no offset, and every client that parses it (see `hub/ui/src/lib/hubTime.ts`)
    reads a bare date-time string as *local* time — wrong by that machine's offset from UTC.

    This relabels a naive result as UTC on the way out of the database, once, here, instead of at
    each of the three call sites (`agent_status.py`, `api/v1/agents.py`, `scheduler.py`) that used
    to do it themselves for values they needed to compare in-process, and instead of the every
    place a `.isoformat()` or a Pydantic response schema turns a loaded column into a string.
    """

    impl = DateTime(timezone=True)
    cache_ok = True

    def process_result_value(self, value: Optional[datetime], dialect: Any) -> Optional[datetime]:
        if value is not None and value.tzinfo is None:
            return value.replace(tzinfo=timezone.utc)
        return value


class Base(DeclarativeBase):
    pass


PROJECT_DIRECTORY_STATES = (
    "unbound",
    "available",
    "missing",
    "unreadable",
    "not_directory",
    "identity_conflict",
)


class Project(Base):
    __tablename__ = "projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    hop_budget: Mapped[int] = mapped_column(Integer, default=6, server_default="6", nullable=False)
    turn_delivery_cap: Mapped[int] = mapped_column(
        Integer, default=10, server_default="10", nullable=False
    )
    agent_budget: Mapped[int] = mapped_column(
        Integer, default=8, server_default="8", nullable=False
    )
    allow_agent_jobs: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    token_budget: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    charters_seeded: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    working_directory: Mapped[Optional[str]] = mapped_column(String(4096), nullable=True)
    path_key: Mapped[Optional[str]] = mapped_column(String(4096), nullable=True, unique=True)
    directory_state: Mapped[str] = mapped_column(
        String(32), default="unbound", server_default="unbound", nullable=False
    )
    last_opened_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    last_seen_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # "truncate" | "generate". Truncation is the floor and the default: a conversation is named
    # the moment its first message lands, so the rail never shows an identifier and a generation
    # failure changes nothing structural. Generating is an opt-in to spending tokens on titles.
    conversation_title_mode: Mapped[str] = mapped_column(
        String(16), default="truncate", server_default="truncate", nullable=False
    )
    # Which of the project's runners does the titling. Null under "truncate", and null under
    # "generate" means "no runner chosen yet" — which the titling path treats as truncate.
    # Deliberately not a ForeignKey: `runners.project_id` already points here, and closing the
    # loop would make the two tables unsortable for DDL. Validated where it is set instead.
    conversation_title_runner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # What a task with no spec is named by (`readable_ids`). Null only on a row nothing has named yet.
    acronym: Mapped[Optional[str]] = mapped_column(String(5), nullable=True)

    # --- Integration ---
    # The branch approval merges into. Null means "not chosen", which is not an error: nothing
    # merges, approval is unaffected, and coverage keeps reporting exactly what it reported before.
    #
    # Deliberately not defaulted from `MAIN_BRANCH_NAMES`. Guessing is safe for a read-only report,
    # where a wrong guess costs an `unknown`; it is not safe for an operation that writes commits,
    # where a wrong guess puts work in a branch the operator never chose. The guess survives as a
    # suggestion offered at setup, and takes effect only once someone accepts it.
    main_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # The main tip the main watch last accounted for (`main_watch`, migration 0154). Persisted so a
    # restart neither loses a move made while the Hub was down nor raises one twice; null until the
    # first look, which records the tip and raises nothing.
    main_tip_seen: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Whether a build may land as a GitHub pull request (`a-build-lands-as-one-pull-request`,
    # FR-1, migration 0168). Off until the operator turns it on: pushing publishes the work.
    pr_landing: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Which pull-request host the project's PRs are on (`the-pull-request-host-is-one-interface`,
    # FR-4, migration 0200): `auto` detects it from the remote URL, `github` treats the remote as
    # GitHub at the hostname it really reaches (`pr_hosts.HOST_SETTING_VALUES`, `pr_hosts.select`).
    pr_host: Mapped[str] = mapped_column(
        String(32), default="auto", server_default="auto", nullable=False
    )
    # Whether a repository's own OpenCode configuration (its opencode.json and .opencode/) applies
    # to this project's OpenCode agent runs (`opencode-is-a-fourth-runner`, FR-13, D7, migration
    # 0204): `ignored`, the default, or `honoured`. The constraint is the column's own, so 0204's
    # downgrade can drop the column with a plain `DROP COLUMN`.
    opencode_repo_config: Mapped[str] = mapped_column(
        String(8),
        CheckConstraint(
            "opencode_repo_config IN ('ignored', 'honoured')",
            name="ck_projects_opencode_repo_config",
        ),
        default="ignored",
        server_default="ignored",
        nullable=False,
    )
    # The OpenCode providers set up through the Hub for this project (`opencode-is-a-fourth-runner`
    # D6, migration 0205): `[{provider, api_key_var}]`, an OpenCode provider id and the *name* of
    # the variable in the Hub's environment holding its key. The key itself is stored nowhere.
    # NULL is none. Written only by `opencode_signin`'s add and remove.
    opencode_providers: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Whether the Hub keeps the local main and the remote's main at one commit (`local-and-github-
    # main-stay-in-sync`, D9, migration 0199): fetch, bring in, send out (`main_sync`). Migrated to
    # `pr_landing`'s value; turning PR landing on later turns it on too, unless the operator set it
    # themselves (`main_sync_set_by_operator`). Off for a new project.
    main_sync: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    main_sync_set_by_operator: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Retired and never read (`a-pull-request-build-lands-every-task-without-hand-repairs-and-says-
    # truthfully-what-landed`, FR-2, D1): it squashed a build into one commit at push time. Left in
    # place rather than dropped, so no migration touches live data.
    pr_single_commit: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # 'The PR's CI is the full check' (`the-pr-s-ci-is-the-full-check`, FR-1, migration 0169): a PR
    # build's approved tasks are pushed without the local landing-phase checks, and the PR's CI
    # decides. Off until the operator turns it on; only with `pr_landing` on.
    pr_ci_full_check: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The check names that count when GitHub marks none required on the PR's base (FR-3).
    pr_ci_check_names: Mapped[Any] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    # Minutes between asks while a counted check is pending, and after which asking stops (FR-10).
    pr_ci_interval_minutes: Mapped[int] = mapped_column(
        Integer, default=2, server_default="2", nullable=False
    )
    pr_ci_cutoff_minutes: Mapped[int] = mapped_column(
        Integer, default=60, server_default="60", nullable=False
    )
    # Whether the project's AGENTS.md is its instructions
    # (`a-new-project-starts-as-a-git-repository-with-an-agents-md`, FR-11, migration 0173). On
    # when AgentWeave created the file, otherwise only by the operator's opt-in; off is today's
    # behaviour, the `project_instructions` row. That row is kept, unread, while this is on.
    instructions_in_agents_md: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The folder this project's history archive is written in (`history-stays-bounded`, D8, migration
    # 0197). NULL: `<directory of the Hub's database file>/archives`. `history_archive_previous` is
    # the archive file written before the last change of folder, left in place and named in a
    # warning (FR-9).
    history_archive_folder: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    history_archive_previous: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # --- Evidence retention (UNUSED) ---
    # Nothing reads or writes this column. It held a retention policy that no cleaner ever applied;
    # the setting and its route were removed (F558, `overhaul-evidence-retention`). The column stays
    # because dropping it is a migration. Build a cleaner and reuse it only if disk use ever matters.
    evidence_retention: Mapped[str] = mapped_column(
        String(16), default="never", server_default="never", nullable=False
    )
    # The project's checks (`approval-runs-the-projects-checks`): an ordered list of
    # `{"name", "command", "timeout_seconds"}` the Hub runs on the work a task's approval would
    # merge. Set only by the operator. Null or empty means no checks, and approval is unchanged.
    checks: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # The generated files (`generated-files-are-rebuilt-when-work-lands-instead-of-sending-it-back`,
    # FR-1): `{paths, command, timeout_seconds}`, the globs of files a command rebuilds from other
    # files. Set only by the operator. Null means none, and every conflict sends the task back.
    generated_files: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Whether every process a check run starts runs below normal scheduling priority, so the
    # operator's own work on the machine comes first (`checks-know-their-phase-and-give-way-to-the-
    # user`, FR-5, migration 0161). Off for new and existing projects (FR-6).
    checks_give_way: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The path patterns of the project's test files (`evidence-is-shown-to-fail-without-the-change-
    # and-test-edits-are-visible`, FR-13, D8, migration 0212): a JSON list of globs, which the
    # fails-on-base probe and the test-edit list read to tell test files from the rest. NULL is
    # `test_paths.DEFAULT_TEST_PATHS`; set only by the operator.
    test_paths: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Quarantine (`the-slow-checks-run-once-per-landing-not-once-per-task-and-flaky-tests-are-
    # quarantined`, FR-9, migration 0182): a test whose flake rate, counting a flip just recorded,
    # is above `quarantine_threshold` is quarantined; it leaves after `quarantine_exit_passes`
    # consecutive passes. Read at each decision (`quarantine`), so a change needs no restart.
    quarantine_threshold: Mapped[float] = mapped_column(
        Float, default=0.05, server_default="0.05", nullable=False
    )
    quarantine_exit_passes: Mapped[int] = mapped_column(
        Integer, default=20, server_default="20", nullable=False
    )
    # Whether one profile may run several turns at once on different work (`one-profile-runs-many-
    # turns-at-once-on-different-tasks`, FR-15, migration 0183). Off for new and existing projects:
    # off, each profile runs one turn at a time as before. Read at each start, so no restart.
    profiles_run_in_parallel: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    # --- Reach (reach-1019, `hub/hub/reach.py`) ---
    # The posture every agent's run gets when neither its conversation nor the agent states one;
    # NULL is the runner's built-in posture. An agent's own `default_permission_mode` wins over it
    # in either direction.
    default_permission_mode: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Extra roots (`read`/`readwrite`) and hosts the workspace judge allows: `{"roots": [...],
    # "hosts": [...]}`. NULL grants nothing beyond the workspace.
    reach_grants: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    # --- Checkpointing ---
    # "off" | "offered" | "automatic".
    #
    # A **new** project starts at "offered"; the column default stays "off" so nothing changes for
    # a project that already exists. The original reasoning — "a project should not start spending
    # tokens on generation, or cutting conversations over, because it was upgraded" — is about
    # upgrade safety, and it still holds: `server_default` is what an existing row kept, and no
    # migration rewrites it.
    #
    # "offered" spends nothing on its own. `CheckpointPolicy.enabled` is
    # `mode in ("offered", "automatic")` while only `automatic` acts unasked, so the token
    # argument protects "automatic" and never reached "offered".
    #
    # Starting at "off" made the whole mechanism invisible: a loop's continuity between firings
    # *is* its checkpoint (design D5, tasks 7.1-7.3, 9.1), so a fresh project's loops silently had
    # no memory at all, and finding that out took three firings and a database query
    # (human-only check 13.2, 2026-08-19).
    checkpoint_mode: Mapped[str] = mapped_column(
        String(16), default="offered", server_default="off", nullable=False
    )
    # One mode plus one value, never two nullable value columns — "150 000 tokens" and "50%" are
    # the same setting expressed differently, and two columns make "both set" representable.
    #
    # `percent` holds 0-100. `tokens` holds a **canonical token count** (150 000), not the
    # thousands an operator types: entry units belong to the surface that collects them, and a
    # column whose meaning depends on another column's *units* as well as its mode is one
    # indirection too many.
    checkpoint_threshold_mode: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    checkpoint_threshold_value: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Where notes are requested. Same mode as the cutover threshold and necessarily earlier —
    # notes written from an already-degraded context are themselves degraded.
    checkpoint_notes_value: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Which runner and model generate checkpoints. Not a ForeignKey, for the same reason
    # `conversation_title_runner_id` is not.
    checkpoint_runner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    checkpoint_model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    # Whether a successor starts working the moment it is handed its checkpoint.
    #
    # Off by default, because a turn nobody asked for costs tokens. But leaving it off and saying
    # nothing else made the successor a dead end: the checkpoint sat in its queue and the only way
    # to start it was to type a message, which is a strange thing to have to invent when the whole
    # point is that the work continues. Off now means an explicit Continue button instead.
    checkpoint_auto_continue: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    api_keys: Mapped[List["ApiKey"]] = relationship(back_populates="project")
    messages: Mapped[List["Message"]] = relationship(back_populates="project")
    tasks: Mapped[List["Task"]] = relationship(back_populates="project")
    questions: Mapped[List["Question"]] = relationship(back_populates="project")
    jobs: Mapped[List["AIJob"]] = relationship(back_populates="project")
    agents: Mapped[List["Agent"]] = relationship(back_populates="project")
    queue_entries: Mapped[List["InboundQueueEntry"]] = relationship(back_populates="project")
    conversations: Mapped[List["Conversation"]] = relationship(back_populates="project")
    turn_usages: Mapped[List["TurnUsage"]] = relationship(back_populates="project")
    runners: Mapped[List["Runner"]] = relationship(back_populates="project")
    charters: Mapped[List["Charter"]] = relationship(back_populates="project")

    __table_args__ = (
        CheckConstraint(
            "directory_state IN ('unbound', 'available', 'missing', 'unreadable', "
            "'not_directory', 'identity_conflict')",
            name="ck_projects_directory_state",
        ),
    )


class DeletedProject(Base):
    """A project id this database deleted (migration 0128).

    `a-deleted-project-stays-deleted` (F609, fix-D1). Opening a folder whose marker names one of
    these registers a new project under a new id instead of adopting the marker's id, so nothing of
    the deleted project comes back. No `project_id` column on purpose: the delete sweeps every table
    that has one, and this row must outlive the project it names.
    """

    __tablename__ = "deleted_projects"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    deleted_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class Agent(Base):
    """Agent configuration and self-registration status."""

    __tablename__ = "agents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # What this agent is for, in the operator's own words. Never injected into a turn — the
    # charter is what tells an agent how to behave, and a second field that also shaped behaviour
    # would leave two places to look when an agent acts wrongly. This one is for the human
    # reading a roster of six similarly named agents.
    description: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    config: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Assigned once at registration by arrival order within the project, never derived
    # from the name (a rename must not change it). Persists across restarts because it
    # lives on this row, not in memory. The palette cycles once index >= palette length.
    color_index: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    runner_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("runners.id"), nullable=True
    )
    charter_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("charters.id"), nullable=True
    )
    # How long this agent waits on the operator, in seconds. NULL means the built-in default —
    # deliberately not a copy of it, because a row storing today's number would keep saying it
    # after the default moved, pinning every existing agent to a value nobody chose.
    permission_timeout_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    question_timeout_seconds: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # What this agent may do when the conversation has not said. One of the postures the model
    # catalog declares, or NULL for the built-in default — the same reasoning as the waiting
    # settings above: a row storing today's default would keep saying it after the default moved.
    # This is the same choice the composer's Permissions pill makes, applied when no run states
    # one, which is why it is not a vocabulary of its own.
    default_permission_mode: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # This agent's own reach grants (reach-1019), replacing the project's whole; NULL inherits the
    # project's, and an empty object narrows this agent to its workspace.
    reach_grants: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Per-agent overrides of the project's checkpoint policy. All three are NULL for an agent
    # that inherits.
    #
    # An override replaces the **whole** threshold — mode and value together, never one field of
    # it. Resolving field-by-field lets an agent inherit `percent` from the project and supply a
    # value of `150`, which reads as "150%" and never fires. `checkpoint_threshold_mode` being
    # non-NULL is what marks the agent as overriding at all.
    checkpoint_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    checkpoint_threshold_mode: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    checkpoint_threshold_value: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    checkpoint_notes_value: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # Two independent grants, both closed by default.
    #
    # Separate because summary access is not transcript access. A checkpoint is a deliberate,
    # bounded distillation; `recall` returns another agent's raw recorded output verbatim. An
    # agent that may read what a peer concluded need not be able to read everything that peer's
    # tools ever printed, and one flag would make the narrower grant inexpressible.
    #
    # These live on the Agent row and nowhere else. A charter is behaviour text the model reads;
    # if it could widen access, then prose an agent can be persuaded to write would be an
    # authorisation mechanism.
    can_read_checkpoints: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    can_recall: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Whether this agent may *accept* evidence for a requirement. Producing evidence is open to
    # anyone; accepting it is the controlled act, because the artifact is a fact and the claim about
    # what it proves is not.
    #
    # Deliberately not a role — the role subsystem was deleted and must not return — and
    # deliberately not conferred by a charter, for the reason above these two flags: a charter says
    # how an agent behaves, and behaviour is not authority. A "Verifier" charter may well describe
    # such an agent; it grants it nothing.
    can_accept_evidence: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Whether this agent may tidy the project's specification corpus: fold built changes into
    # capabilities, edit capabilities, mark documents superseded, set roadmap slices (`spec_tidy`,
    # `an-agent-the-operator-trusts-can-tidy-the-specs`, migration 0172). Written only by the
    # operator's agent PATCH, for the reason above. It never extends to the operator's own acts:
    # approving, archiving, holding and deciding evidence stay refused whatever it says.
    can_admin_specs: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # An agent is archived, never deleted — its conversations, runs and messages keep their
    # attribution, and archival is reversible. Mirrors `Conversation.lifecycle` deliberately:
    # the two are the same act at different scopes, and giving them different vocabularies
    # would make the rail's two "archived" listings read as unrelated features.
    # `server_default` as well as `default`: 0038 adds the column with one, so without it here a
    # freshly created database and an upgraded one would disagree on the schema — and any writer
    # that does not go through the ORM (migration backfills, and the raw inserts the migration
    # tests use to build historical states) would hit a NOT NULL failure.
    lifecycle: Mapped[str] = mapped_column(
        String(16), default="open", server_default="open", nullable=False
    )
    archived_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # The profile this agent was folded into (its name); group by coalesce(folded_into, name) for
    # per-profile analysis. NULL for an agent never folded. Set once by the fold, which also
    # archives the agent; never cleared (a fold is one way).
    folded_into: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )

    project: Mapped["Project"] = relationship(back_populates="agents")

    __table_args__ = (
        # Unique: every lookup in the Hub addresses an agent as (project_id, name), so two
        # matching rows make `scalar()` return whichever the database hands back first.
        # Registration already refuses a duplicate with 409, but it SELECTs then INSERTs, and
        # two concurrent registrations interleave through that gap. See migration 0063.
        Index("ix_agents_project_name", "project_id", "name", unique=True),
        CheckConstraint("lifecycle IN ('open', 'archived')", name="ck_agents_lifecycle"),
    )


RUNNER_CLIS = ("claude", "codex", "copilot", "opencode")
# The CLIs a new project is given a default runner for, each on its CLI's own sign-in and default
# model. OpenCode is not among them (`opencode-is-a-fourth-runner`): its runner names a model of a
# provider it can reach, which the operator chooses when they add it to a pool.
SEEDED_RUNNER_CLIS = ("claude", "codex", "copilot")
# How a Copilot runner reaches Copilot (`copilot-runs-through-its-sdk...` D1): over ACP, or through
# GitHub's Copilot SDK. Only a Copilot runner may hold one; NULL reads as `acp`.
RUNNER_TRANSPORTS = ("acp", "sdk")


class Runner(Base):
    """Reusable execution capability an agent is bound to: which CLI, which model.

    Project-scoped. Distinct from `Agent` (roster identity) and `Charter` (behavior) —
    see openspec/changes/runner-agent-charter-separation/design.md for the three-way
    split this replaces the old fixed-role system with. `flags` is a freeform,
    optional escape hatch for future per-runner CLI-flag overrides; nothing populates
    it yet.
    """

    __tablename__ = "runners"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    cli: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    flags: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # A Copilot runner's model provider, `{type, base_url, api_key_var}` (migration 0118;
    # a-copilot-agent-uses-hooks-and-its-own-agents design D7). `api_key_var` names a variable in
    # the Hub's environment; the key itself is stored nowhere. NULL: the CLI's own subscription.
    provider_config: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # A Copilot runner's transport, one of `RUNNER_TRANSPORTS` (migration 0201; `copilot-runs-
    # through-its-sdk-with-a-context-window-you-choose` D1). NULL, which every runner stored before
    # the column has, reads as `acp`; any other CLI's runner keeps it NULL (the routes refuse one).
    transport: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )

    project: Mapped["Project"] = relationship(back_populates="runners")

    __table_args__ = (
        # Written from RUNNER_CLIS so the tuple and the constraint cannot drift: a CLI the schema
        # admits and the database refuses surfaces as `POST /runners`' 409 "already exists"
        # (its IntegrityError branch), a false sentence. Migration 0112 widened it for copilot, 0204
        # for opencode.
        CheckConstraint(
            "cli IN (" + ", ".join(f"'{cli}'" for cli in RUNNER_CLIS) + ")",
            name="ck_runners_cli",
        ),
        Index("ix_runners_project_name", "project_id", "name"),
    )


class AgentPoolEntry(Base):
    """One entry of a profile's pool: a project runner plus an optional reasoning effort
    (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-1, migration 0186).

    A pool that is not empty has exactly one `is_default` entry, and `Agent.runner_id` always
    names that entry's runner (FR-4), so every reader of `runner_id` keeps working. Both are
    written only through `agent_pool`, which is what keeps them agreeing. `effort` is a value of
    the runner's CLI's catalog `effort` control; NULL leaves it to the CLI. An entry is identified
    by its runner and effort: "Opus high" and "Opus medium" are two entries.
    """

    __tablename__ = "agent_pool_entries"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent_id: Mapped[str] = mapped_column(String(64), ForeignKey("agents.id"), nullable=False)
    runner_id: Mapped[str] = mapped_column(String(64), ForeignKey("runners.id"), nullable=False)
    effort: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    is_default: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The order the operator listed the entries in; the settings page and Build show it.
    position: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_agent_pool_entries_agent", "agent_id"),
        Index("ix_agent_pool_entries_runner", "runner_id"),
    )


class Charter(Base):
    """Authored behavior content an agent is bound to.

    Project-scoped. Replaces the fixed 21-entry role-guide list; seeded once from the
    previously-bundled role guides (see runner-agent-charter-separation design.md) and
    freely editable thereafter through the Hub UI.
    """

    __tablename__ = "charters"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )

    project: Mapped["Project"] = relationship(back_populates="charters")

    __table_args__ = (Index("ix_charters_project_name", "project_id", "name"),)


class ApiKey(Base):
    __tablename__ = "api_keys"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)  # aw_live_...
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    label: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    project: Mapped["Project"] = relationship(back_populates="api_keys")


class OperatorCredential(Base):
    """Instance-local operator secret; deliberately carries no project identity."""

    __tablename__ = "operator_credentials"

    id: Mapped[str] = mapped_column(String(128), primary_key=True)
    label: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    revoked: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


CONVERSATION_LIFECYCLES = ("open", "archived")

# Where a conversation came from, recorded at creation and immutable thereafter. `handoff` and
# `spec` are accepted with no producer yet — deliberately, so that retrofitting a producer later
# does not leave every conversation predating it recorded as something it wasn'''t.
#
# `divergence` is the Hub opening a thread to answer a run that ended holding work nobody moved
# (finding F67). It has to be its own value: a response to an `escalate` or `restaffed` outcome
# goes to a *different* agent than the one that diverged, and a conversation belongs to one agent,
# so the diverged run'''s thread cannot be reused.
#
# `mender` is the Hub opening a thread for the mender on a stall it recorded
# (`a-stalled-project-wakes-a-doctor-that-unblocks-it`): nobody asked for it, as with `divergence`.
CONVERSATION_ORIGINS = ("operator", "peer", "handoff", "spec", "job", "divergence", "mender")

# The stored length of a title, and so the ceiling a rename is rejected above.
CONVERSATION_TITLE_MAX_LENGTH = 120

# How a project names its conversations. Truncation is the floor; generation is the opt-in.
CONVERSATION_TITLE_MODES = ("truncate", "generate")


class Conversation(Base):
    """AgentWeave-owned durable conversation, independent of provider session identity."""

    __tablename__ = "conversations"

    # Ordered by an autoincrement key, not by `created_at`, and not by the string `id` (random,
    # `conv-` + short_id() — no ordering signal at all). Two conversations can be created inside
    # the same clock tick — Windows' default timer granularity is ~15.6ms, so this is not a
    # theoretical race — and "most recent" reads (`inherit_runtime_overrides`, the override-
    # inheritance query in `conversations.py`) need a real answer, not a tied one. Same shape as
    # `TaskTransition` and `InboundQueueEntry`, which order for the identical reason.
    #
    # `primary_key=True` is deliberately not set on the column — the primary key is declared in
    # `__table_args__` instead, with an explicit name. An unnamed constraint gets whatever name
    # SQLAlchemy or SQLite happens to assign, and the migration that moved the primary key onto
    # this column (0073) has to `drop_constraint` it by name on downgrade; a database built by
    # `create_all` from this model must produce the identical name, or the downgrade cannot find
    # what to drop. Same reasoning for `id`'s unique constraint.
    sequence: Mapped[int] = mapped_column(Integer, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    provider_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    # The CLI (`claude`, `codex`, `copilot`, or `copilot-sdk` for a session Copilot's SDK made, D2
    # of `copilot-runs-through-its-sdk...`) whose session `provider_session_id` is, or NULL when
    # that is not known: a session the operator typed, a job's stored id, one an agent reported
    # about itself, or one that predates the column and no completed run could attribute. A
    # session is resumed only by the CLI that made it, so a launch compares this with the bound
    # runner's CLI (`rebinding-an-agents-runner-starts-clean`). Written only with the session id,
    # through `conversations.set_provider_session`; a ratchet test refuses any other assignment.
    provider_session_cli: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    lifecycle: Mapped[str] = mapped_column(String(16), default="open", nullable=False)
    # Null until the conversation's first message names it. Nothing may present the id as a
    # label, so every surface that lists a titleless conversation labels it as new instead.
    title: Mapped[Optional[str]] = mapped_column(
        String(CONVERSATION_TITLE_MAX_LENGTH), nullable=True
    )
    # An operator-set title is never replaced by a generated one.
    title_set_by_operator: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    origin: Mapped[str] = mapped_column(String(16), default="operator", nullable=False)
    # Control id -> value (e.g. {"model": "claude-opus-5", "effort": "high"}), keyed by
    # control identity so a new catalog control needs no migration. Null/empty means "no
    # override" — the conversation inherits its agent's runner and the catalog's control
    # defaults (2026-08-04-hub-model-control-and-provisioning design.md).
    runtime_overrides: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # What a peer message binds to when it arrives here. Exactly one is set on a peer-bound
    # conversation, and both are NULL on every other conversation.
    #
    # A peer send that names no conversation used to land on whatever thread the recipient
    # touched most recently, which scattered one exchange across unrelated threads. Delivery is
    # keyed instead on the *sender's* conversation, so a sender's separate lines of work reach
    # separate recipient threads and a second message on the same line reaches the same one.
    #
    # `bound_sender_agent` is the senderless case — the Hub and the scheduler have no source
    # conversation, so their traffic keys on identity and gets one stable thread per sender.
    # Without it that traffic would have to fall back to recency, which is the behaviour being
    # removed.
    bound_sender_conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    bound_sender_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The line of work this conversation belongs to. Set to the conversation's own id at
    # creation; a checkpoint cutover successor inherits its predecessor's value instead of
    # minting a new one. Delivery keys on this rather than on `id` so a cutover — which replaces
    # the id — does not sever a bound conversation from the correspondents already reaching it
    # (design.md D3, conversations-continue). Same shape as `checkpoints.lineage_id`.
    lineage_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # The task this thread is about, and the durable half of the run→task binding.
    #
    # Without it only the *first* run of a conversation was ever bound: starting work from a board
    # card sent a task id, a follow-up typed into the composer did not, and nothing carried the
    # binding across turns. So a five-turn piece of work was checked once, at the end of turn one —
    # when an agent is most legitimately unfinished — and was invisible for the turn where it
    # actually stopped. The mechanism was noisiest where it mattered least and silent where it
    # mattered most (`2026-08-10-blocked-and-conversation-binding`).
    #
    # A run still records its own `Run.task_id` (design D6). Transitions and divergences are
    # attributed to a run, and an integrity record that had to join through a conversation to say
    # which task it was about would be weaker for it.
    #
    # Released explicitly, or automatically when the bound task reaches a terminal status. Never
    # inferred from what the operator seems to be talking about: a wrong guess silently stops
    # checking a run, and a mechanism that quietly stops enforcing is worse than one that never
    # started (design D7).
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Where this conversation stands with its checkpoint threshold: NULL (not warned), `due`
    # (crossed, waiting on the operator), or `dismissed` (the operator chose to keep working).
    #
    # One column, not a `warned` boolean plus a `dismissed` boolean — those two make "dismissed
    # but never warned" representable, and every reader would then have to decide what that
    # meant. A successor is created NULL, so dismissing is final for a conversation and not for
    # a line of work.
    checkpoint_warning: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # The checkpoint the operator started this conversation from (`checkpoint_start.py`), or NULL.
    # Not the carry-over: a successor is found by `Checkpoint.cut_over_to_conversation_id`, and a
    # checkpoint is carried over once but may start any number of conversations. Not a ForeignKey,
    # for the reason `Checkpoint.cut_over_to_conversation_id` gives (migration `0165`).
    started_from_checkpoint_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    # Whether this conversation works in a git worktree of its own, on `thread/<agent>/<lineage>`
    # (`one-profile-runs-many-turns-at-once-on-different-tasks`, FR-13): decided once, when the
    # operator opens the chat while the project's "profiles run in parallel" switch is on, and kept
    # whatever the switch does later. False for every other conversation (job firings, peer
    # messages, chats opened while the switch was off or before the change), which share the
    # agent's `.agentweave/worktrees/<agent>`. A cutover successor inherits it with the lineage.
    own_worktree: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The document open in this conversation, which is the conversation's own (`every-spec-entry-
    # point-leads-into-the-journey`, FR-11/FR-12, design D3): set when the operator opens one here
    # or sends a message under one, cleared only by stopping exploring. The id rather than the
    # path, so a rename keeps it. NULL for every conversation from before migration `0188`.
    spec_document_id: Mapped[Optional[str]] = mapped_column(
        String(32),
        ForeignKey("spec_documents.id", ondelete="SET NULL"),
        nullable=True,
        index=True,
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )
    archived_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Who archived it (migration `0195`): `operator` from the archive route, `hub` from the archive
    # sweep (`conversation_archive`), NULL for one archived before the column or by a cutover or an
    # agent's removal. Only a `hub` one is reopened when input comes back to it (FR-15).
    archived_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    project: Mapped["Project"] = relationship(back_populates="conversations")

    __table_args__ = (
        PrimaryKeyConstraint("sequence", name="pk_conversations"),
        UniqueConstraint("id", name="uq_conversations_id"),
        CheckConstraint("lifecycle IN ('open', 'archived')", name="ck_conversations_lifecycle"),
        # `divergence` is the Hub opening a thread because a run ended holding work nobody moved
        # (finding F67). Its own value rather than a borrowed one, for migration `0058`'s reason:
        # a signal that reports something other than what it names is the defect the capability
        # exists to remove, and nobody asked for this thread.
        CheckConstraint(
            "origin IN ('operator', 'peer', 'handoff', 'spec', 'job', 'divergence', 'mender')",
            name="ck_conversations_origin",
        ),
        Index("ix_conversations_project_agent_updated", "project_id", "agent", "updated_at"),
        Index(
            "uq_conversations_project_agent_provider_session",
            "project_id",
            "agent",
            "provider_session_id",
            unique=True,
        ),
        # Migration 0196 (`screens-stop-repeating-work-on-every-read`, FR-13): the conversations
        # started from a checkpoint, which `operator_thread_ids` reads on every conversations list.
        Index(
            "ix_conversations_project_started_from_checkpoint",
            "project_id",
            "id",
            sqlite_where=text("started_from_checkpoint_id IS NOT NULL"),
        ),
    )


class Message(Base):
    __tablename__ = "messages"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    sender: Mapped[str] = mapped_column(String(64), nullable=False)
    recipient: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    subject: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    type: Mapped[str] = mapped_column(String(32), default="message", nullable=False)
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    read: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    read_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("conversations.id"), nullable=True
    )
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)

    project: Mapped["Project"] = relationship(back_populates="messages")

    __table_args__ = (
        Index("ix_messages_project_recipient", "project_id", "recipient"),
        Index("ix_messages_project_read", "project_id", "read"),
        Index("ix_messages_conversation", "conversation_id"),
    )


QUEUE_ENTRY_STATES = ("queued", "delivered", "withdrawn")
QUEUE_ORIGIN_TYPES = ("operator", "agent", "job")


class InboundQueueEntry(Base):
    """One durable item in an agent's ordered inbound queue."""

    __tablename__ = "inbound_queue_entries"

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    origin_type: Mapped[str] = mapped_column(String(16), nullable=False)
    origin_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    content: Mapped[str] = mapped_column(Text, nullable=False)
    arrived_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    hop_depth: Mapped[int] = mapped_column(Integer, nullable=False)
    state: Mapped[str] = mapped_column(String(16), default="queued", nullable=False)
    delivered_in_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    delivered_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    withdrawn_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    #: How many deliveries of this entry have failed. A failed run returns its input to the queue,
    #: where it keeps its place in arrival order — so an input whose delivery kills the runtime is
    #: served again immediately, and everything behind it waits on the one doing the killing.
    #: Without a count, an entry returned five times is indistinguishable from one never tried.
    delivery_attempts: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    #: How many deliveries of this entry the provider refused because the agent's usage allowance
    #: was spent (`a-spent-allowance-holds-the-queue`, D2 and D8). Kept apart from
    #: `delivery_attempts` because a refusal is not the entry's fault and must not move it towards
    #: being withdrawn, or its conversation towards losing its provider session; and counted at all
    #: so the next delivery can still say an earlier attempt was cut off.
    allowance_refusals: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    #: Why the Hub stopped trying. Set with `state = 'withdrawn'`, which already means "this will
    #: never be delivered" — deliberately not a fourth state, because the value is CHECK-constrained
    #: and rewriting that on SQLite means rebuilding a table the scheduler's ordering depends on.
    abandoned_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    #: Why the last delivery attempt did not start a turn, in the words the refusal used. The
    #: sibling of `abandoned_reason` for an entry that is still going to be tried: that one says
    #: why the Hub gave up, this one says why it is waiting.
    #:
    #: Recorded rather than re-derived, and that is the whole point (F97). `GET /queue/{agent}/
    #: status` re-asks a handful of read-only questions — is the agent running, is the hop budget
    #: spent, is the CLI on PATH, is the workspace there — and every refusal raised deeper inside
    #: the trigger was invisible to it. A turn refused because a peer holds the task's checkout
    #: (design D8) was reported to the operator as `waiting_count: 1, waiting_reason: null`, one
    #: second after the trigger response had carried the sentence verbatim. Restating each
    #: condition in the status route would put two copies of every refusal in the codebase and
    #: leave the next one invisible again; this way the status route asks what happened instead of
    #: guessing what might have.
    waiting_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    message_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    session_mode: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("conversations.id"), nullable=True
    )
    work_dir: Mapped[Optional[str]] = mapped_column(String(4096), nullable=True)
    #: The specification document the operator had open when they sent this input, when it came
    #: from the specification workspace. Carried on the entry rather than through the scheduler
    #: call because a busy agent's turn starts from a later call than the one that queued it.
    spec_document: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    #: The task this input is about, when a delegation named one. Carried on the entry for the same
    #: reason `spec_document` is: a busy agent's turn starts from a later scheduler call than the
    #: one that queued this, so anything passed through the call is lost by the time the run exists.
    #: Read at spawn to bind the receiving run (`2026-08-10-run-task-binding`, design D3).
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: Set when this entry is the Hub's answer to a divergence, naming the run that diverged. The
    #: retry bound lives on the *run*, and a queued response becomes a run in a later call — so
    #: like `task_id` this must survive the queue, or a chain cannot see its own source and cannot
    #: be bounded (design D8).
    divergence_source_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: Set when this entry starts a **review** turn, naming the task whose finished work is being
    #: reviewed. Survives the queue for the same reason `task_id` does, and is deliberately not
    #: `task_id` itself: that one is the task this run is working on and binds the run to it, this
    #: one is the task the run is inspecting. Collapsing them would make a reviewer look like the
    #: task's author to every consumer of the binding.
    review_task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: The scheduled job that queued this entry, so the cause survives to the dispatch that stages
    #: the review (`a-flows-own-moves-are-recorded-as-the-flows`, D2). Not a ForeignKey.
    job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    #: Set on the checkpoint entry a cutover queues while the project's auto-continue is off: the
    #: successor's conversation does not start until the operator presses Continue or writes into
    #: it (`a-held-successor-waits-for-continue`, F598). A flag rather than a state, because the
    #: entry is still queued input; and stored rather than derived from the live setting, because a
    #: Continue pressed while the agent is running has to survive to that run's end.
    awaits_continue: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )

    project: Mapped["Project"] = relationship(back_populates="queue_entries")

    __table_args__ = (
        # `checkpoint` is the Hub handing a successor conversation its predecessor's checkpoint.
        # Deliberately its own value rather than borrowed: under `automatic` no operator asked
        # for it and no agent sent it, so both `operator` and `agent` would misstate where it
        # came from — and a signal that reports something other than what it names is the exact
        # defect this capability exists to remove.
        # `divergence` is the Hub answering a bound run that ended without moving its task —
        # a retry of the same agent, or an escalation to a stronger one. Its own value for the
        # same reason `checkpoint` is: no operator asked for it and no agent sent it, so both
        # would misstate where it came from, in the queue the operator reads.
        # `evidence` is the Hub telling an agent that a decision it was refused, because the run
        # that recorded the evidence was still running, is open now. Its own value for the same
        # reason: no operator asked for it and no agent sent it.
        CheckConstraint(
            "origin_type IN ('operator', 'agent', 'job', 'checkpoint', 'divergence', 'evidence', "
            "'mender')",
            name="ck_inbound_queue_origin_type",
        ),
        CheckConstraint(
            "state IN ('queued', 'delivered', 'withdrawn')", name="ck_inbound_queue_state"
        ),
        CheckConstraint("hop_depth >= 0", name="ck_inbound_queue_hop_depth"),
        CheckConstraint(
            "(origin_type = 'operator' AND origin_agent IS NULL) OR "
            "(origin_type = 'agent' AND origin_agent IS NOT NULL) OR "
            "(origin_type = 'job' AND origin_agent IS NULL) OR "
            "(origin_type = 'checkpoint' AND origin_agent IS NULL) OR "
            "(origin_type = 'divergence' AND origin_agent IS NULL) OR "
            "(origin_type = 'evidence' AND origin_agent IS NULL) OR "
            "(origin_type = 'mender' AND origin_agent IS NULL)",
            name="ck_inbound_queue_origin_agent",
        ),
        Index(
            "ix_inbound_queue_project_agent_state_arrival",
            "project_id",
            "agent",
            "state",
            "sequence",
        ),
        Index("ix_inbound_queue_delivered_run", "delivered_in_run_id"),
        Index("ix_inbound_queue_conversation_state", "conversation_id", "state", "sequence"),
        # Migration 0196 (`screens-stop-repeating-work-on-every-read`, FR-13): the conversations
        # the operator wrote in, which `operator_thread_ids` reads on every conversations list.
        # Covering and partial: without it the read walked every entry's row, content and all.
        Index(
            "ix_inbound_queue_operator_threads",
            "project_id",
            "conversation_id",
            sqlite_where=text(
                "origin_type = 'operator' AND task_id IS NULL AND review_task_id IS NULL "
                "AND conversation_id IS NOT NULL"
            ),
        ),
    )


class AcronymCounter(Base):
    """An acronym held in a project, and the last number minted under it (`readable_ids`).

    Kept when the task or the document goes, because a number is never used again. Not a foreign key
    for the reason on `Task.spec_document_id`; project deletion clears it as project-scoped.
    """

    __tablename__ = "acronym_counters"

    project_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    acronym: Mapped[str] = mapped_column(String(5), primary_key=True)
    high_water: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)


class Task(Base):
    __tablename__ = "tasks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    # `BPS-3` (`readable_ids`): minted once at creation and never changed. Nullable only because a
    # column cannot be added NOT NULL without rebuilding this table (migration 0158). Unique per
    # project, not globally: two projects can each have a BPS-3.
    readable_id: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    title: Mapped[str] = mapped_column(String(256), nullable=False)
    description: Mapped[str] = mapped_column(Text, default="", nullable=False)
    status: Mapped[str] = mapped_column(String(32), default="pending", nullable=False, index=True)
    priority: Mapped[str] = mapped_column(String(16), default="medium", nullable=False)
    assignee: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    assigner: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )
    requirements: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    acceptance_criteria: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    deliverables: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    notes: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    updated_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # --- Declared by a specification ---
    # Which document declared this task, and under which of its declared keys. Both null for a task
    # somebody created directly, which is most of them.
    #
    # This pair is what makes approval idempotent: a document approved again after a revision adds
    # what is new and recognises what it already created. Without it every re-approval would
    # duplicate the whole decomposition, and re-approving a revised document is not a rare event.
    #
    # Deliberately **not** a ForeignKey. SQLite cannot drop a column named in a foreign-key
    # definition, so declaring one here makes `0071` irreversible — the same trap already documented
    # on `TaskTransition.origin` and `SpecDocument.rigor` for CHECK constraints, in a different
    # spelling. Caught by `test_migration_0052_downgrade_drops_the_history`, which exercises a
    # downgrade over a schema built from this model. Validated where it is written instead.
    spec_document_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    spec_task_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Which loop's queue this task belongs to, if any. Same "deliberately not a ForeignKey" reasoning
    # as `spec_document_id` above: a table-level CHECK naming a column makes that column undroppable
    # in SQLite, and this column sits on an already-live table, so an `ADD COLUMN` migration (`0075`)
    # is the only thing that ever touches it directly.
    loop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Whether this task's approved review is its whole gate and approval merges its branch tip,
    # whatever its loop declares: set on a fix task the Hub files for failures that were not the
    # held task's (`a-red-main-does-not-hold-the-night`, migration 0151). Such a task serves no
    # requirement, so in a flow whose document makes evidence govern it could record no evidence,
    # had no review target and merged nothing. Never set by an agent.
    merges_branch_tip: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # What happens when a run bound to this task ends without the task moving.
    #
    # Per task rather than per project because the operator's stated use — a cheap model doing the
    # work and an expensive one resolving what it could not — is a property of the work, not of the
    # project. One project-wide switch would change behaviour for everything at once.
    #
    # Defaults to `surface`, and that default is load-bearing rather than incidental: it is what
    # every task already on a board acquires, so introducing this capability cannot start runs
    # nobody asked for (`2026-08-10-run-task-binding`, design D7).
    divergence_policy: Mapped[str] = mapped_column(
        String(16), default="surface", server_default="surface", nullable=False
    )
    # Who the work goes to when `divergence_policy` is `escalate`. NULL makes escalation fall back
    # to surfacing — a policy naming nobody cannot route anywhere.
    escalation_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # What a `blocked` task is waiting for, in words the operator can act on. Filled from the
    # question text when the runtime parks the task, supplied by the operator when they park it by
    # hand. Cleared on release, so a stale reason cannot outlive the block it described.
    #
    # The whole difference between a card that says "blocked" and one that says "blocked on the API
    # key" (`2026-08-10-blocked-and-conversation-binding`, R5). Since a blocked task stays in the
    # in_progress column rather than moving to one of its own (R3), this text is most of what tells
    # the operator the card is waiting on *them*.
    blocked_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # A second, typed reason a `blocked` task waits for: prerequisites added after it started
    # (`a-task-that-cannot-move-waits-instead-of-being-rebuilt-and-re-reviewed`, D1). Set when the
    # task stops, cleared when it leaves `blocked`; while set, the task is released only once every
    # prerequisite is approved and no question parks it, and goes back to its builder (`assigned`).
    waits_on_prerequisites: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # A digest of the task's own changes against the main branch as of its last send-back, written
    # by every send-back whoever made it; a completion whose own changes are still this is refused
    # (`a-task-that-cannot-move-waits-instead-of-being-rebuilt-and-re-reviewed`, FR-4, D4). Null:
    # never sent back, or no repository to measure -- never refused.
    send_back_changes: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The blocker a builder named when it handed unchanged work to its checker (FR-7): the work
    # reaches review with no check run while this is set. Cleared by any move but into
    # `completed` or `under_review`.
    handover_blocker: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The repo-relative paths the spec task this was created from declared it would edit (a path
    # ending in `/` is a directory), copied by `spec_tasks.materialise` (`parallel-tasks-see-what-
    # their-siblings-changed`, FR-1, migration 0208). `[]` means unknown, not "touches nothing": a
    # hand-made task and a spec task that declared none both carry it. Information only; nothing
    # waits on it.
    declared_files: Mapped[list] = mapped_column(
        JSON, default=list, server_default="[]", nullable=False
    )
    # Which workspace scheme this task's writing turns execute in: `task` (its own worktree on
    # `agentweave/task/<id>`, the scheme this product now uses) or `agent` (the shared per-agent
    # checkout, kept for tasks that already had work on one when per-task worktrees shipped).
    #
    # **Written by migration `0095` and by nothing else.** That is the whole mechanism, not a
    # convention: because the only write happens once, the grandfathered set is fixed at the instant
    # the migration ran and can only shrink. A resolver that recomputed the answer live could flip a
    # task back to `agent` mid-life — R1 proposed exactly that and it was wrong in both halves
    # (`2026-08-27-work-is-isolated-per-task`, design D4). `test_task_workspace_scheme.py` scans the
    # source for every spelling of a write, because Python cannot enforce this and a comment is not
    # a mechanism.
    #
    # The default is load-bearing: every task created from here on is a task-scheme task, and no
    # runtime path may make it anything else.
    workspace_scheme: Mapped[str] = mapped_column(
        String(16), default="task", server_default="task", nullable=False
    )
    # --- Built by a build (`a-build-has-a-driver-a-level-and-its-people`, migration 0152) ---
    # Which build covers this task, and the level it is built at (`builds.LEVELS`), written when
    # the build starts or when the task joins a running one. Both null for a task outside any
    # build, which is governed by its document's rigor exactly as before. Not a ForeignKey, for the
    # SQLite column-drop reason `loop_id` above gives.
    build_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    level: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # The agent the document (or the operator, in the Build dialog) named to build this task. Kept
    # when it names no open agent, so the operator sees what was asked for (F1046).
    builder: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The agent whoever filed this task named to check it, so a task waiting with no build still has
    # it when the next Build takes it in. Who checks a task in a build is the build's people
    # (`builds.checker_of`), which this seeds and does not replace.
    checker: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The pool entry this task's builder and checker runs launch with, fixed when the first run of
    # each starts (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-pool`, FR-7,
    # migration 0187): `{"agent", "runner_id", "effort"}`, written only by `launch_entry`. Null
    # until that run starts; a later run by the same agent uses it, including every re-review.
    builder_entry: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    checker_entry: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    project: Mapped["Project"] = relationship(back_populates="tasks")

    # No CHECK on `divergence_policy`, matching `status` and `priority` on this table, which have
    # none. A table-level CHECK naming a column also makes that column undroppable in SQLite, which
    # would make 0056 irreversible. The values are declared in `run_task_binding.py` and validated
    # on the way in.
    __table_args__ = (
        Index("uq_tasks_project_readable_id", "project_id", "readable_id", unique=True),
        Index("ix_tasks_project_status", "project_id", "status"),
        Index("ix_tasks_project_assignee", "project_id", "assignee"),
        # The task list's page, in its own order (0198).
        Index("ix_tasks_project_created", "project_id", "created_at"),
        # One task per declared key per document. This is the constraint, not a convention: it is
        # what makes re-approving a document add what is new instead of duplicating everything.
        #
        # No partial clause needed. NULLs compare as distinct for uniqueness in both SQLite and
        # PostgreSQL, so every task nobody declared — which is most of them — is unconstrained by
        # this index for free.
        Index(
            "uq_tasks_spec_declaration",
            "project_id",
            "spec_document_id",
            "spec_task_key",
            unique=True,
        ),
    )

    @property
    def display_id(self) -> str:
        """What a prompt or message calls this task: the readable id, on a row that has one."""
        return self.readable_id or self.id


class TaskTransition(Base):
    """One accepted move of a task from one status to another. Never updated, never deleted.

    `Task.updated_by_run_id` cannot answer "who approved this?", because it is a single mutable
    column: the approving run overwrites the completing one, and the question the review step
    exists to answer becomes unaskable. Rows here are what author/reviewer separation reads
    (`openspec/changes/2026-08-10-task-transition-machine/`, design D3).

    Append-only is enforced by there being no write path other than the recorder — no update, no
    delete — rather than by a database trigger, which would need a different implementation per
    backend to defend against an actor who already has the database file (D4).

    A task created before this table existed begins its history at its next move. Nothing is
    backfilled: a synthetic "created as pending" row would put a claim in an integrity record that
    nothing observed (D8).
    """

    __tablename__ = "task_transitions"

    # Ordered by an autoincrement key, not by `created_at`, and not by the string id. Several
    # transitions can be staged in one flush and then share a timestamp to the microsecond, at
    # which point a random `ttr-…` id decides what order the history reads in — which for a record
    # whose entire meaning is "this happened, then this" is a corruption rather than an
    # inconvenience. Same shape as `InboundQueueEntry`, which is ordered for the same reason.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tasks.id"), nullable=False, index=True
    )
    from_status: Mapped[str] = mapped_column(String(32), nullable=False)
    to_status: Mapped[str] = mapped_column(String(32), nullable=False)
    # "run" or "operator". Explicit rather than inferred from run_id being NULL: the two coincide
    # today, but "no run" and "the operator" are different claims and only one of them is an
    # authorisation (D2).
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # The run that made this move, not the run whose work it judges: a move to revision_needed or
    # approved is the reviewer's run, so its model is the reviewer's. The builder's run is the one
    # behind the task's latest move to completed.
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Which agent the run belonged to. Denormalised rather than joined through `runs`: this is an
    # integrity record and must answer "who approved this" on its own, without depending on a run
    # row that may be pruned. It is also what author/reviewer separation compares — `run_id` is
    # not, because every turn is a new run and a run-based check is trivially satisfied.
    actor_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # "actor" or "runtime" — what caused this transition to be requested.
    #
    # `runtime` means the Hub made the move on the run's behalf, at a moment the run did not
    # choose: today, moving a task to `in_progress` because a run bound to it. The run and agent
    # are still recorded, because the system acts *as* the run rather than instead of it — which
    # is also why there is no third actor kind (design D5).
    #
    # The divergence check is why this column exists. It asks "did this run advance its task?", and
    # the runtime's own auto-transition is a transition by that run on that task — so without a
    # recorded cause it answers yes for every bound run, and the check reports nothing.
    #
    # Rows written before this existed read as `actor`, which is what was true for all of them.
    origin: Mapped[str] = mapped_column(
        String(16), default="actor", server_default="actor", nullable=False
    )
    # The scheduled job that made this move, set exactly when `origin == "job"`. The operator's
    # authority, a job's cause (`a-flows-own-moves-are-recorded-as-the-flows`). The job and not
    # the firing: `JobRun` rows are pruned and an append-only record must not name them. Not a
    # ForeignKey, for the SQLite column-drop trap noted on `Task.spec_document_id`.
    job_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # A digest of the policy that governed this move: the rigor of each document whose requirements
    # the task serves, and the coverage each of those requirements held.
    #
    # Rigor is operator-editable, which is exactly what makes this necessary rather than
    # theoretical. Without it, a gate that passed last month cannot be explained today — the
    # document now says something else, and nothing records what it said then. Null on a transition
    # that no policy governed.
    policy_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Why the operator approved over failing checks (`approval-runs-the-projects-checks` D7). Null
    # on every transition that overrode nothing; only the operator can set it.
    override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Who overrode, where `override_reason` is set: `operator` (their typed reason) or `hub` (the Hub
    # over failures that were not the task's, `a-red-main-does-not-hold-the-night` D3, migration
    # 0151). A column of its own, not an actor: the actor stays the approver.
    override_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Which operator action made this move and against what, where one action makes moves the
    # operator did not make one by one: closing a document's tasks as already built names itself
    # and its commits here (`every-task-can-always-be-moved-on` FR-6, migration 0147). Null on every
    # other move.
    note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The build level that governed this move (`builds.LEVELS`), on every move of a task in a
    # build; null for a task outside any build (migration 0152).
    level: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Why a move to `revision_needed` was made: one of `task_transitions.SEND_BACK_CLASSES` and a
    # sentence, required of a reviewer and set by the Hub on its own send-backs (`a-task-s-checks-
    # and-merges-use-its-own-work-and-a-live-run-is-never-reset` FR-8/FR-9, migration 0157). Null
    # on every other move, and on a send-back recorded before the columns existed.
    reason_class: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    # No CHECK on `origin`, matching `actor_kind` beside it, which has none either. Two reasons,
    # and the second is not merely pragmatic: a table-level CHECK naming a column makes that column
    # undroppable in SQLite, so the constraint would make 0056 irreversible; and the values are
    # already declared once in `task_transitions.py` and pinned by test, which is where a reader
    # looks for them.
    __table_args__ = (Index("ix_task_transitions_task_sequence", "task_id", "sequence"),)


class SendBackFault(Base):
    """Whose fault one send-back was: one row per decision about it. Never updated, never deleted.

    `every-send-back-says-whose-fault-it-was` (D1, migration 0203). The side of a send-back changes
    after it is written -- pending until the classifier labels it, contested by its builder,
    overruled by the operator -- and `task_transitions` rows are never updated, so the side lives
    here. The current side of a send-back is its latest row (by `sequence`); earlier rows are its
    history. The first row is written in the same transaction as the send-back itself
    (`task_transition_service.apply_transition`).
    """

    __tablename__ = "send_back_faults"

    # Ordered by an autoincrement key for the reason `TaskTransition` is: rows staged in one flush
    # share a timestamp, and "latest" must not be decided by a random id.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tasks.id"), nullable=False, index=True
    )
    # The send-back this decides: `task_transitions.id` of a move to `revision_needed`.
    transition_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # One of `task_transitions.FAULT_SIDES`, or `pending` while it awaits a label.
    side: Mapped[str] = mapped_column(String(16), nullable=False)
    # One of `task_transitions.FAULT_DECIDERS`: who decided this row's side.
    decided_by: Mapped[str] = mapped_column(String(16), nullable=False)
    # True on a builder's contest row, which repeats the side it contests.
    contested: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The sentence or quoted line the side rests on; never empty.
    basis: Mapped[str] = mapped_column(Text, nullable=False)
    actor_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    job_firing_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class TaskCollision(Base):
    """One thing the Hub detected or did about two tasks changing the same files: append-only,
    never updated (`parallel-tasks-see-what-their-siblings-changed`, D1, migration 0208).

    `kind` tells the events apart: `predicted_overlap` (declared files overlap a running
    sibling's), `overlap` and `conflict` (a comparison of branches), `hand_in_refused`,
    `brought_in` and `deferred` (landed work merged into a running branch, or put off), and
    `note_delivered` (a landing note reached a briefing). A changed result is a new row; the
    current state of a pair is its newest row of a kind.
    """

    __tablename__ = "task_collisions"

    # Ordered by an autoincrement key, for the reason `SendBackFault` is: rows staged in one flush
    # share a timestamp.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # `tcol-` and 12 hex digits.
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # One of `predicted_overlap`, `overlap`, `conflict`, `hand_in_refused`, `brought_in`,
    # `deferred`, `note_delivered`.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # The task told or acted on (`tasks.id`).
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # The sibling or landed task it concerns (`tasks.id`); null where there is none.
    other_task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # JSON list of repo-relative paths: the overlapping, conflicting or merged files.
    paths: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # The branch or commit compared against, where there is one.
    target: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    # The merge commit of a `brought_in` row, or the landed commit a landing note names.
    commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The run whose turn this was detected for or delivered to, where there is one.
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # A line of explanation, in words.
    detail: Mapped[str] = mapped_column(Text, default="", nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_task_collisions_project_created", "project_id", "created_at"),)


class ContextPush(Base):
    """A lesson or cited fact pushed to a briefing, a lesson skipped for one, or why it had none.

    A cited fact's row has `item_kind` `fact` (migration 0213); a lesson's leaves it null.

    Append-only, never updated (`each-task-s-briefing-carries-the-few-items-that-matter`, D2, D7,
    migration 0209). Keyed by the queue entry the briefing was composed into (`entry_id`), because the entry exists
    before any run does; the run is the entry's `delivered_in_run_id`. A review whose briefing has
    no entry (a reviewer handed hand-assigned work, D8) sets `run_id` instead. A run-level row
    (`outcome` `none` or `failed`) has no `lesson_id`. This table is the only record of what a build
    was shown: "shown again" and the reviewer's lessons both read it.
    """

    __tablename__ = "context_pushes"

    # Ordered by an autoincrement key, for the reason `TaskCollision` is: the rows of one briefing
    # are staged in one flush and share a timestamp.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # `cpush-` and 12 hex digits.
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # `inbound_queue_entries.id`; null only where no entry exists (D8).
    entry_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Set only where no entry exists (D8).
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # `build` or `review`.
    role: Mapped[str] = mapped_column(String(16), nullable=False)
    # The lesson's vault id; null on a run-level row.
    lesson_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # `pushed`, `skipped`, `none` or `failed`.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # 1-3 on a pushed row, else null.
    rank: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # JSON list of the dimensions matched: `path`, `capability`, `reason_class`.
    matched: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # The declared file, capability or reason class matched, in words.
    matched_value: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    shown_again: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Why a row is not a push: `over_cap`, `unchallenged`, `rejected`, `retired`,
    # `no_trigger_signals`, `nothing_matched`, `all_ineligible`, `builder_selection_failed`, or
    # `selection_failed: <error>`.
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # `fact` on a row of the cited-facts section (`builders-and-reviewers-get-the-facts-their-
    # requirements-cite`, FR-7, migration 0213); NULL on a lesson's row, as every older row is.
    item_kind: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # The cited fact's vault id; null on a lesson's row and on a fact `failed` row.
    fact_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # JSON list of the identifiers (`FR-n`) of the served requirements citing the fact.
    requirement_ids: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    # Whether the fact's claim was shown in full (False: listed by id and requirement only).
    shown_in_full: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # The kind of the vault's first warning on the fact (`disputed`, `superseded`, `reported`,
    # `missing`), or null for a fact that stands.
    warning_kind: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_context_pushes_project_created", "project_id", "created_at"),)


class ContextPushUse(Base):
    """A run naming a lesson or fact it was pushed, or reading a fact it was pushed.

    Append-only: one row per push per run per place it wrote the id
    (`each-task-s-briefing-carries-the-few-items-that-matter`, D3, migration 0209).
    """

    __tablename__ = "context_push_uses"

    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    # `cpuse-` and 12 hex digits.
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # `context_pushes.id`.
    push_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # `named`, or `read` when the run a fact was pushed to called vault_read on it (FR-8 of
    # `builders-and-reviewers-get-the-facts-their-requirements-cite`).
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # `task_notes`, `evidence`, `checkpoint_notes` or `verdict`; `vault_read` on a `read` row.
    where: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class RunDivergence(Base):
    """One occurrence of a bound run ending without its task moving.

    A record, not only an event. An SSE broadcast vanishes: the operator needs to see what happened
    while they were not watching, and "how often does this agent drop its work?" is a question worth
    being able to ask (`2026-08-10-run-task-binding`, design D10). B3's evidence model wants the
    same rows.

    Mutable in exactly one respect — `resolved_at` is stamped when a later actor transition lands on
    the task, because a divergence is an open condition rather than a verdict, and long work
    spanning several turns opens one that closes as soon as the work reaches the ledger. Nothing
    else is updated and nothing is deleted; the row survives its own resolution, and the deletion of
    its task (which clears `task_id`).
    """

    __tablename__ = "run_divergences"

    # Autoincrement, for the reason `TaskTransition` and `InboundQueueEntry` are: rows staged in one
    # flush share `created_at` to the microsecond, and a random id deciding the order of a record
    # whose meaning is "this happened, then this" is a corruption rather than an inconvenience.
    sequence: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), unique=True, nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Denormalised for the same reason `TaskTransition.actor_agent` is: this must answer "who
    # dropped this" without depending on a run row that may later be pruned.
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    # Cleared, not deleted, when the task is deleted (`hub/hub/deletion.py`, as `Run.task_id` is):
    # the record outlives the work it was about.
    task_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("tasks.id"), nullable=True, index=True
    )
    # Where the task stood when the run ended, and how the run ended. The exit status is what makes
    # a crash distinguishable from a run that completed and forgot — both are divergent, and they
    # deserve different reactions from a reader.
    task_status_at_end: Mapped[str] = mapped_column(String(32), nullable=False)
    run_exit_status: Mapped[str] = mapped_column(String(32), nullable=False)
    # The policy the task carried at the moment of divergence, and what was actually done. They
    # differ whenever a policy fell back: `escalate` with no agent named, or a retry that had
    # already spent its one hop.
    policy_applied: Mapped[str] = mapped_column(String(16), nullable=False)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # The run started in response, when one was.
    response_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Who the task was assigned to before an escalation reassigned it. Escalation moving the
    # assignee is deliberate — leaving it pointing at the agent that just dropped the work would
    # make the board disagree with reality — and this is what makes it reversible (design D9).
    previous_assignee: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        Index("ix_run_divergences_project_task", "project_id", "task_id"),
        Index("ix_run_divergences_project_resolved", "project_id", "resolved_at"),
        # `review` is a fourth *régime*, not a fourth policy: a task can never carry it (it is
        # absent from `run_task_binding.POLICIES`), and only a divergence row records it. It says
        # the reviewer resolution governed this divergence rather than the task's
        # `divergence_policy` (`one-answer-to-what-is-happening`, D3), which is the only truthful
        # thing to write for a review — the task's own policy did not apply.
        #
        # `flow` is a fifth régime, added by `every-run-knows-its-task` (design D7) for the same
        # reason: a live flow governs its own work turn's divergence directly when the task's
        # policy is `retry`, because the flow is going to fire the task again on its own next
        # tick and starting a `retry` run here would race it. Also absent from `POLICIES`.
        CheckConstraint(
            "policy_applied IN ('surface', 'retry', 'escalate', 'review', 'flow')",
            name="ck_run_divergences_policy",
        ),
        # `restaffed` is a failed review answered by resolving the reviewer again (D4) — a
        # different agent chosen by the one resolution the product already uses, which is neither
        # `retried` (the same agent again) nor `escalated` (`task.escalation_agent`, a second
        # resolution `agent-flows` forbids).
        CheckConstraint(
            "outcome IN ('surfaced', 'retried', 'escalated', 'restaffed')",
            name="ck_run_divergences_outcome",
        ),
    )


class Question(Base):
    __tablename__ = "questions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    from_agent: Mapped[str] = mapped_column(String(64), nullable=False)
    question: Mapped[str] = mapped_column(Text, nullable=False)
    answer: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    answered: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False, index=True)
    blocking: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    # Answers the agent will accept, when it offered a choice rather than an open question.
    # Each entry is {"label", "description"}: the label is what comes back, the description is
    # what lets an operator choose between them without already knowing the trade-off. Empty
    # means open-ended. The operator is never *confined* to these — a typed answer is always
    # allowed — but offering them is what turns a question into one click.
    options: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # Short chip shown above the question, e.g. "Database". Optional.
    header: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    multi_select: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The chosen labels, structurally. `answer` keeps the human-readable form (a single label,
    # the labels joined, or free text) so everything already reading it still works.
    answer_labels: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    # One `ask_user` call can carry several questions. They are separate rows sharing a batch id,
    # rather than one row holding a list, so every existing reader of a question keeps working —
    # a question asked on its own is simply a batch of one.
    batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Position within the batch, and the batch's total. `batch_size` is denormalized onto every
    # row on purpose: the panel fetches only *unanswered* questions, so this is what lets it say
    # "2 of 3" without a second request for rows it has already finished with.
    batch_index: Mapped[int] = mapped_column(default=0, server_default="0", nullable=False)
    batch_size: Mapped[int] = mapped_column(default=1, server_default="1", nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    answered_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Denormalized from the opening run. Navigation reads the attention state of every
    # conversation on every SSE re-render, and a two-hop join through `Run` per row is the wrong
    # shape for that. Nullable because rows predating the column cannot be attributed.
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # The task this question parked, when it parked one. Answering it releases *this* task.
    #
    # A column rather than a join table because a question blocks at most one task and `ask_user`
    # offers no way to name several — a join table would model a cardinality nothing can produce
    # (`2026-08-10-blocked-and-conversation-binding`, design D4).
    #
    # Recorded rather than re-derived from the asking run's binding: a run may be bound to a task
    # the question was not about, and releasing the wrong task is worse than releasing nothing.
    #
    # No ForeignKey, matching `created_by_run_id` and `conversation_id` above: the block record must
    # outlive a deleted task rather than cascade or refuse.
    blocked_task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # The operator closed this without answering it.
    #
    # Beside `answered` rather than folded into it (`2026-08-11-declining-a-question`, D1). An empty
    # answer claims the operator said nothing in response; declining claims they chose not to
    # respond at all. Collapsing the two would make every reader of `answered` treat a decline as an
    # answer — including `unanswered_blocking_question`, which decides whether a task is parked.
    declined: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    declined_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # When the run that asked this stops waiting for an answer, and when it actually stopped.
    #
    # **Stored rather than derived at read time** (`a-task-waits-while-its-run-waits`, design D3),
    # which is the one place that change knowingly declines its own prefer-derived default. The
    # wait belongs to the moment it started: `Agent.question_timeout_seconds` is operator-editable
    # while the run waits, so a deadline recomputed afterwards from the current setting would
    # describe a wait that never happened. It also gives the "proceeded without your answer"
    # statement the honest number — how long the operator actually had.
    #
    # Written Hub-side while serving the ask, for blocking questions only, and never supplied by
    # the caller: the refusal in `POST /questions/wait-ended` compares a report against this, and a
    # threshold the reporting party chose would guard nothing.
    wait_expires_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Set when the wait ended without an answer — reported by the tool as it stops waiting, or
    # swept at the run's end when that report never landed. NULL on a question nobody waited on and
    # on one still being waited on.
    #
    # Not stamped on a question declined **before** its wait was recorded as ended: the tool returns
    # early on a decline rather than waiting out the deadline, and a decline is a decision the
    # operator made and handed back, not silence. Both writers enforce that at the write
    # (`run_task_binding.record_wait_ended`). A decline *after* the record leaves it, and the task
    # then reads "Proceeded without your answer", which is true: the run did proceed without it.
    #
    # Also stamped on a question **answered** after the tool's last poll for it and before its
    # report (`a-late-answer-is-delivered`, D3): the run never received that answer.
    wait_ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # A structural dedupe identifier, distinct from `question`'s prose — e.g.
    # "capability-refusal:allow_agent_jobs" (`a-refused-capability-reaches-the-operator`, design
    # D15). Deliberately not derived from the question's text: editing that wording must not stop
    # matching records already resolved. NULL on every question that dedupes on nothing.
    subject_key: Mapped[Optional[str]] = mapped_column(String(200), nullable=True)

    project: Mapped["Project"] = relationship(back_populates="questions")

    __table_args__ = (
        # Unresolved rows only: a key whose most recent record is answered or declined must be
        # free to gain a further record (D17), so the constraint excludes resolved rows and NULL
        # keys rather than covering the whole table.
        Index(
            "ix_questions_open_subject_key",
            "project_id",
            "subject_key",
            unique=True,
            sqlite_where=text("answered = 0 AND declined = 0 AND subject_key IS NOT NULL"),
        ),
    )


class EventLog(Base):
    __tablename__ = "event_logs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    event_type: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Design D13 (`2026-08-18-a-loop-writes-its-own-queue`, task A4.1): NULL for every event that
    # is not about a specific loop — most rows. Set (not derived by re-parsing `data`) on every
    # loop-scoped event a caller already has a loop id for, so retrieving one loop's history is an
    # indexed filter, not a scan of unindexed JSON.
    loop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    data: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    severity: Mapped[str] = mapped_column(
        String(10), nullable=False, server_default="info", index=True
    )
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_event_logs_project_ts", "project_id", "timestamp"),
        Index("ix_event_logs_loop_ts", "loop_id", "timestamp"),
        # Migration 0144 (`the-app-stays-responsive-while-agents-run`, D5): the newest context
        # reading per agent, per conversation and per provider session, found without reading the
        # older ones (`context_readings`). Partial, so only `context_warning` rows are indexed and
        # the JSON is evaluated for those rows alone; a query uses them only when it names the
        # condition and the expressions literally, as `context_readings` does.
        Index(
            "ix_event_logs_context_agent_ts",
            "project_id",
            "agent",
            "timestamp",
            sqlite_where=text("event_type = 'context_warning'"),
        ),
        Index(
            "ix_event_logs_context_conversation_ts",
            "project_id",
            text("json_extract(data, '$.conversation_id')"),
            "timestamp",
            sqlite_where=text("event_type = 'context_warning'"),
        ),
        Index(
            "ix_event_logs_context_session_ts",
            "project_id",
            text("json_extract(data, '$.session_id')"),
            "timestamp",
            sqlite_where=text("event_type = 'context_warning'"),
        ),
        # Migration 0194 (`screens-stop-repeating-work-on-every-read`, FR-5): the data fields the
        # retrospective, pre-mortem and task-stage reads filter by, each partial on its event type.
        # Queries name them through `event_log_lookups`, whose expressions are these literally.
        Index(
            "ix_event_logs_data_fired_job_document",
            "project_id",
            text("json_extract(data, '$.job')"),
            text("json_extract(data, '$.subject.document')"),
            "timestamp",
            sqlite_where=text("event_type = 'manager_job_fired'"),
        ),
        # A job's firings newest first (`manager.list_firings`), in the index's own order.
        Index(
            "ix_event_logs_data_fired_job_ts",
            "project_id",
            text("json_extract(data, '$.job')"),
            "timestamp",
            sqlite_where=text("event_type = 'manager_job_fired'"),
        ),
        Index(
            "ix_event_logs_data_pre_mortem_answer_document",
            "project_id",
            text("json_extract(data, '$.document')"),
            "timestamp",
            sqlite_where=text("event_type = 'pre_mortem_answered'"),
        ),
        Index(
            "ix_event_logs_data_unstaffed_task",
            "project_id",
            text("json_extract(data, '$.task_id')"),
            "timestamp",
            sqlite_where=text("event_type = 'review_unstaffed'"),
        ),
        Index(
            "ix_event_logs_data_send_back_held_task",
            "project_id",
            text("json_extract(data, '$.task_id')"),
            "timestamp",
            sqlite_where=text("event_type = 'send_back_held'"),
        ),
    )


class ManagerJob(Base):
    """What the operator chose for one of the Hub's background jobs, in one project (migration 0123).

    The jobs themselves are code (`hub/hub/manager.py`'s `JOBS`); this row holds only the choice.
    A job with no row is disabled with nothing chosen. `runner_id` is not a ForeignKey, for the
    same reason `Project.conversation_title_runner_id` is not; it is validated where it is set.
    Null `runner_id` falls back to the job's own default (for titles, the conversation's agent's
    runner), null `model` to that runner's model.
    """

    __tablename__ = "manager_jobs"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    job: Mapped[str] = mapped_column(String(64), nullable=False)
    enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    runner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    # Migration 0142: whether the job fires on its own trigger (True) or only when the operator
    # presses its button (False). Read by the chapters job; the other jobs ignore it.
    automatic: Mapped[bool] = mapped_column(
        Boolean, default=True, server_default="1", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (PrimaryKeyConstraint("project_id", "job", name="pk_manager_jobs"),)


class ChapterVersion(Base):
    """One saved state of a project's chapters (migration 0142). Append-only: never updated or deleted.

    `chapters` is the whole list as saved, each `{id, title, summary, start, end, members, cites}`;
    `known_knots` is the surface knots of the thread when it was saved, which the next save is
    measured against (`hub/hub/chapters.py`). `version` counts from 1 within the project.
    """

    __tablename__ = "chapter_versions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    author: Mapped[str] = mapped_column(String(64), nullable=False)
    asked_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    asked_for: Mapped[bool] = mapped_column(Boolean, default=False, nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    chapters: Mapped[List[Dict[str, Any]]] = mapped_column(JSON, nullable=False)
    known_knots: Mapped[List[str]] = mapped_column(JSON, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_chapter_versions_project_version", "project_id", "version", unique=True),
    )


# Why a project's work stopped moving (`a-stalled-project-wakes-a-doctor-that-unblocks-it`). Each is
# decided where the Hub already decides it; `no_progress` is the sweep's catch-all.
STALL_CAUSES = (
    "loop_stalled",
    "delivery_refused",
    "integration_skipped",
    "integration_failed",
    "review_unstaffed",
    "dead_run",
    "stuck_task",
    "no_progress",
    "checks_unjudged",
)
# `open` while nobody has ended it; the mender ends it `fixed` or `gave_up`; `resolved` when the
# cause went away on its own (the work merged, the loop moved) before the mender ended it.
STALL_OUTCOMES = ("open", "fixed", "gave_up", "resolved")


class Stall(Base):
    """One time a project's work stopped moving, by cause (migration 0141).

    `key` names the cause and its subject (`integration_skipped:task-x`), so the same stall seen
    again on every five-minute firing is one row whose `seen_count` grows, and wakes the mender
    once. A new row for a key is possible only once the previous one has ended.
    """

    __tablename__ = "stalls"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    key: Mapped[str] = mapped_column(String(255), nullable=False)
    cause: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    loop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    first_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    last_seen_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    seen_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    # The mender's thread for this stall; null while the mender is off or could not be woken.
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # How many mender turns this stall has had, against `stalls.MENDER_TURN_CAP`.
    mender_turns: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    outcome: Mapped[str] = mapped_column(
        String(16), default="open", server_default="open", nullable=False
    )
    outcome_detail: Mapped[str] = mapped_column(Text, nullable=False, default="")
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "cause IN ('loop_stalled', 'delivery_refused', 'integration_skipped', "
            "'integration_failed', 'review_unstaffed', 'dead_run', 'stuck_task', 'no_progress', "
            "'checks_unjudged')",
            name="ck_stalls_cause",
        ),
        CheckConstraint(
            "outcome IN ('open', 'fixed', 'gave_up', 'resolved')", name="ck_stalls_outcome"
        ),
        Index("ix_stalls_project_seen", "project_id", "last_seen_at"),
        # One open stall per cause and subject; an ended one leaves the key free.
        Index(
            "ix_stalls_open_key",
            "project_id",
            "key",
            unique=True,
            sqlite_where=text("ended_at IS NULL"),
        ),
    )


class VaultFetch(Base):
    """How many times agents have read one vault entry (migration 0126).

    `the-vault-map-is-shaped-by-what-agents-ask-for`. One row per entry per project, bumped by the
    agents' `vault_read` at offset 0 (`hub/hub/vault_access.py`); the map is ordered by it. It is a
    Hub table, not a file under `knowledge/`: a count changes on every read, and a counter in the
    repository would dirty it and conflict between colleagues. Counts are therefore per Hub.
    """

    __tablename__ = "vault_fetches"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"))
    entry_id: Mapped[str] = mapped_column(String(64))
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_fetched_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("project_id", "entry_id", name="pk_vault_fetches"),)


class VaultReader(Base):
    """Which agents have read one vault entry, and how often (migration 0140).

    `the-vault-names-who-read-an-entry` (F901). One row per entry per agent per project, bumped
    beside `VaultFetch` by the agents' `vault_read` at offset 0, the agent taken from the run's
    credential. Reads counted before this table existed have no row, so an entry's `fetches` may
    exceed the sum of its readers' counts. A Hub table for the reason `VaultFetch` is one.
    """

    __tablename__ = "vault_readers"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"))
    entry_id: Mapped[str] = mapped_column(String(64))
    agent: Mapped[str] = mapped_column(String(64))
    count: Mapped[int] = mapped_column(Integer, default=0, server_default="0", nullable=False)
    last_read_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint("project_id", "entry_id", "agent", name="pk_vault_readers"),
    )


class VaultSearch(Base):
    """One agent's `vault_search`, as it was answered (migration 0206).

    `agents-can-search-and-navigate-the-vault` FR-10. The agent and run come from the run's
    credential; `shown_ids` are the ids of the hits the agent was shown, in hit order. Written in
    its own transaction after the search is answered, so a failed write never fails the search.
    Whether a shown entry was then read is a query over `vault_reads` (same run, later `at`), not
    stored here.
    """

    __tablename__ = "vault_searches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # The agent that searched, from the run's credential.
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    # The run that searched, from its credential: what a read after this search is matched on.
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The query as the agent wrote it.
    query: Mapped[str] = mapped_column(Text, nullable=False)
    # The filters given, `{kind, type, since, source}` with only those named; `{}` for none.
    filters: Mapped[Dict[str, Any]] = mapped_column(JSON, nullable=False, default=dict)
    # The ids of the hits shown, in hit order (at most five); `[]` when nothing matched.
    shown_ids: Mapped[List[str]] = mapped_column(JSON, nullable=False, default=list)
    # When the search was answered.
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_vault_searches_project_run", "project_id", "run_id"),)


class VaultRead(Base):
    """One agent's `vault_read` of an entry's first page, by run (migration 0206).

    `agents-can-search-and-navigate-the-vault` FR-10: what a search's shown ids are matched against
    to tell a read that followed a search in the same run. Written beside `VaultFetch` and
    `VaultReader` by the same read; reads before this table existed have no row.
    """

    __tablename__ = "vault_reads"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # The entry read (`src-` or `fct-`).
    entry_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The agent and run that read it, from the run's credential.
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # When it was read.
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_vault_reads_project_run", "project_id", "run_id"),)


class VaultSettings(Base):
    """Where a project's knowledge vault puts what it is given (migration 0124).

    `a-vault-the-operator-fills-with-text-and-agents-can-read`. The vault's records are files
    (`hub/hub/vault.py`); this row holds only the operator's two choices. A project with no row
    uses the defaults: new sources are tracked, and private ones go to the Hub's own folder,
    `~/.agentweave/hub/vaults/<project id>`. `private_location` is per machine, which is why it is
    here and not in the repository.
    """

    __tablename__ = "vault_settings"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    private_location: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    default_visibility: Mapped[str] = mapped_column(
        String(16), default="tracked", server_default="tracked", nullable=False
    )
    # How many lessons every turn's vault index lists: `small` (3), `medium` (7) or `large` (16)
    # (`every-turn-carries-a-small-vault-index`, migration 0210).
    index_size: Mapped[str] = mapped_column(
        String(16), default="medium", server_default="medium", nullable=False
    )
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )


class VaultIndexPin(Base):
    """A promoted lesson the operator pinned to the top of every turn's vault index.

    `every-turn-carries-a-small-vault-index` (FR-3, FR-4, migration 0210). One row per pinned
    lesson; pinned lessons come first in every turn's index, in `position` order. Only the operator
    pins and unpins (`hub/hub/vault_pins.py`); retiring or archiving the lesson deletes its row.
    """

    __tablename__ = "vault_index_pins"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"))
    # The pinned lesson's vault id (`src-`).
    entry_id: Mapped[str] = mapped_column(String(64))
    # The pin order, earliest pin first; a pin made later takes a higher number.
    position: Mapped[int] = mapped_column(Integer, nullable=False)
    pinned_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("project_id", "entry_id", name="pk_vault_index_pins"),)


class VaultIndexHold(Base):
    """A promoted lesson the operator keeps out of every turn's vault index.

    `every-turn-carries-a-small-vault-index` (FR-21, migration 0210). A kept-out lesson stays
    promoted everywhere else (the per-task context pack, search); only the index leaves it out. Only
    the operator keeps a lesson out and lets it back in; retiring or archiving the lesson deletes
    its row.
    """

    __tablename__ = "vault_index_holds"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"))
    # The kept-out lesson's vault id (`src-`).
    entry_id: Mapped[str] = mapped_column(String(64))
    held_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("project_id", "entry_id", name="pk_vault_index_holds"),)


class VaultIndexShow(Base):
    """What one run's vault index showed, left out, or why it showed nothing.

    `every-turn-carries-a-small-vault-index` (FR-9, FR-10, FR-11, migration 0211). Append-only,
    staged with the run it describes. `outcome` is `shown` (`position` 1..N, in the order the turn
    listed them), `left_out` (`reason` `index_full` or `held_out`), `none` (a run-level row, no
    entry: the index listed no lesson) or `failed` (a run-level row, `reason` `vault_unreadable` or
    `pins_unreadable`: the section was left out). Joins `vault_reads` on `run_id` to tell a lesson
    shown and then read. Runs before this table existed have no row.
    """

    __tablename__ = "vault_index_shows"

    # `vshow-` and 12 hex digits.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # The run whose context carried the index.
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # The lesson's vault id (`src-`); null on a run-level row.
    entry_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # 1..N on a shown row, the order the turn listed it; null otherwise.
    position: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # `shown`, `left_out`, `none` or `failed`.
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # `index_full` or `held_out` on a left-out row; `vault_unreadable` or `pins_unreadable` on a
    # failed one; null otherwise.
    reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_vault_index_shows_project_run", "project_id", "run_id"),)


class AgentHeartbeat(Base):
    __tablename__ = "agent_heartbeats"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    status: Mapped[str] = mapped_column(String(32), nullable=False, default="active")
    message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    timestamp: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_agent_heartbeats_project_agent", "project_id", "agent"),)


class ProjectSession(Base):
    """Stores the synced session.json content pushed from the CLI/watchdog.

    One row per project — upserted every time the local session.json changes.
    This lets the Hub (running in Docker with no filesystem access) know the
    full agent configuration including runner metadata, yolo flags, and future fields.
    """

    __tablename__ = "project_sessions"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    data: Mapped[Any] = mapped_column(JSON, nullable=False)
    synced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class ProjectInstructions(Base):
    """Stores per-project instruction content editable via Hub UI.

    One row per project — upserted on PUT. No row = empty instructions.
    Content is prepended to every agent's charter at session start.
    """

    __tablename__ = "project_instructions"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    content: Mapped[str] = mapped_column(Text, nullable=False, default="")
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )


class WorkspaceFingerprint(Base):
    """The runner configuration a workspace held at its last approved launch (migration 0133).

    F737. One row per workspace a turn has started in -- an agent's checkout, a task's, a review
    checkout, the project directory -- keyed by its resolved path. A launch whose workspace now
    differs from this is held and the operator asked (`runner_config_guard`); their Allow is what
    moves this row on. `fingerprint` is `runner_config.fingerprint()`'s `{path: hash}`.
    """

    __tablename__ = "workspace_fingerprints"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # `os.path.normcase(os.path.realpath(dir))`, so two spellings of one directory share a row.
    workspace_key: Mapped[str] = mapped_column(String(1024), nullable=False)
    workspace_dir: Mapped[str] = mapped_column(Text, nullable=False)
    fingerprint: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # "baseline" (first launch, nothing new) or "operator" (an Allow on a held turn).
    recorded_by: Mapped[str] = mapped_column(String(16), nullable=False)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("project_id", "workspace_key"),)


class Run(Base):
    """A single agent process execution — the Hub's record of owning a spawned run.

    Central to Decision 2 (direct execution replaces the message-tag protocol: session
    identity lives here as a typed field, never text embedded in a message body) and
    Decision 8 (crash recovery: `pid` + `last_heartbeat_at` are what let the Hub tell, on
    its own restart, whether a run still marked "running" actually still is).
    """

    __tablename__ = "runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("conversations.id"), nullable=True
    )
    # The one task this run was started for, or NULL.
    #
    # Set by the **runtime** at spawn, from the cause of the run — a delegation naming a task, or
    # the operator starting work from a board card. No agent-facing operation creates, changes or
    # clears it: an agent able to bind itself is an agent able to never bind, and an unbound run is
    # never divergent, so self-binding would reintroduce one level down the forgetting this column
    # exists to remove (`2026-08-10-run-task-binding`, design D2).
    #
    # NULL means unbound, and unbound is legitimate — exploration, conversation, questions and
    # scheduled work are real work with no task. An unbound run is never checked at the boundary.
    task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # The run whose divergence caused this one to be started, or NULL.
    #
    # This is the whole retry bound (D8). A run carrying it never triggers another retry, so
    # `A diverges → B` can only ever be followed by escalation or surfacing. There is no
    # max-attempts field to misconfigure and no loop is expressible. The bound is per chain, not
    # per task lifetime: a response run that does move its task ends the chain.
    divergence_source_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(String(32), default="running", nullable=False, index=True)
    pid: Mapped[Optional[int]] = mapped_column(nullable=True)
    exit_code: Mapped[Optional[int]] = mapped_column(nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    last_heartbeat_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    turn_depth: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    initiator: Mapped[str] = mapped_column(
        String(16), default="operator", server_default="operator", nullable=False
    )
    capability_token_hash: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, unique=True, index=True
    )
    instance_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # The auto-snapshot commit this turn produced, or NULL when the turn changed no files.
    #
    # `worktrees.snapshot_worktree` has always returned this and both trigger sites discarded it.
    # Without it a checkpoint cannot say what a *conversation* changed: one worktree, and so one
    # branch, is shared by all of an agent's concurrent conversations, every auto-snapshot carries
    # an identical message, and matching commits to turns by timestamp is guesswork. Recorded per
    # run, the union over a conversation's runs is exact.
    snapshot_commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The CLI version the run's harness reported (Claude's `system/init` `claude_code_version`),
    # NULL when it reported none. F678: what a Claude result's totals mean changed at 2.1.277.
    runner_version: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # What this run launched with (`a-profile-runs-each-task-on-a-runner-and-model-chosen-from-its-
    # pool`, FR-12, migration 0187): the runner record, the model it was given (the runner's own,
    # or a chat's override; null when the CLI chose), and the reasoning effort (null when left to
    # the CLI). Written once, at spawn, from the same values the command is built from; null for
    # runs that predate the columns.
    runner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    effort: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # The directory this run *started* in, written at spawn from `effective_work_dir`
    # (`2026-08-27-work-is-isolated-per-task`, design D7).
    #
    # It is where the run was put, and nothing more. It is **not** a statement that the run's
    # writes stayed there: a workspace is a working directory, not a wall (F115), and under any
    # posture that is not the default one an absolute path lands where it says. Whether anything
    # left is a separate recorded fact — `outside_workspace_writes` directly below — and a reader
    # that treats this column as containment is reading a claim it does not make (design D6).
    #
    # A recorded fact rather than a derivation, because under per-task isolation the right
    # directory depends on the turn and no derivation answers every case:
    # `RequirementEvidence.task_id` comes from the agent and is optional, and `Run.task_id` names
    # the wrong tree for a **review** run, which binds to the task it inspects but executes in a
    # detached review checkout. Recording what the run was handed makes the task workspace, the
    # per-agent workspace, a grandfathered task, a review checkout and a project with no
    # repository one rule instead of five.
    #
    # NULL means "not recorded" — runs predating this column executed somewhere nobody wrote down,
    # and `requirement_evidence.footprint_root` falls back to the behaviour they already had. Not
    # backfilled on purpose: a computed per-agent path would be exactly the wrong answer for a
    # review run, and would make old rows indistinguishable from recorded ones.
    workspace_dir: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # Where this run wrote *outside* `workspace_dir`, or NULL if nobody was looking.
    #
    # A workspace is a working directory, not a wall (F115). Under any posture that is not the
    # default one, an absolute path named by a `Write`/`Edit`/`MultiEdit`/`NotebookEdit`/
    # `apply_patch` call lands where it says — in another agent's worktree, or in the operator's
    # own checkout — and until this column nothing recorded that it had. This is the durable
    # record; the operator's notice is a separate `agent_wrote_outside_workspace` activity event,
    # emitted once per distinct destination per run rather than once per call (design D5).
    #
    # NULL means *not observed*; `[]` means *observed, and nothing left the workspace*. That
    # distinction is the whole value of the record, which is why this is not backfilled — the same
    # reasoning as `workspace_dir` directly above, and as `snapshot_commit_sha`. A backfilled `[]`
    # would claim every run that predates the detector was watched and found clean.
    #
    # `[]` is also the least informative true sentence this product can emit, deliberately: a run
    # whose workspace *is* the project root — a read-only agent, a project that is not a git
    # repository, a machine with no git — has the entire project inside its boundary, so nothing it
    # writes there is outside anything (design D12). Read an empty list as "nothing left this run's
    # boundary", never as "this run was confined".
    outside_workspace_writes: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # When this run's harness actually started the injected MCP server, or NULL.
    #
    # Grounds, in the sense `agent-capability-plane` uses the word: providing a harness with a
    # tool-protocol server is not the same as that harness offering it. A deployment may forbid
    # MCP servers by policy, accept the `--mcp-config` the Hub puts on the command line, and
    # start nothing. Until this column the Hub had no way to tell that case from a working one,
    # and told both of them, in their first line, to call tools that may not be there.
    #
    # Stamped once, by `hub/hub/mcp_server.py` announcing itself before it serves — not by the
    # first tool call. A model that has been told to use HTTP may never reach for a tool, so
    # evidence gathered from tool calls would leave a permitted harness permanently undescribed;
    # evidence gathered at startup is available from the very first spawn.
    #
    # NULL means "never reported in", which covers both a harness that ignored the config and a
    # run that was never given one. It is read only through `described_access_path`, and only as
    # a fact about the *next* run — the notice for this run is composed before it is spawned.
    mcp_adapter_online_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Whether this run's harness started the Hub's tool server it was given: `connected`,
    # `failed`, `absent`, or NULL for a run never tested (`a-run-reaches-the-hub-without-mcp`, D1).
    #
    # `mcp_adapter_online_at` above is positive-only and, read as "any run ever", permanent: a
    # policy that arrives after the first success was never noticed (F340). The harness is not in
    # fact silent -- Claude's `init` line lists its servers, Codex reports each server's startup,
    # Copilot's wait times out -- so the negatives are recorded here too, and what an agent's next
    # run is told reads the latest *tested* run (`launchability.latest_mcp_test`), never this
    # run's own value. One writer, `record_harness_mcp_status`, enforces a source precedence: the
    # harness's own report outranks the announce, which outranks Copilot's wait.
    #
    # Read only to decide what a run is *told*. Nothing that decides containment reads it.
    harness_mcp_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # What this run was told it reaches the Hub with: `mcp` (the tool server's tools) or `shim`
    # (the `aw-tool` call command). Written once the run's prompt is composed; NULL for runs that
    # predate the column, whose notice nobody recorded.
    plane_surface: Mapped[Optional[str]] = mapped_column(String(8), nullable=True)

    __table_args__ = (
        CheckConstraint("initiator IN ('operator', 'autonomous')", name="ck_runs_initiator"),
        # With the three moments, so an agent's latest is read from the index alone (0198).
        Index(
            "ix_runs_project_agent_moments",
            "project_id",
            "agent",
            "started_at",
            "ended_at",
            "last_heartbeat_at",
        ),
        Index("ix_runs_project_status", "project_id", "status"),
        Index("ix_runs_conversation_started", "conversation_id", "started_at"),
    )


TURN_USAGE_STATUSES = ("measured", "unavailable")


class TurnUsage(Base):
    """The immutable accounting outcome for one Hub-owned run."""

    __tablename__ = "turn_usage"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    run_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("runs.id"), unique=True, nullable=False
    )
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)
    runner: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    input_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    total_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    api_equivalent_usd_micros: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    allowance: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Copilot credits (a-copilot-run-shows-its-credits, design D4/D5). `ai_nano_aiu` and
    # `premium_requests` are this run's own charge; `session_nano_aiu_total` and
    # `session_premium_requests_total` are the session checkpoint this run ended at, read back
    # as the next run's baseline by `usage_accounting.copilot_session_baseline`.
    ai_nano_aiu: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    premium_requests: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    session_nano_aiu_total: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    session_premium_requests_total: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # F678: the cost and token totals a Claude runner reported for its session at this turn's end
    # (`usage_accounting.SESSION_TOTAL_FIELDS`), read back as the next turn's baseline by
    # `settle_claude_session_totals`. NULL on every row written before it, and for other runners.
    session_totals: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # F697: on an `unavailable` row of a stopped Claude turn, the interrupted call's input as
    # estimated from the turn's last context reading -- an estimate, never a measurement: no
    # measured total, used-token figure or budget reads it. NULL on every other row.
    estimated_input_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # spend-units (migration 0202): a Codex or Copilot turn's dollar estimate, fixed when the
    # turn is recorded (`pricing.estimate`), and the price it was taken from; NULL for Claude,
    # for a turn that cannot be priced, and on every row written before it. `billing` is how a
    # Claude turn's reported dollars were billed (`pricing.claude_billing`); NULL otherwise.
    estimated_usd_micros: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    price_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    billing: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    project: Mapped["Project"] = relationship(back_populates="turn_usages")

    __table_args__ = (
        CheckConstraint("status IN ('measured', 'unavailable')", name="ck_turn_usage_status"),
        CheckConstraint(
            "(status = 'measured' AND total_tokens IS NOT NULL) OR "
            "(status = 'unavailable' AND input_tokens IS NULL AND output_tokens IS NULL "
            "AND total_tokens IS NULL AND cache_read_tokens IS NULL "
            "AND cache_write_tokens IS NULL AND reasoning_tokens IS NULL)",
            name="ck_turn_usage_availability",
        ),
        CheckConstraint(
            "total_tokens IS NULL OR total_tokens >= 0", name="ck_turn_usage_total_nonnegative"
        ),
        # With `runner`, so each agent's and runner's newest row is found from the index (0198).
        Index("ix_turn_usage_project_agent_runner", "project_id", "agent", "runner"),
        Index("ix_turn_usage_project_observed", "project_id", "observed_at"),
    )


class AgentOutput(Base):
    __tablename__ = "agent_outputs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # No index of its own (migration 0146): every agent filter on this table also names the
    # project, which `ix_agent_outputs_project_agent_run_sequence` leads with.
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("conversations.id"), nullable=True
    )
    content: Mapped[str] = mapped_column(Text, nullable=False)
    kind: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    payload: Mapped[Optional[dict[str, Any]]] = mapped_column(JSON, nullable=True)
    # Loose reference to Run.id (no FK constraint — AgentOutput predates the runs table
    # and existing rows may carry ad hoc run_id values from before Run existed).
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    sequence: Mapped[Optional[int]] = mapped_column(nullable=True)
    timestamp: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, nullable=False, index=True
    )

    __table_args__ = (
        # `ix_agent_outputs_project_agent` (project_id, agent) was dropped by migration 0146: a
        # leading prefix of the index below, it served nothing that one does not, at a write per line.
        Index("ix_agent_outputs_project_ts", "project_id", "timestamp"),
        Index("ix_agent_outputs_conversation", "conversation_id", "timestamp"),
        Index(
            "ix_agent_outputs_project_agent_run_sequence",
            "project_id",
            "agent",
            "run_id",
            "sequence",
        ),
        # Migration 0144 (D5): each agent's newest output, and the first output of its newest
        # session, as seeks rather than scans of every row the agent ever wrote.
        Index("ix_agent_outputs_project_agent_ts", "project_id", "agent", "timestamp"),
        Index(
            "ix_agent_outputs_project_agent_session_ts",
            "project_id",
            "agent",
            "session_id",
            "timestamp",
        ),
    )


TRACE_SPAN_STATUSES = ("unset", "ok", "error")


class TraceSpan(Base):
    """One span of an OpenTelemetry-shaped trace (migration 0137, `a-run-is-a-trace-you-can-export`).

    A run is a trace (its root is the `invoke_agent` span); a worker invocation is a trace of one
    `chat` span. Written only by `hub/hub/traces.py`, from the seam that already records each fact,
    in that seam's transaction (design D1). Ids are OTLP's: 32 hex characters for a trace, 16 for a
    span, derived deterministically from the run and the call so a retried write rewrites rather
    than duplicates. Content lives in `attributes` already redacted (D2).

    `trace_started_at` is the root's start, copied onto every span, so export and clear select a
    trace whole by when it began (D3). `ended` is whether the span is final; only an ended span is
    pushed over OTLP, and `exported_at` is that push's outbox mark (D4). No foreign key to `runs`:
    a trace outlives nothing it does not own, and a cleared trace leaves the run untouched.
    """

    __tablename__ = "trace_spans"

    span_id: Mapped[str] = mapped_column(String(16), primary_key=True)
    trace_id: Mapped[str] = mapped_column(String(32), nullable=False)
    parent_span_id: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    # `invoke_agent`, `chat`, `execute_tool`, `aw.judge`, `aw.permission_wait`, `aw.ask_user`,
    # `aw.deliver`, `aw.request` -- what `gen_ai.operation.name` says, or the Hub's own operation.
    operation: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(
        String(8), default="unset", server_default="unset", nullable=False
    )
    status_message: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    start_time: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    end_time: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ended: Mapped[bool] = mapped_column(Boolean, default=False, server_default="0", nullable=False)
    trace_started_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    attributes: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    events: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    exported_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        CheckConstraint("status IN ('unset', 'ok', 'error')", name="ck_trace_spans_status"),
        Index("ix_trace_spans_trace_start", "trace_id", "start_time"),
        Index("ix_trace_spans_project_trace_started", "project_id", "trace_started_at"),
        Index("ix_trace_spans_project_roots", "project_id", "parent_span_id", "start_time"),
        Index("ix_trace_spans_run", "run_id"),
        Index("ix_trace_spans_outbox", "project_id", "ended", "exported_at"),
        # Listing one kind of trace (migration 0138, `everything-the-hub-does-is-in-a-trace` D8).
        Index("ix_trace_spans_project_operation", "project_id", "operation", "start_time"),
    )


class TraceSettings(Base):
    """A project's OTLP push choice (migration 0137). No row: nothing is pushed (trace-D1, off by
    default). `otlp_headers` may carry a credential, so no route ever returns its values."""

    __tablename__ = "trace_settings"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    otlp_endpoint: Mapped[Optional[str]] = mapped_column(String(1024), nullable=True)
    otlp_headers: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    export_enabled: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Spans that ended before this are not pushed: enabling export is not a request to replay
    # history (the download is for that).
    enabled_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    last_export_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    last_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    exported_spans: Mapped[int] = mapped_column(
        Integer, default=0, server_default="0", nullable=False
    )
    # Whether the operator's routine GET/HEAD requests and the SSE stream are recorded as request
    # spans too (migration 0138, trace-D4: skipped by default).
    record_reads: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # RETIRED (`history-stays-bounded`, D1): nothing reads it. Migration 0197 copied each chosen
    # window into the project's `traces` row of `history_policies`, which `GET`/`PUT
    # /traces/settings` now read and write. The column stays until a later migration drops it.
    retention_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )


class AIJob(Base):
    """Scheduled AI job for recurring agent tasks."""

    __tablename__ = "ai_jobs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    name: Mapped[str] = mapped_column(String(256), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    message: Mapped[str] = mapped_column(Text, nullable=False)
    cron: Mapped[str] = mapped_column(String(128), nullable=False)
    session_mode: Mapped[str] = mapped_column(
        String(16), default="new", nullable=False
    )  # "new" or "resume"
    enabled: Mapped[bool] = mapped_column(Boolean, default=True, nullable=False, index=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    last_run: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    next_run: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    run_count: Mapped[int] = mapped_column(default=0, nullable=False, server_default="0")
    last_session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    source: Mapped[str] = mapped_column(
        String(16), default="hub", nullable=False
    )  # "local" or "hub" - tracks origin for sync logic
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    updated_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # D16: a plain job with no loop is archivable, never deletable — the same uniform rule as
    # `Loop.archived_at` below, not a conditional one that only applies once a loop exists.
    # NULL means live; `DELETE /api/v1/jobs/{job_id}` refuses outright rather than reinterpreting
    # itself as an archive (B2.1) — this column is written only by the archive route.
    archived_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    project: Mapped["Project"] = relationship(back_populates="jobs")
    runs: Mapped[List["JobRun"]] = relationship(back_populates="job", cascade="all, delete-orphan")

    __table_args__ = (
        Index("ix_ai_jobs_project_agent", "project_id", "agent"),
        Index("ix_ai_jobs_project_enabled", "project_id", "enabled"),
    )


#: `JobRun.error_summary`'s column length, read by the column itself, by
#: `JobRunResponse.error_summary`'s `max_length` and by `fit_error_summary` below — one constant
#: rather than three numbers that could drift apart (`a-refusal-names-a-remedy-that-works` D2).
JOB_RUN_ERROR_SUMMARY_CHARS = 500


def fit_error_summary(text: Optional[str]) -> Optional[str]:
    """Cut `text` to `JOB_RUN_ERROR_SUMMARY_CHARS`, ending `…` if it did not already fit.

    `None` passes through unchanged — the column is nullable. Text that already fits is returned
    unchanged, not just under-the-limit-equivalent, so a caller comparing two fitted values by
    equality gets a stable answer.
    """
    if text is None or len(text) <= JOB_RUN_ERROR_SUMMARY_CHARS:
        return text
    return text[: JOB_RUN_ERROR_SUMMARY_CHARS - 1] + "…"


class JobRun(Base):
    """Execution record for an AI job."""

    __tablename__ = "job_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ai_jobs.id", ondelete="CASCADE"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    fired_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    status: Mapped[str] = mapped_column(
        String(16), default="fired", nullable=False
    )  # "fired" (enqueued, transient) | "in_progress" (queued entry now feeding a live agent
    # turn) | "completed" | "failed" | "stopped" | "skipped". No CHECK constraint (SQLite, and
    # nothing here has ever added one for this column) — the set is enforced in code, not the
    # schema. "in_progress"/"completed"/"stopped" added by design D13, task A4.3
    # (`scheduler.py::_do_fire_job` sets "in_progress"; `scheduler.py::
    # finalize_job_run_for_conversation`, called from `agent_trigger.py`'s two finalize sites,
    # sets the terminal value once the agent's own `Run` ends). A row written before this
    # existed can be stuck at "fired" forever if its `Run` had already ended — that is a
    # pre-existing row, not a bug in this change; A4.5 will reconcile a firing genuinely
    # crash-interrupted mid-flight, not backfill history.
    trigger: Mapped[str] = mapped_column(
        String(16), default="scheduled", nullable=False
    )  # "scheduled" or "manual"
    session_id: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    error_summary: Mapped[Optional[str]] = mapped_column(
        String(JOB_RUN_ERROR_SUMMARY_CHARS), nullable=True
    )

    @validates("error_summary")
    def _validate_error_summary(self, key: str, value: Optional[str]) -> Optional[str]:
        # The column is `String(JOB_RUN_ERROR_SUMMARY_CHARS)`; SQLite does not enforce that, and
        # `JobRunResponse.error_summary` (`max_length=JOB_RUN_ERROR_SUMMARY_CHARS`) does, so an
        # unfitted write here turns `GET /jobs/{id}/history` into a response-validation 500 for as
        # long as the row is among the rows it returns (`a-refusal-names-a-remedy-that-works` D2).
        return fit_error_summary(value)

    requested_by_run_id: Mapped[Optional[str]] = mapped_column(
        String(64), nullable=True, index=True
    )
    # What this firing actually used, as opposed to `session_id` above, which is the *resume input*
    # (the provider session a "resume" job asked to continue). Set once, in `scheduler.py::
    # _do_fire_job`, from a `conversation` local the function already builds. No ForeignKey, matching
    # `AgentOutput.run_id`'s own precedent — every `JobRun` written before `0075` honestly has NULL
    # here, because nothing recorded it.
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # How many firings this row stands for (`loop-notices-and-reacts` design D6). One for every
    # row that records a firing which actually happened; more only on a *stall* record, where each
    # subsequent refusal for the same stall increments this instead of appending another row.
    #
    # The precedent is `InboundQueueEntry.delivery_attempts` above, which chose a counter over
    # duplicate rows for the identical problem: "an entry returned five times is indistinguishable
    # from one never tried." Here the harm is the reverse and worse — `JobRun` feeds the
    # last-ten-runs view and the "is this loop running" check, so a stalled loop ticking every five
    # minutes buries the firings that did work under twelve identical rows an hour, and a healthy
    # loop reads as dead.
    #
    # **A departure taken knowingly:** this is the one column on `JobRun` that is *updated* after
    # the row is written. `JobRun` is not held to `TaskTransition`'s explicit append-only rule, so
    # it is permitted — but it is a change in this table's write semantics, chosen rather than
    # discovered. Confined to stall records, whose identity is "most recent run for this job, and
    # the same stall reason"; a stall whose reason changes starts a new row, so a stall that
    # changes shape stays visible.
    #
    # Defaults to 1, never 0: the column counts firings this row represents, and every row written
    # before it existed represents exactly one.
    tick_count: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)

    __table_args__ = (Index("ix_job_runs_job_fired", "job_id", "fired_at"),)

    job: Mapped["AIJob"] = relationship(back_populates="runs")


class Loop(Base):
    """An `AIJob` wearing a purpose and an optional stop condition — "many named loops"."""

    __tablename__ = "loops"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # `ondelete="CASCADE"` predates D16 (nothing is deletable — see `archived_at` below) and stays
    # unreachable rather than removed: no code path deletes an `AIJob` that owns a `Loop` anymore
    # (B2.1 refuses the delete route outright), so the cascade never fires, and dropping it would
    # force SQLite to recreate the table for a behavioural change nothing exercises.
    job_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("ai_jobs.id", ondelete="CASCADE"), unique=True, nullable=False
    )
    # Every other free-text "why" field on a row somebody is expected to have written defaults to
    # nullable optional commentary. `purpose` is different: it is the one field the UI is meant to
    # always have something to show next to a loop's name, so a loop created via a minimal API call
    # that omits it reads as "purpose not yet stated" (`""`) rather than forcing every reader to
    # null-check it — the same reasoning `Charter.content` already uses for the identical shape.
    purpose: Mapped[str] = mapped_column(Text, default="", nullable=False)
    stop_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    stop_when_queue_empties: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # Populated only when this loop's own code (the scheduler's stop-condition check, or an operator
    # supplying one via PATCH) is what disabled the job. NULL when an operator merely paused the job
    # through the existing, unchanged `toggle_job` path — deliberately no `status` enum here, since
    # "is this loop firing" is already answered by `AIJob.enabled` and a second field meaning almost
    # the same thing would only create drift between the two.
    stop_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    stopped_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    created_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    updated_by_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Which document this loop draws its queue from, if any. One *live* loop per document, matching
    # `job_id`'s own uniqueness reasoning above, so two live loops cannot silently race to claim the
    # same decomposition. Deliberately not a ForeignKey, the identical SQLite-irreversibility
    # reasoning `Task.spec_document_id`/`Task.loop_id` already state (`models.py:636-647`).
    #
    # NOT `unique=True` here (F53). An unconditional unique column means an *archived* loop's row
    # still occupies its document forever — `_check_spec_document_conflict` can be taught to ignore
    # archived loops, but the INSERT itself still hits the same unconditional index and fails with
    # a raw `IntegrityError`, not the intended 409. The partial index below is the actual fix: it
    # only enforces uniqueness while `archived_at IS NULL`, so archiving a loop genuinely frees its
    # document for a new one, the way the API-level check now promises.
    spec_document_id: Mapped[Optional[str]] = mapped_column(String(64), index=True, nullable=True)
    # D17: housekeeping visibility, not lifecycle — a loop archives only after it has ended
    # (B2.3 refuses archiving a running loop), and archiving destroys nothing, so this is
    # orthogonal to `ending_state` below rather than a terminal value of the same axis. Mirrors
    # `Agent.archived_at`/`Conversation.archived_at`. NULL means visible in default listings.
    archived_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # D17: what happened, not housekeeping — the value a governance surface can count and filter
    # on ("4 complete · 1 stopped early · 2 running", B5.3) without string-matching `stop_reason`,
    # which stays exactly as free-text as it is today and keeps carrying the human explanation.
    # NULL while the loop is still running (`AIJob.enabled` is still the sole firing gate, D17).
    # Permitted values, deliberately only these two: "completed" (the queue drained on its own —
    # `stop_when_queue_empties`) and "stopped" (everything else that ends a loop: `stop_at`
    # elapsing, an operator stop, or any other path `scheduler.py`'s stop-condition check takes).
    # A third value is not wanted here — D17 rejected a single lifecycle-with-archived-as-terminal
    # design precisely so this column can stay a two-way fact instead of growing to answer
    # questions `archived_at` and `stop_reason` already answer between them.
    ending_state: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Design D10 (addendum, `2026-08-18-a-loop-writes-its-own-queue`, task A1.1): who decides
    # whether this loop's queue may be extended. NULL means the current default — the operator —
    # exactly the reasoning `Agent.default_permission_mode` above already states: a row storing
    # today's default would keep saying it after the default moved. The only other permitted value
    # is "creator", set by `POST /loops/{id}/control` (operator-only — delegation is the
    # operator's decision to make, not the creator agent's to take). Resolve at the point of use
    # (`_authorize_loop_task_creation`, `tasks.py`), never write "operator" into this column.
    control: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    # Design D2 (`a-loop-declares-whether-it-needs-evidence`): whether this loop's approved work has
    # to be demonstrated by accepted evidence before approval writes it to the project's main
    # branch. NULL means "the product's current default", which is the reasoning `control` above
    # already states: a row that stores today's default keeps asserting it after the default moves,
    # so the resolution belongs at the point of use — `task_integration.merge_targets`, which reads
    # the loop for the declaration and the task for the default. Deliberately no `default=` and no
    # `server_default=`: "the operator said no" and "the operator did not say" must stay
    # distinguishable rows, or a later change to the default becomes a data migration.
    #
    # This is a **loop and flow** column, because `Loop` is the row for both (design D10). A flow
    # never sets it and its NULL never resolves to "no evidence": a document's requirements are the
    # evidence chain, so `merge_targets` answers a flow from `spec_document_id` before it reaches
    # any default. Only an explicit value from the operator overrides that.
    work_needs_evidence: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)

    # Design D11 (addendum, task A2.1): an edit to a loop's definition is always accepted and
    # staged here, never applied on the spot — a firing already under way keeps the definition it
    # was briefed with. Applied by `scheduler._apply_pending_loop_edit` at the loop's next firing,
    # before that firing's briefing is composed. NULL means "no change staged to this field",
    # mirroring `JobUpdate`'s own untouched-vs-explicit convention for the live columns above, so
    # an edit that only touches `purpose` leaves `stop_at`/`stop_when_queue_empties` alone.
    pending_purpose: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    pending_stop_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    pending_stop_when_queue_empties: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # `a-flow-is-configured-from-its-own-tab` D2: the default agent the loop's job will name from
    # the next firing (migration 0110). Applied by `scheduler._stage_pending_loop_edit`.
    pending_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Task A2.5: who staged the pending edit and when — the agent name, or the literal string
    # "operator" (never NULL for an operator edit; NULL here means "no pending edit", the same
    # role `pending_edit_at` plays below, so "operator" cannot collapse into "unset").
    pending_edit_actor: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The sentinel for "is there a pending edit at all" — non-NULL iff at least one of the four
    # pending_* fields above is set (an edit always touches at least one, mirroring
    # `_loop_opts_in`'s own "at least one field" rule for loop creation).
    pending_edit_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        Index("ix_loops_project", "project_id"),
        # F53: unique only among *live* (non-archived) loops — see `spec_document_id` above.
        Index(
            "ux_loops_spec_document_live",
            "spec_document_id",
            unique=True,
            sqlite_where=text("archived_at IS NULL"),
        ),
    )


class AgentJobDeletion(Base):
    """Durable attribution tombstone for an agent-deleted scheduled job.

    Historical only as of design D16 (B2.1): `DELETE /api/v1/jobs/{job_id}` refuses outright
    instead of deleting, so no new row is written here — an archived job's attribution lives on
    `AIJob.updated_by_run_id` instead, since the row itself survives. Kept, not dropped: rows
    written before this change are still real history, and a project's cascade-delete still needs
    somewhere to clean them up from.
    """

    __tablename__ = "agent_job_deletions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    job_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    project_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    deleted_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class PermissionRequest(Base):
    """One permission decision a run is waiting on an operator to make.

    Created by the approval tool under the operator-answered posture and polled by that same
    tool until `status` leaves "pending". The row outlives the answer so a denial stays visible
    after the fact; `decided_at` distinguishes an answer from a timeout, which also writes a
    terminal status rather than leaving the row pending forever.
    """

    __tablename__ = "permission_requests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # Denormalized from the opening run, for the same reason as `Question.conversation_id`.
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    tool_name: Mapped[str] = mapped_column(String(128), nullable=False)
    tool_use_id: Mapped[str] = mapped_column(String(128), default="", nullable=False)
    tool_input: Mapped[dict] = mapped_column(JSON, default=dict, nullable=False)
    # What "Workspace only" would have decided for this call, shown on an "Ask me" card as advice:
    # `{"allow": bool, "reason": str}`, or null when none was worked out. It decides nothing
    # (`an-ask-me-card-says-what-workspace-only-would-decide`, D3).
    workspace_verdict: Mapped[Optional[dict]] = mapped_column(JSON, nullable=True)
    # "pending" | "allowed" | "denied" | "expired"
    status: Mapped[str] = mapped_column(String(16), default="pending", nullable=False, index=True)
    # The operator has finished looking at an expired request and cleared it from view.
    #
    # Separate from `status` on purpose. `status` is the run-facing fact — what the agent was told,
    # and the audit record of who authorised what. Whether the operator has since tidied the card
    # away says nothing about that, and folding the two would make "dismissed" look like a decision
    # to every reader of `status`, including the run's own poll.
    dismissed: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    dismissed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    decided_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (Index("ix_permission_requests_project_status", "project_id", "status"),)


# The five triggers design.md enumerates. v1 generates uniformly for all of them and records
# which one fired — a deliberate deferral, not a conclusion; see
# `project_checkpoint_trigger_prompts_provisional`.
CHECKPOINT_TRIGGERS = (
    "context_pressure",
    "operator",
    "delegation",
    "run_failure",
    "task_completion",
)

# "ready" means a record exists, carries a written half, and passed its probes — never "the run
# stopped", which is precisely the readiness signal this change exists to remove.
CHECKPOINT_STATUSES = (
    "ready",
    # Envelope computed, written half absent: the worker returned nothing usable. Still a
    # useful record — the computed half is the verifiable half — but nothing to *read*.
    "unwritten",
    # The probes disagreed with the database. Set in section 6; section 5 never produces it.
    "failed",
)


class Checkpoint(Base):
    """A durable summary of where a conversation got to, generated by the Hub.

    Hybrid by design (exploration task 1.5): a structured envelope the Hub computes and can
    therefore *check*, carrying one markdown body only the model can write. The split is
    verifiability, not style — a model asked for a timestamp it could not obtain invented one,
    and a model asked for pending work reported none from a worktree that is always clean.

    Lineage is stored (`previous_checkpoint_id` for order, `lineage_id` for cheap grouping);
    participation is *not*, because `Task.created_by_run_id -> Run -> (agent, conversation)`
    already answers it as a join. Conflating them gives a `lineage_id` that means two things.
    """

    __tablename__ = "checkpoints"

    # Ordered by an autoincrement key, not by `created_at`, and not by the string id. Two
    # checkpoints created in the same clock tick (measured on Windows: `datetime.now()` can return
    # an identical value across five consecutive calls) used to tie-break on `Checkpoint.id.desc()`
    # — a random `ckpt-…` id with no relationship to insertion order — so "which checkpoint is
    # newest" picked the wrong one roughly half the time (F55). Same shape as `TaskTransition`,
    # `InboundQueueEntry` and `Conversation.sequence`, for the identical reason.
    #
    # `primary_key=True` is deliberately not set on the column — the primary key is declared in
    # `__table_args__` instead, with an explicit name (same reasoning as `Conversation.sequence`,
    # `models.py:406-411`): an unnamed constraint gets whatever name SQLAlchemy or SQLite happens
    # to assign, and migration `0088`'s downgrade has to `drop_constraint` it by name — a database
    # built by `create_all` from this model must produce the identical name, or the downgrade
    # cannot find what to drop. Same reasoning for `id`'s unique constraint.
    sequence: Mapped[int] = mapped_column(Integer, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("conversations.id"), nullable=False, index=True
    )
    # Which loop this checkpoint belongs to, if the conversation it summarises was a loop firing.
    # Same "deliberately not a ForeignKey" reasoning as every other loop-adjacent column
    # (`models.py:636-647`). Stamped by `create_checkpoint`, not derived at read time (design D4) —
    # every firing creates a new conversation, so deriving this via a join would be a four-table
    # walk on every read instead of one indexed column.
    loop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    agent: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    trigger: Mapped[str] = mapped_column(String(32), nullable=False)
    status: Mapped[str] = mapped_column(String(16), nullable=False)

    # A **conversation's** chain, not a loop's. `lineage_id` is the first checkpoint's id, carried
    # forward, so "show me this thread" is one indexed read rather than a walk.
    #
    # This said "linear, single-agent chain" until `loop-becomes-a-flow` group 6, which is the
    # comment `agent-loops` §231 has disagreed with since loops existed: a firing is briefed with
    # the checkpoint of "any prior firing of that same loop, regardless of which conversation
    # produced it", and `latest_checkpoint_for_loop` retrieves exactly that way. Nothing had to
    # settle the disagreement while a loop had one agent; a flow has several, so it does.
    #
    # The correction is not "single-agent becomes multi-agent". `generate_checkpoint` anchors on
    # `latest_checkpoint(conversation.id)`, and a loop may not be resume-mode (`api/v1/jobs.py`
    # refuses it: continuity is by checkpoint, not by resumed session), so **every** loop firing is
    # a fresh conversation and every loop checkpoint sets `previous_checkpoint_id=None` and founds
    # its own lineage. These two columns have never linked a loop's checkpoints together and do not
    # now. A loop's continuity is `loop_id` plus `created_at`, which is what
    # `latest_checkpoint_for_loop` reads; this chain links the firings of a single conversation,
    # which for a loop is always exactly one.
    previous_checkpoint_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    lineage_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)

    # Which turns this checkpoint accounts for. The next one anchors on it and reads only what
    # came after, rather than re-reading the transcript from the start.
    covers_from_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    covers_through_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    # How it was generated. No foreign key, for the reason `WorkerInvocation.runner_id` has none.
    worker_invocation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    runner: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)

    # --- The computed half. Never solicited from a model. ---
    # [{"path": ..., "commits": [...]}] derived from the conversation's own auto-snapshot commits.
    files_changed: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # `tasks` is project-scoped and carries no conversation, so this is the agent's *whole* list,
    # identical across its concurrent conversations. The payload says so in its `scope` key rather
    # than leaving a reader to assume otherwise — see `checkpoints.TASK_SCOPE_NOTE`.
    tasks: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    open_questions: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    permission_decisions: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    runtime_overrides: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    # --- The written half. NULL is a real state: status is then "unwritten". ---
    body: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # Stable ids of the recorded observations this checkpoint summarises, each with a short
    # preview. A summary is lossy by construction; citations give it an exact escape hatch, so
    # what the narrative compressed away stays recoverable without re-running a tool and without
    # similarity search. `recall` materialises one by id.
    citations: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    # --- What tells one checkpoint from another (`every-checkpoint-findable-and-readable`). ---
    # Written by the same generation call as the body; NULL only on a checkpoint taken before that
    # change that the one-time fill has not reached yet. `title_made_by` says who wrote them:
    # `model` (an answer was accepted), `hub_from_body` (both answers were rejected, so they are the
    # body's first words and opening sentences) or `hub_from_facts` (neither answer could be read,
    # so the title is the agent, trigger and date). Never a CHECK: the fill adds no new value and a
    # constraint here would mean recreating a table whose constraint names `0088` pinned.
    title: Mapped[Optional[str]] = mapped_column(String(120), nullable=True)
    summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    title_made_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # Why the Hub made them: what was wrong with the answers, or why none could be read. NULL when
    # the model wrote them.
    title_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The raw text of an answer that could not be read, kept for "show what the model returned" and
    # never shown as the body. NULL when there was none (the worker could not be reached).
    unreadable_answer: Mapped[Optional[str]] = mapped_column(Text, nullable=True)

    # --- The verdict (section 6). NULL until probed. ---
    probe_status: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    probe_findings: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    # Where this checkpoint went: the successor `cut_over` minted from it, or NULL if it was never
    # cut over. Written only by `cut_over`, by a conditional UPDATE, so two presses of one
    # checkpoint cannot both win (F293/F294, `a-checkpoint-is-handed-over-once-and-says-where-it-went`
    # D1, D3). Deliberately not a ForeignKey: SQLite does not enforce them here, and adding one
    # would mean a batch rebuild of a table whose constraint names `0088` pinned.
    cut_over_to_conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)

    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        PrimaryKeyConstraint("sequence", name="pk_checkpoints"),
        UniqueConstraint("id", name="uq_checkpoints_id"),
        CheckConstraint(
            "trigger IN ('" + "', '".join(CHECKPOINT_TRIGGERS) + "')",
            name="ck_checkpoints_trigger",
        ),
        CheckConstraint(
            "status IN ('" + "', '".join(CHECKPOINT_STATUSES) + "')",
            name="ck_checkpoints_status",
        ),
        # "ready" is the one status that promises something to read. Enforced here so a body-less
        # checkpoint cannot be presented as resumable by any code path, present or future.
        CheckConstraint(
            "status <> 'ready' OR body IS NOT NULL",
            name="ck_checkpoints_ready_has_a_body",
        ),
        Index("ix_checkpoints_conversation_created", "conversation_id", "created_at"),
        Index("ix_checkpoints_project_agent", "project_id", "agent"),
        # A conversation is handed over at most once, whichever checkpoint did it (design D2).
        # Keyed on `conversation_id`, so a chain P -> S1 -> S2 does not trip it: S1's checkpoint
        # belongs to S1. The backstop for two *different* checkpoints of one conversation raced.
        Index(
            "ix_checkpoints_one_handover_per_conversation",
            "conversation_id",
            unique=True,
            sqlite_where=text("cut_over_to_conversation_id IS NOT NULL"),
        ),
        # Migration 0196 (FR-13): the project's cut-over chain, read on every conversations list.
        # Covering, so the read never touches the checkpoint bodies.
        Index(
            "ix_checkpoints_project_cutovers",
            "project_id",
            "conversation_id",
            "cut_over_to_conversation_id",
            sqlite_where=text("cut_over_to_conversation_id IS NOT NULL"),
        ),
    )


class CheckpointNote(Base):
    """What an agent knew that never reached the transcript.

    Hub-side generation cannot recover what was never recorded: what the agent was *about* to do,
    what it suspects but did not verify, what it would warn a successor away from. So the agent is
    asked — through a tool, so that the request, the answer, and the *absence* of an answer are
    all observable, which prompt-and-parse would not be.

    A row, not a column on the conversation, for exactly that reason: "the agent had nothing to
    add" and "the agent was never asked" must not be the same absence.

    Notes are an **input** to generation and never the artifact. `consumed_by_checkpoint_id`
    records which checkpoint took them, so a second checkpoint does not silently reuse notes
    written for the first.
    """

    __tablename__ = "checkpoint_notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    conversation_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    agent: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # What the agent was in the middle of doing when it was asked.
    intent: Mapped[str] = mapped_column(Text, nullable=False)
    # Believed but unverified — the things a transcript records as silence.
    suspicions: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # What a successor should be steered away from.
    warnings: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    consumed_by_checkpoint_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_checkpoint_notes_conversation_created", "conversation_id", "created_at"),
    )


# Every way a worker invocation can end. Kept in one place so the check constraint and
# `worker.OUTCOMES` cannot drift; a test asserts they agree.
WORKER_OUTCOMES = (
    "ok",
    "unsupported_cli",
    "unknown_model",
    "spawn_failed",
    "nonzero_exit",
    "timeout",
    "unparseable",
    "schema_invalid",
    # An autonomous call not spawned because the project's token budget is spent
    # (`worker-spend-counts-against-the-budget`, F240).
    "budget_exhausted",
)


class WorkerInvocation(Base):
    """One out-of-band, single-purpose model call, and what it cost.

    Deliberately not a `Run`: a worker is not a turn, and recording one under an agent's name
    would make that agent look busy to `turn_scheduler` (see `worker.py`). This table is the
    whole accounting surface for such calls.

    `runner_id` carries **no foreign key**, on purpose. This is an audit record, and an audit
    record that a runner deletion could cascade away — or that could block one — is not an audit
    record. It stores which runner was chosen at the time, which stays true afterwards.
    """

    __tablename__ = "worker_invocations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # What the call was for — "checkpoint", "probe", … — so cost can be attributed per purpose.
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # The Hub owns and versions its prompts; a change in output quality must be attributable to
    # the prompt that produced it, which means the version is recorded, not inferred.
    prompt_version: Mapped[str] = mapped_column(String(64), nullable=False)
    runner_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    cli: Mapped[str] = mapped_column(String(16), nullable=False)
    model: Mapped[Optional[str]] = mapped_column(String(256), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    outcome: Mapped[str] = mapped_column(String(32), nullable=False)
    exit_code: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    duration_ms: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # All nullable: a call that never spawned has no usage, and a provider that does not report a
    # dimension leaves it unknown rather than zero.
    input_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    output_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_read_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cache_write_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    reasoning_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    cost_usd_micros: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # The call's tokens normalised as a turn's are (`WorkerUsage.normalised_total`): what joins the
    # project total and the token budget (F240). Null when the call reported no token count.
    total_tokens: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # A Copilot one-shot call's credit charge (a-copilot-run-shows-its-credits, design D5).
    # Nullable: not every worker call is a Copilot call, and a non-Copilot one reports nothing.
    ai_nano_aiu: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    premium_requests: Mapped[Optional[float]] = mapped_column(Float, nullable=True)
    # spend-units (migration 0202), as on `TurnUsage`.
    estimated_usd_micros: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    price_ref: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    billing: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "outcome IN ('" + "', '".join(WORKER_OUTCOMES) + "')",
            name="ck_worker_invocations_outcome",
        ),
        CheckConstraint(
            "error IS NOT NULL OR outcome = 'ok'",
            name="ck_worker_invocations_failure_explained",
        ),
        Index("ix_worker_invocations_project_created", "project_id", "created_at"),
        Index("ix_worker_invocations_project_kind", "project_id", "kind"),
    )


# Phase is the document's state, and it is the Hub's to change. It is stored here rather than in
# the document because the document is a file the operator can edit, and a gate whose value lives
# where the gated party can write it is not a gate. `aw-spec-status` in the rendered markup is a
# copy for a human reading the file, never the authority. `proposed` was retired by migration 0149
# (`exploring-ends-at-an-approved-plan`): approval goes straight from `exploring`.
SPEC_PHASES = ("exploring", "approved", "archived", "current")

# Restated from `spec_payload.KINDS` (this module does not import that one, the same way it does
# not import `spec_lifecycle`'s phase constants) so the CHECK below can state the vocabulary
# without a cross-package import at the ORM layer. Migration `0074` restates the same list again,
# standalone, for the reason every migration restates its own values: migrations run without the
# rest of the package importable in the same way.
SPEC_KINDS = ("baseline", "system-map", "roadmap", "change-spec", "capability")

SPEC_EVENT_ACTORS = ("operator", "agent", "system")
SPEC_EVENT_ORIGINS = ("control", "submission", "lifecycle")

# What happens to work that ignores this document. **Not phase.** Phase asks "has the operator
# agreed to this?"; rigor asks "what does the system do about work that does not satisfy it?" A
# `gate` document can still be exploring, and an approved document can still be a sketch — treating
# every approved document as enforcing is the barrier-heavy product the direction rules out.
#
# `sketch` is the default and blocks nothing. `contract` reports and blocks nothing — it is a
# statement of intent. `gate` refuses a task's approval while a requirement it serves is unverified.
SPEC_RIGORS = ("sketch", "contract", "gate")
DEFAULT_SPEC_RIGOR = "sketch"


class SpecDocument(Base):
    """One specification document's Hub-owned state.

    The file on disk is the document; this row is what cannot live in a file —
    the phase, the digests that detect an edit made outside the Hub, and the
    identifier bookkeeping that must survive rewording.
    """

    __tablename__ = "spec_documents"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    path: Mapped[str] = mapped_column(String(255), nullable=False)
    title: Mapped[str] = mapped_column(String(512), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(32), nullable=False, default="change-spec")
    phase: Mapped[str] = mapped_column(String(32), nullable=False, default="exploring")
    # The digest of the file as the Hub last wrote it. A file whose digest no longer matches was
    # edited by someone else, which the Hub reports and never resolves on the operator's behalf.
    content_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Per-requirement text digests, keyed by minted identifier. Nothing in this change reads them;
    # they exist so a later change can tell that a requirement's *meaning* moved out from under
    # evidence accepted against the old wording. Kept in the database rather than the file for the
    # same reason as `phase`.
    requirement_digests: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Retired, unread (`amendments-main-watch-and-the-next-slice`, D3, migration 0153): approval's
    # evidence rule is the task's level. Kept because dropping it is an SQLite table rebuild.
    rigor: Mapped[str] = mapped_column(
        String(16), default="sketch", server_default="sketch", nullable=False
    )
    # When the operator declared exploration finished. Null while exploring.
    explore_closed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # When this document was first approved, ever. Set once, in `spec_lifecycle.transition()`, the
    # first time `to_phase == APPROVED`, and never touched again — **unlike `explore_closed_at`
    # above, which resets to NULL on every reopen** ("reopening genuinely reopens",
    # `spec_lifecycle.py:253-257`). The two columns look identical (a nullable phase-history
    # timestamp) and behave oppositely on purpose: `explore_closed_at` answers "is exploration
    # closed right now", `first_approved_at` answers "has this path ever been signed off on", which
    # is what `rename_document`'s refusal needs (`task-dependencies` design D6) — an approved
    # document that archives or reopens still must not have its path pulled out from under a task
    # elsewhere that imported from it while it was approved.
    first_approved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Where a change document's authoring stands, and how big the work is (`spec_journey`, `0122`).
    # Held here, not in a conversation, so any conversation resumes it. Null on every document that
    # is not a change; a null size is briefed as large. Validated in `spec_journey`, not by a CHECK,
    # so a project-defined journey needs no table recreate.
    step: Mapped[Optional[str]] = mapped_column(String(48), nullable=True)
    size: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # What this document's tasks are named by (`readable_ids`), derived from the title and editable
    # until its first task exists. `acronym_chosen` is the operator having edited it: a title change
    # re-derives an acronym the Hub picked and leaves theirs alone.
    acronym: Mapped[Optional[str]] = mapped_column(String(5), nullable=True)
    acronym_chosen: Mapped[bool] = mapped_column(
        Boolean, default=False, server_default="0", nullable=False
    )
    # The short tag a task card names this spec by (`spec_tags`, migration 0176): at most 24
    # characters, unique within the project. Written by the author in a submission, else derived from
    # the title the first time a board needs it. Null until one of the two has happened.
    tag: Mapped[Optional[str]] = mapped_column(String(24), nullable=True)
    # Superseded and held are marks, not phases (`an-agent-the-operator-trusts-can-tidy-the-specs`,
    # D2, migration 0172): the phase machine and its operator gates stay as they are. A superseded
    # document keeps its phase and content and cannot be built; clearing the mark nulls all four.
    # `superseded_by` is the actor's name, from its credential.
    superseded_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    superseded_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    superseded_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    superseded_successor: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # The operator's hold: a tidy act on a held document is refused. Only the operator sets it.
    held_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    held_note: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )

    __table_args__ = (
        UniqueConstraint("project_id", "path", name="uq_spec_documents_project_path"),
        CheckConstraint(
            "phase IN ('" + "', '".join(SPEC_PHASES) + "')",
            name="ck_spec_documents_phase",
        ),
        CheckConstraint(
            "kind IN ('" + "', '".join(SPEC_KINDS) + "')",
            name="ck_spec_documents_kind",
        ),
        # The strongest available statement that `current` is where capability documents live and
        # nowhere else — enforced even against a row inserted some other way than
        # `spec_lifecycle.create_document`. Same cross-column shape `0058` uses for
        # `origin_type`/`origin_agent`. A capability may also be `archived`: retired (`0121`, F536).
        CheckConstraint(
            "(kind = 'capability' AND phase IN ('current', 'archived')) OR "
            "(kind != 'capability' AND phase != 'current')",
            name="ck_spec_documents_kind_phase",
        ),
        # No CHECK on `rigor`, deliberately, for the reason recorded on `TaskTransition.origin`: a
        # table-level CHECK naming a column makes that column undroppable in SQLite, which would
        # make 0069 irreversible. The values are declared once in `SPEC_RIGORS` and refused on the
        # way in by `spec_rigor.set_rigor`, which is the only writer.
    )


class SpecDocumentMerge(Base):
    """One (capability document, change document) pair an operator has folded together.

    The corpus absorbs a finished change by explicit authored merge, not automatic requirement
    migration — this table is the record of that act, not the content itself (the content lands on
    `SpecDocument.requirement_digests`/rendered file the same way any other write does, through
    `save_document`). `actor_kind = 'operator'` is stronger than every other `actor_kind` CHECK in
    this file: this table exists *because* the operator's authorship is the point, and the CHECK
    makes that true even against a caller that reaches the table directly, not only against the one
    route this change adds.

    Widened by 0172: an agent's fold is admitted too, but only with the run it came from, so an
    agent row always names the run that made it (`an-agent-the-operator-trusts-can-tidy-the-specs`).
    The constraint keeps its name, which the migration and its downgrade find it by.
    """

    __tablename__ = "spec_document_merges"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    capability_document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    change_document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    note: Mapped[str] = mapped_column(String(2000), nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "actor_kind = 'operator' OR (actor_kind = 'agent' AND run_id IS NOT NULL)",
            name="ck_spec_document_merges_actor_is_operator",
        ),
        Index("ix_spec_document_merges_capability", "capability_document_id", "created_at"),
        Index("ix_spec_document_merges_change", "change_document_id", "created_at"),
    )


class SpecRigorEvent(Base):
    """Every change of a document's rigor, and who made it. Never updated, never deleted.

    The operator's escape hatch from a gate is to demote the document — which is a legitimate
    decision precisely because it leaves this row. A hidden override would be the same act without
    the record, and the record is the whole difference.

    The digest current at the moment is stored so a change cannot be explained away later: a policy
    that is operator-editable is exactly the kind whose history stops being reconstructible.
    """

    __tablename__ = "spec_rigor_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    from_rigor: Mapped[str] = mapped_column(String(16), nullable=False)
    to_rigor: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # The document's content digest when the change was made. A rigor change is compare-and-swap
    # against this, so it cannot silently land on a document edited underneath it.
    digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_spec_rigor_events_actor_kind",
        ),
        Index("ix_spec_rigor_events_document", "document_id", "created_at"),
    )


class SpecDocumentEvent(Base):
    """Append-only history of everything that happened to a document.

    Nothing in this change reads it. It ships now because it **cannot be
    backfilled**: a telemetry query written later would report on the fraction
    of work that happened after the query existed, which is worse than no
    telemetry because it looks complete.
    """

    __tablename__ = "spec_document_events"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # What changed: "created", "content", "phase", or "rerendered" (a Hub-initiated
    # regeneration of the navigation/map region, distinct from authored content — see
    # corpus-aware-documents design D6/D7).
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # The agent's name, or how the operator identified themselves. Never accepted from a request
    # body — it comes from the credential the run was minted with.
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    origin: Mapped[str] = mapped_column(String(16), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    detail: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_spec_document_events_actor_kind",
        ),
        CheckConstraint(
            "origin IN ('" + "', '".join(SPEC_EVENT_ORIGINS) + "')",
            name="ck_spec_document_events_origin",
        ),
        Index("ix_spec_document_events_document", "document_id", "created_at"),
    )


class SpecGapAcknowledgement(Base):
    """A gap on a specification document that its author or the operator chose to leave, with why.

    `ready-means-the-same-thing-to-the-author-and-the-operator` FR-3, FR-4. Kept beside the
    document, never inside its payload, so a save that replaces the whole payload cannot erase or
    forge one. Keyed by (code, place) so a reworded gap keeps its acknowledgement; a row is dropped
    when its gap is no longer reported.
    """

    __tablename__ = "spec_gap_acknowledgements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    code: Mapped[str] = mapped_column(String(64), nullable=False)
    place: Mapped[str] = mapped_column(String(255), nullable=False, default="")
    reason: Mapped[str] = mapped_column(Text, nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("document_id", "code", "place", name="uq_spec_gap_ack_gap"),
        Index("ix_spec_gap_acknowledgements_document", "document_id"),
    )


class SpecCriterionConfirmation(Base):
    """An agent's word that one acceptance criterion was checked against the current code, and is
    either new behaviour or a guard (`existing-behaviour-is-caught-before-the-build` D1, D2).

    Beside the document, never in its payload, for the reason `SpecDocument.phase` is in the
    database: a gate whose value lives where the gated party can write it is not a gate. One row
    per (document, criterion key), replaced by a later confirmation. `criterion_digest` is the
    criterion's `spec_digest.criterion_digest` when it was confirmed; the row counts only while it
    equals the criterion's digest as the document now stands.
    """

    __tablename__ = "spec_criterion_confirmations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    criterion_key: Mapped[str] = mapped_column(String(128), nullable=False)
    kind: Mapped[str] = mapped_column(String(16), nullable=False)  # "new" | "guard"
    criterion_digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # The agent, from the run credential; never from a request body.
    actor: Mapped[str] = mapped_column(String(128), nullable=False)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("document_id", "criterion_key", name="uq_spec_criterion_confirmation"),
        Index("ix_spec_criterion_confirmations_document", "document_id"),
    )


class SpecEditProposal(Base):
    """One pending, individually acceptable edit against a `contract`/`gate`-rigor document.

    `openspec/changes/2026-08-17-authoring-rigor-and-scope` design.md D1-D3. At `sketch` rigor an
    agent's submission writes the live document directly, exactly as before this table existed; at
    `contract`/`gate` it lands here instead, one row per changed unit (a requirement, or the whole
    non-requirement metadata bundle), until an operator accepts or rejects it.

    `unit_key` is the requirement's **key** (`spec_payload.Requirement.key`), never a minted
    identifier — a brand-new (`add`) requirement has no identifier until the proposal that creates
    it is accepted, since minting happens only inside `save_document`'s write path, which a gated
    submission does not reach. Deliberately no `CheckConstraint` naming `status`/`unit_kind`/
    `change_kind`: those are validated by the one writer function (`spec_service.propose_edit`),
    the same way `SpecDocument.rigor` is, not by the schema — see that column's own comment for why
    a table-level CHECK is the thing to avoid on a column that might need to change later.
    """

    __tablename__ = "spec_edit_proposals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    unit_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # "requirement" | "metadata"
    unit_key: Mapped[str] = mapped_column(String(64), nullable=False)
    change_kind: Mapped[str] = mapped_column(String(16), nullable=False)  # "add"|"modify"|"remove"
    # `add` proposals only (D2): the key of the requirement this one was submitted immediately
    # after, or null for "first". Lets the UI render a brand-new requirement near where the
    # submission placed it instead of in an undifferentiated pile — the in-position anchor an
    # `add` proposal would otherwise have no way to carry, since it has no existing row yet.
    position_after_key: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    proposed_payload: Mapped[Any] = mapped_column(JSON, nullable=False)
    previous_payload: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # `document.content_digest` at proposal-creation time — the staleness compare-and-swap (D5),
    # the same discipline `spec_rigor.set_rigor`'s own `expected_digest` already uses. Nullable to
    # match `SpecDocument.content_digest`'s own optionality — a document promoted to `contract`/
    # `gate` rigor is expected to already carry a digest (rigor promotion refuses an unwritten
    # document), but there is no schema-level reason to make this column stricter than the value
    # it is compared against.
    expected_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    status: Mapped[str] = mapped_column(
        String(16), nullable=False, default="pending", server_default="pending"
    )  # "pending" | "accepted" | "rejected" | "stale"
    proposer_actor_kind: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    proposer_actor_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    proposer_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # Always an operator name when set — enforced in `spec_service.accept_proposal`/
    # `reject_proposal`, not by a constraint, mirroring how `spec_rigor.set_rigor`'s operator-only
    # check is enforced in code rather than in the schema.
    resolved_by_actor_name: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    resolution_reason: Mapped[str] = mapped_column(Text, nullable=False, default="")

    __table_args__ = (Index("ix_spec_edit_proposals_document_status", "document_id", "status"),)


# A requirement removed from its document keeps its row: what it once demanded, and what was built
# for it, is a question that outlives the requirement.
SPEC_REQUIREMENT_STATES = ("active", "retired")

# Where a digest change was observed. `hub` is a submission the Hub itself wrote; `external` is a
# change found by reindexing a file somebody edited directly. Telling them apart is the difference
# between "an agent reworded this" and "the file moved under us".
SPEC_REVISION_SOURCES = ("hub", "external")

# What happened to the requirement, not what it means. Whether a rewording was editorial or
# substantive is a judgement an operator makes later; recording it as a fact here would decide it.
SPEC_REVISION_CLASSIFICATIONS = ("created", "reworded", "retired", "restored")


class SpecRequirement(Base):
    """One requirement, addressable from outside the document that declares it.

    Derived, never authoritative: rebuilt from the document on every save, and reconstructible from
    the files alone. It holds no wording — only the digest of it — so this row cannot come to
    disagree with the document about what a requirement says.

    `identifier` is minted per document (`spec_identity` reads its high-water mark from the
    document's own file), so `FR-1` exists in every document and the uniqueness that can hold is
    per document. Everything that points at a requirement points at `id`, which is unambiguous
    regardless.
    """

    __tablename__ = "spec_requirements"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    # The minted public handle, `FR-n`. Stable across rewordings and never reissued after removal.
    identifier: Mapped[str] = mapped_column(String(32), nullable=False)
    # The agent's document-scoped handle. Kept because it is what re-resolves a requirement after a
    # rewording — the identifier survives precisely by being mapped from this.
    key: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="active")
    # The semantic digest, from `spec_digest.semantic_digest`. Evidence pins against this value.
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    # Which canonicalization produced `digest`. A digest taken under an older rule is then
    # recognisable as such rather than reading as a rewording.
    digest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    # Where it sits in the rendered document, as a fragment reference.
    anchor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    # The vault fact ids the requirement cites in its `facts`, as a JSON list (migration 0206,
    # `agents-can-search-and-navigate-the-vault` FR-10); `[]` when it cites none. NULL on a row not
    # reindexed since the column was added: its citations are unknown, not none.
    facts: Mapped[Optional[List[str]]] = mapped_column(JSON, nullable=True)
    # When the index last agreed with the file.
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint(
            "project_id",
            "document_id",
            "identifier",
            name="uq_spec_requirements_document_identifier",
        ),
        CheckConstraint(
            "state IN ('" + "', '".join(SPEC_REQUIREMENT_STATES) + "')",
            name="ck_spec_requirements_state",
        ),
        Index("ix_spec_requirements_document", "document_id", "identifier"),
        Index("ix_spec_requirements_project_state", "project_id", "state"),
    )


class SpecRequirementRevision(Base):
    """Append-only: every time a requirement's meaning moved, and who moved it.

    This is what makes "the meaning changed under this evidence" a fact rather than an inference.
    It cannot be backfilled — a digest that was never recorded cannot be recovered from the current
    file — so it is written from the first indexed requirement, before anything reads it.
    """

    __tablename__ = "spec_requirement_revisions"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    requirement_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_requirements.id"), nullable=False
    )
    document_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_documents.id"), nullable=False
    )
    # Null on the first revision: a requirement that did not exist has no previous meaning.
    previous_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    digest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    classification: Mapped[str] = mapped_column(String(32), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # Never accepted from a request body — it comes from the credential the run was minted with.
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The wording the requirement had after this revision (migration 0131); null on a retirement,
    # and on every revision recorded before 0131, whose wording a digest cannot give back.
    statement: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "source IN ('" + "', '".join(SPEC_REVISION_SOURCES) + "')",
            name="ck_spec_requirement_revisions_source",
        ),
        CheckConstraint(
            "classification IN ('" + "', '".join(SPEC_REVISION_CLASSIFICATIONS) + "')",
            name="ck_spec_requirement_revisions_classification",
        ),
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_spec_requirement_revisions_actor_kind",
        ),
        Index("ix_spec_requirement_revisions_requirement", "requirement_id", "created_at"),
    )


class TaskRequirementLink(Base):
    """The work a requirement has, as a row rather than a string.

    `Task.requirements` held `"FR-8 — initialize-members"`: something that looks like a reference
    and resolves to nothing. It cannot be joined, cannot be checked, and does not notice when FR-8
    is reworded or retired. Every question this change exists to answer is a join away with rows and
    unanswerable without them.

    **Not removed when a task reaches a terminal state.** "What work served this requirement?" is
    asked mostly about finished work, so deleting on completion would erase the answer exactly when
    it becomes interesting.
    """

    __tablename__ = "task_requirement_links"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    requirement_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_requirements.id"), nullable=False
    )
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="system")
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("task_id", "requirement_id", name="uq_task_requirement_links_pair"),
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_task_requirement_links_actor_kind",
        ),
        Index("ix_task_requirement_links_requirement", "requirement_id"),
        Index("ix_task_requirement_links_task", "task_id"),
    )


class TaskRequirementReference(Base):
    """A reference naming no requirement this project has, kept verbatim.

    The migration from free text must never discard a value it cannot interpret and must never
    invent a requirement to match one. What is left over lands here with its original string, so a
    mis-parse is re-derivable rather than reconstructed from a backup — and so an operator can see
    that a task used to name something.
    """

    __tablename__ = "task_requirement_references"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    # Exactly what the task carried. Not normalized, not trimmed to the part that parsed.
    reference: Mapped[str] = mapped_column(Text, nullable=False)
    # Why it did not resolve: "unknown", "ambiguous", or "unparsed".
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_task_requirement_references_task", "task_id"),)


class TaskDependency(Base):
    """An edge: `task_id` may not start until `depends_on_task_id` is `approved`.

    A join table, not a JSON list on `Task.depends_on` (`task-dependencies` design D3): the gate
    asks "are all my prerequisites approved", a join over `depends_on_task_id`; the board asks
    both directions, what blocks this and what this blocks. A JSON array answers the first badly
    and the second not at all, and neither can be indexed. `task_requirement_links` above is the
    precedent for a link table shaped like this one.

    **Has a `ForeignKey` on both ends, `ondelete="CASCADE"` — a deliberate departure from
    `Question.blocked_task_id` above, which carries none because "the block record must outlive a
    deleted task rather than cascade or refuse."** That reasoning does not transfer: a question is
    a record of something that happened and stays true after the task it named is gone, but a
    dependency naming a task that no longer exists is not a fact worth keeping — it is a hole in a
    graph, so losing the edge with the task is correct rather than a loss of information. As with
    `JobRun.job_id`/`Loop.job_id` above, the cascade is declarative rather than enforced today:
    `PRAGMA foreign_keys` is never turned on for this app's SQLite connections
    (`project_lifecycle.py::_project_scoped_tables`), and nothing yet deletes a `Task`. It documents
    the intended behaviour and takes effect the day either of those changes.
    """

    __tablename__ = "task_dependencies"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    depends_on_task_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("tasks.id", ondelete="CASCADE"), nullable=False
    )
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("task_id", "depends_on_task_id", name="uq_task_dependencies_pair"),
        Index("ix_task_dependencies_task", "task_id"),
        Index("ix_task_dependencies_depends_on", "depends_on_task_id"),
    )


class TaskDependencyReference(Base):
    """A declared `depends_on` entry that `materialise()` could not turn into an edge, kept verbatim.

    `TaskRequirementReference`'s precedent, for the same reason (`task-dependencies` design D7):
    "unresolvable requirement names are preserved rather than dropped… the unrecognised name is the
    evidence of what went wrong" — extended here to a dangling *dependency* rather than a dangling
    requirement.

    In practice this should be rare and specifically about **imports**: an unresolved local key is
    caught by `spec_completeness`'s `depends_on_unresolved` check and refused at `propose()`, so a
    document cannot reach `approved` (where `materialise()` runs) carrying one. An import is
    different — `import_not_approved` is checked at `propose()` too, but the referenced document can
    be reopened in the window between a document's `propose()` and its `approve()`, which is exactly
    the race this table exists to record rather than silently swallow or raise out of an approval.

    Rows are replaced per task on every `materialise()` call (mirrors `absorb_free_text`'s
    `replace=True` default): a reference that resolves on a later approval is removed, not left
    stale beside the edge that superseded it.
    """

    __tablename__ = "task_dependency_references"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    # The depends_on key exactly as declared — not the document/key it names, which is exactly what
    # could not be resolved.
    reference: Mapped[str] = mapped_column(Text, nullable=False)
    # Why it did not resolve: "document_not_found", "document_not_approved", "key_not_found", or
    # "malformed_import".
    reason: Mapped[str] = mapped_column(String(32), nullable=False, default="unknown")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_task_dependency_references_task", "task_id"),)


# Open at the edges on purpose. Evidence is whatever demonstrates the work, and constraining it to
# what was imaginable at design time is how a record stops describing what was actually done. Values
# outside this list are accepted; the list is what the surfaces know how to label.
EVIDENCE_KINDS = (
    "test_result",
    "screenshot",
    "artifact_diff",
    "review_record",
    "manual_observation",
    "external_reference",
)

# `held` (`each-piece-of-evidence-is-judged-on-its-own`, migration 0149): a send-back that did not
# name the piece as failing keeps it at its commit, neither accepted nor rejected.
EVIDENCE_REVIEW_STATES = ("awaiting", "accepted", "rejected", "held")
#: What one piece's own decision may be (`decide`, the `decide_evidence` tool). `held` is not one of
#: them: only a send-back holds a piece, so it is recorded on a review but never asked for.
EVIDENCE_DECISIONS = ("accepted", "rejected")
#: What an `evidence_reviews` row may record.
EVIDENCE_REVIEW_DECISIONS = (*EVIDENCE_DECISIONS, "held")

# `superseded`: the requirement was reworded or retired while the candidate was open
# (`spec_index._supersede_drift`, F435).
DRIFT_STATES = ("candidate", "resolved", "superseded")
DRIFT_RESOLUTIONS = ("specification_updated", "implementation_corrected", "no_change_required")


class RequirementEvidence(Base):
    """Something produced to demonstrate a requirement, and what it was produced against.

    **Pinned to the digest, not the requirement.** Evidence accepted against one wording says
    nothing about a different wording, and without the pin that difference is unobservable after the
    fact. It is the whole mechanism behind staleness.

    The artifact lives in the project directory; this row records where. That division is the one
    the product already uses for specification documents, and it means an operator can open, diff,
    move and archive evidence with ordinary tools. A row whose artifact is gone reports that state
    rather than disappearing.
    """

    __tablename__ = "requirement_evidence"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    requirement_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_requirements.id"), nullable=False
    )
    # The requirement digest current when this was produced. Never recomputed.
    digest: Mapped[str] = mapped_column(String(64), nullable=False)
    digest_version: Mapped[int] = mapped_column(Integer, nullable=False, default=1)
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    # Where the artifact is, relative to the project directory. Empty for a kind that has none.
    locator: Mapped[str] = mapped_column(Text, nullable=False, default="")
    summary: Mapped[str] = mapped_column(Text, nullable=False, default="")
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    # Never accepted from a request body — it comes from the credential the run was minted with.
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    task_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("tasks.id"), nullable=True
    )
    # The current decision, materialised from the append-only reviews so a coverage query is one
    # join rather than a correlated subquery. `evidence_reviews` is what governs.
    review_state: Mapped[str] = mapped_column(
        String(16), default="awaiting", server_default="awaiting", nullable=False
    )
    # Set when retention removed the artifact. The record stays; this is how it says the attachment
    # is gone rather than pretending it is still there.
    artifact_removed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    produced_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    # What it takes to judge the piece (`evidence-carries-what-it-takes-to-judge-it`, vis-D5), as
    # the recorder supplied it: the command run, the tail of its output, and whether it covers the
    # requirement fully or partly. Null where none was given -- unknown, never invented.
    command: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    output: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    covers: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # The tests the piece names (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-
    # visible`, FR-1, migration 0212): `[{"id", "expect"}]`, each id as the project's check reports
    # it and `expect` `fails_first` or `guard` (`requirement_evidence.check_tests`). Null is none,
    # and such evidence is not probed.
    tests: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)

    __table_args__ = (
        CheckConstraint(
            "review_state IN ('" + "', '".join(EVIDENCE_REVIEW_STATES) + "')",
            name="ck_requirement_evidence_review_state",
        ),
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_requirement_evidence_actor_kind",
        ),
        Index("ix_requirement_evidence_requirement", "requirement_id", "produced_at"),
        Index("ix_requirement_evidence_project", "project_id"),
        # A firing asks what evidence a candidate task has, and whose (0198).
        Index("ix_requirement_evidence_task", "task_id"),
    )


class EvidenceProbe(Base):
    """What the fails-on-base probe found for one piece of evidence at one hand-in
    (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, FR-2, FR-4, FR-5,
    migration 0212): the evidence's named tests run on the code at the line of work's merge base
    with main, the branch's test files laid over it.

    `state` is `running` while it runs, then `probed` (each test has an outcome in `results`) or
    `not_probed` with a `reason` (`requirement_evidence.PROBE_REASONS`) and a `detail` in words.
    `results` is `[{"id", "expect", "outcome", "flagged"}]`. The newest row by `started_at` is the
    evidence's probe (`requirement_evidence.probe_view`).
    """

    __tablename__ = "evidence_probes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[Optional[str]] = mapped_column(
        String(64), ForeignKey("tasks.id"), nullable=True
    )
    evidence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("requirement_evidence.id"), nullable=False
    )
    # The task tip handed in, and the merge base with main the probe's tree was built from.
    tip_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    base_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The check whose `rerun_command` ran the tests (D6).
    check_name: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    detail: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    results: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('running', 'probed', 'not_probed')", name="ck_evidence_probes_state"
        ),
        Index("ix_evidence_probes_evidence", "evidence_id", "started_at"),
        Index("ix_evidence_probes_task", "task_id", "state"),
    )


class EvidenceReview(Base):
    """One decision about one piece of evidence. Never updated, never deleted.

    The same shape as `TaskTransition`, for the same reason: who decided, and on what basis, is the
    record. An update would let the last writer rewrite the history the review exists to create.
    """

    __tablename__ = "evidence_reviews"

    # Ordered by an autoincrement key, not by `created_at`, and not by the string id. Two reviews
    # committed in the same clock tick (the same measured cause as `Checkpoint.sequence`, F55:
    # Windows clock resolution is coarser than the microsecond precision `datetime.now()` implies)
    # used to tie-break on `EvidenceReview.id` — a random `evr-…` id with no relationship to
    # insertion order — so "the latest review" picked the wrong decision roughly half the time
    # whenever two decisions landed in the same tick (F59). Same shape as `Checkpoint.sequence`,
    # `TaskTransition.sequence` and `InboundQueueEntry`/`Conversation.sequence`, for the identical
    # reason.
    sequence: Mapped[int] = mapped_column(Integer, autoincrement=True)
    id: Mapped[str] = mapped_column(String(64), nullable=False)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    evidence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("requirement_evidence.id"), nullable=False
    )
    decision: Mapped[str] = mapped_column(String(16), nullable=False)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    # A reviewer's own reproduction on an acceptance (`evidence-review-sends-work-back-only-for-
    # what-is-wrong-with-it`, FR-1, FR-3): what it ran, the tail of what that printed, and the commit
    # it ran on, which the evidence's footprint was re-anchored to from `anchored_from_commit`. Its
    # corrections of the piece's summary and covers sit beside the author's, which the evidence row
    # keeps as recorded. Null on every review that carried none.
    reproduction_command: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reproduction_output: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    reproduction_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    anchored_from_commit: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    corrected_summary: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    corrected_covers: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)

    __table_args__ = (
        PrimaryKeyConstraint("sequence", name="pk_evidence_reviews"),
        UniqueConstraint("id", name="uq_evidence_reviews_id"),
        CheckConstraint(
            "decision IN ('" + "', '".join(EVIDENCE_REVIEW_DECISIONS) + "')",
            name="ck_evidence_reviews_decision",
        ),
        CheckConstraint(
            "actor_kind IN ('" + "', '".join(SPEC_EVENT_ACTORS) + "')",
            name="ck_evidence_reviews_actor_kind",
        ),
        Index("ix_evidence_reviews_evidence", "evidence_id", "created_at"),
    )


class EvidenceFootprint(Base):
    """What the implementation looked like when evidence was produced.

    Two shapes, both first-class. In a git repository: the commit, and the blob ids of the changed
    paths. Without one: the changed paths and a content hash of each. A git-only first cut would
    leave every non-repository project permanently unverifiable, and those are a supported case.

    `reachable_from_main` is what stops `verified` describing code that never ships. Approved work in
    this product currently stays on a per-agent branch that nothing merges, so a footprint routinely
    names a commit the product does not contain.
    """

    __tablename__ = "evidence_footprints"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    evidence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("requirement_evidence.id"), nullable=False
    )
    # "git" or "paths".
    kind: Mapped[str] = mapped_column(String(16), nullable=False)
    commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # {path: blob id or content hash}. The fingerprint a later change is compared against.
    entries: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Whether this footprint is reachable from the project's main line of work, as last observed.
    # Null means not yet determined — distinct from False, which is an answer.
    reachable_from_main: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    # The producing run's `Run.outside_workspace_writes` as it stood when this footprint was taken,
    # with the same two readings — NULL for *not observed*, `[]` for *observed, nothing escaped*.
    #
    # Copied onto the row rather than joined at read time so that a capture and a later re-stamp
    # cannot come to disagree about what one footprint means. It is passed explicitly into
    # `_apply_footprint` rather than carried on `Footprint`, which `capture_footprint` builds from
    # git alone: this is database state on `Run`, and a git-derived value that had to carry it would
    # leave `restamp_run_footprints` fabricating it (design D11).
    #
    # A non-empty value is what makes the rest of this row honest. `commit_sha` and `entries` still
    # describe the tree the run was given, and that tree is missing whatever this lists. The
    # footprint is deliberately not moved to another tree and the evidence is deliberately not
    # refused (design D7); the exception is recorded where the recorder can still see it.
    outside_workspace_writes: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Where `entries` came from (`drift-watches-the-files-its-evidence-is-about`): `["locator"]`,
    # `["commit"]`, `["branch"]` or `["merge"]` (a backfilled row), or `[]` -- watches nothing.
    # NULL is a row recorded before footprints recorded this: its `entries` are a whole tree, it is
    # not scanned, and Scan for drift rebuilds it where its merge into the main line can be found.
    watched_from: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Whether the recorder named the commit this footprint is at (an operator's `commit` or a
    # locator that is one) rather than the footprint taking the checkout's HEAD. NULL is a row from
    # before this was recorded: unknown, and read as it always was. The diff route needs it: a
    # HEAD already on the main line is no work of its own (F761).
    commit_named: Mapped[Optional[bool]] = mapped_column(Boolean, nullable=True)
    observed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        UniqueConstraint("evidence_id", name="uq_evidence_footprints_evidence"),
        Index("ix_evidence_footprints_project", "project_id"),
    )


class RequirementDrift(Base):
    """The implementation moved and the requirement did not — as a question, never an edit.

    That an implementation changed is observable. That a requirement *should* change is a judgement,
    and a system inferring it would rewrite an approved specification on the strength of a file diff.
    So this is raised, shown, and resolved by a person.
    """

    __tablename__ = "requirement_drift"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    requirement_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("spec_requirements.id"), nullable=False
    )
    evidence_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("requirement_evidence.id"), nullable=False
    )
    state: Mapped[str] = mapped_column(
        String(16), default="candidate", server_default="candidate", nullable=False
    )
    # The fingerprint the evidence was produced against, and what was found later.
    baseline: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    observed: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # The requirement digest at the moment this was raised, so a rewording supersedes it rather than
    # leaving a candidate about a question that has moved on.
    digest: Mapped[str] = mapped_column(String(64), nullable=False, default="")
    resolution: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    resolved_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)
    resolved_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # The digest and fingerprint current when it was resolved, so the same change does not re-fire.
    resolved_digest: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    resolved_fingerprint: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "state IN ('" + "', '".join(DRIFT_STATES) + "')",
            name="ck_requirement_drift_state",
        ),
        Index("ix_requirement_drift_requirement", "requirement_id", "state"),
        Index("ix_requirement_drift_project_state", "project_id", "state"),
    )


#: What an integration attempt did. `skipped` is a first-class outcome, not a failure: a project
#: that has not chosen a main branch, or an operator mid-edit, is a reason not to merge rather than
#: something going wrong.
INTEGRATION_OUTCOMES = ("merged", "skipped", "failed")

CHECK_RUN_STATES = ("running", "passed", "failed", "error", "interrupted", "superseded")

#: How the merge was performed. Only one mechanism exists today; the column exists so that a later
#: mode integrating by a different route is distinguishable in the history rather than conflated
#: with this one after the fact.
INTEGRATION_MECHANISMS = ("local",)


class TaskIntegration(Base):
    """What approving a task did to the repository.

    Append-only, with no update path and no delete path. This is the account of a write the system
    performed on the operator's own history; the thing that wrote it does not get to edit the record
    of what it wrote.

    A row exists for every approval that reached the integration step, including the ones that
    merged nothing. "Nothing happened, and here is why" is the answer an operator needs when work
    they approved is not where they expected it.
    """

    __tablename__ = "task_integrations"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    # The commit that was merged, and the branch it came from. Null where nothing was merged.
    commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    source_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    # The project's configured main branch at the time. Null where none was configured, which is
    # itself one of the reasons a merge is skipped.
    target_branch: Mapped[Optional[str]] = mapped_column(String(255), nullable=True)
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # Why it did not merge, in words an operator can act on. Empty for a successful merge.
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # Comma-separated commit shas that landed alongside `commit_sha` because `git merge --no-ff`
    # brings in a commit's entire ancestry, not its diff alone (F58). Empty when nothing rode along,
    # or for an outcome that never merged. Not the fix — the fix is an unmade design choice between
    # three shapes — just the truth about what a merge actually wrote, told rather than assumed.
    rode_along_commits: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # The merge commit this integration made (HEAD after `git merge --no-ff`), for a `merged`
    # outcome only (migration 0154). The main watch recognises the Hub's own moves of main by it,
    # never by author or message (`main_watch`, D4).
    merged_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    mechanism: Mapped[str] = mapped_column(String(16), nullable=False, default="local")
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False)
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    # The landing batch that merged it, where one did (`approved-work-merges-in-batches`, 0155), and
    # the override it landed under where its batch's checks failed only as main does (slice M's
    # rule at batch level). Both null for every merge made before batches, and without checks.
    batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        CheckConstraint(
            "outcome IN ('" + "', '".join(INTEGRATION_OUTCOMES) + "')",
            name="ck_task_integrations_outcome",
        ),
        Index("ix_task_integrations_task", "task_id", "created_at"),
        Index("ix_task_integrations_project", "project_id", "created_at"),
    )


class MainSyncState(Base):
    """Where the project's local main stands against its remote's main, as the last sync left it
    (`local-and-github-main-stay-in-sync`, D8, migration 0199): one row per project, written by
    every sync (the timer, the pre-task sync, a landing, Sync now) and read by every surface.

    `state` is one of `main_sync.STATES`; `local_only` and `remote_only` count the commits each side
    holds that the other lacks; `conflicting_files` names the files a split's merge conflicts on.
    """

    __tablename__ = "main_sync_state"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    remote: Mapped[str] = mapped_column(String(255), nullable=False)
    local_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    remote_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    local_only: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    remote_only: Mapped[int] = mapped_column(Integer, nullable=False, default=0)
    state: Mapped[str] = mapped_column(String(32), nullable=False)
    reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    conflicting_files: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    last_synced_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)


class MainNotice(Base):
    """Main moved outside the Hub's own integration (`amendments-main-watch-and-the-next-slice`,
    migration 0154).

    One open notice per project gathers every raised move until the operator marks it seen
    (`seen_at`): `old_tip` is the tip last accounted for when it opened, `new_tip` the latest one
    raised into it, and `commits` lists each commit raised (`{"sha", "subject", "author"}`, newest
    first per move). `rewrite` is set once any gathered move rewrote history (the old tip no longer
    an ancestor). Nothing is blocked or reverted because of a notice.
    """

    __tablename__ = "main_notices"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    branch: Mapped[str] = mapped_column(String(255), nullable=False)
    old_tip: Mapped[str] = mapped_column(String(64), nullable=False)
    new_tip: Mapped[str] = mapped_column(String(64), nullable=False)
    commits: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    rewrite: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    seen_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    seen_by: Mapped[Optional[str]] = mapped_column(String(128), nullable=True)

    __table_args__ = (Index("ix_main_notices_project", "project_id", "seen_at"),)


class TaskCheckRun(Base):
    """One run of a project's checks on the work a task's approval would merge.

    A new run is a new row, and a row is written only while it is `running` (its results and
    final state); after that it never changes, so the history of what was checked, on which main
    tip, is the audit trail (`approval-runs-the-projects-checks` D3). A row
    is *current* for the gate when `main_sha` is main's tip now and `target_shas` equals the task's
    merge targets now; anything else is stale.
    """

    __tablename__ = "task_check_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    main_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    # The merge targets, in `merge_targets` order, that were applied on top of `main_sha`.
    target_shas: Mapped[Any] = mapped_column(JSON, nullable=False)
    # The unreferenced commit whose tree the checks ran on. Null when it could not be built.
    merged_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False)
    # One entry per check run so far: `{"name", "exit_code", "duration_seconds", "timed_out",
    # "output_tail"}`, the tail scrubbed of the Hub's secrets before it is stored.
    results: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    # Why the run could not run its checks (state `error`), in words an operator can act on.
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    # What ended a run that did not judge the work (`project_checks.ENDED_BY_*`: a merge conflict,
    # a Hub fault, a check out of time with no failing test named), null for a verdict (0162).
    ended_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    # When the run got a check slot (`project_checks._semaphore`): `started_at` is when it was
    # queued, so the slot wait is this less that, and its checks ran from this to `ended_at`. Null
    # for a run that never got one -- ended or superseded while waiting, or with only fast checks --
    # and for every row written before 0164 (`the-build-card-shows-where-check-time-went` FR-1).
    slot_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        CheckConstraint(
            "state IN ('" + "', '".join(CHECK_RUN_STATES) + "')",
            name="ck_task_check_runs_state",
        ),
        Index("ix_task_check_runs_task", "task_id", "started_at"),
    )


class Build(Base):
    """One build of an approved document: how it is built, by whom, within what
    (`a-build-has-a-driver-a-level-and-its-people`, migration 0152).

    The operator's choice when they press Build, recorded so it can be read back, and so the flow,
    the lead and the mover decision can ask it. One *running* build per document (the partial index
    below, the precedent `ux_loops_spec_document_live`); a stopped or finished one stays as the
    record of how the document was built.

    `driver` is who hands out the work: `flow` (the Hub's flow, `loop_id`), `lead` (a lead agent
    briefed by `loop_id`'s firing) or `hand` (nobody; no loop). `level` is the gate level its tasks
    are governed at (`builds.LEVELS`). Empty `builders` mean the default builder in `people`, else
    any free agent (F1092); empty `reviewers` mean any free agent, as before.
    """

    __tablename__ = "builds"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    # Not a ForeignKey, for the SQLite column-drop reason `Task.spec_document_id` gives.
    document_id: Mapped[str] = mapped_column(String(64), nullable=False, index=True)
    state: Mapped[str] = mapped_column(String(16), default="running", nullable=False)
    driver: Mapped[str] = mapped_column(String(16), nullable=False)
    level: Mapped[str] = mapped_column(String(16), nullable=False)
    builders: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    reviewers: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    lead: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # API-equivalent US dollars, in micros (the unit `turn_usage` records). Null: no cap.
    budget_cap_usd_micros: Mapped[Optional[int]] = mapped_column(BigInteger, nullable=True)
    window_start: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    window_end: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    landing: Mapped[str] = mapped_column(String(16), default="main", nullable=False)
    # The people the operator chose (migration 0156): `{"builder", "checker", "tasks": {key:
    # {"builder", "checker"}}}`. Null on a build recorded before it.
    people: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Each time a follow-up reopened this build once it had finished (migration 0159), oldest first:
    # `{"at", "finished_at", "finished_ago", "tasks": [{"id", "display_id", "title", "filer"}],
    # "dismissed_at", "cleared_at"}`. The last is the Overview's warning until dismissed or ended.
    reopenings: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # The operator dismissed this build from the sidebar (migration 0190): `{"at", "fingerprint"}`,
    # the needs it was dismissed against (`build_needs.fingerprint`). It stays dismissed only while
    # its needs are those. Null when never dismissed.
    attention_dismissed: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    loop_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    # A build landing as a pull request (`a-build-lands-as-one-pull-request`, migration 0168): its
    # PR on GitHub once one is opened, the state the Hub last read (`draft`, `ready`, `merged`,
    # `closed`), when it last asked GitHub, the commit it last pushed to the build branch (a
    # single-commit push replaces only that, FR-7) and GitHub's error from a failed push or ask.
    # All null on a build landing on main or nowhere.
    pr_number: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    pr_url: Mapped[Optional[str]] = mapped_column(String(512), nullable=True)
    pr_state: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    pr_last_asked_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    pr_pushed_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    pr_error: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    # The PR's CI as the Hub last read it on the head commit (`the-pr-s-ci-is-the-full-check`,
    # migration 0170): `{state, head_sha, checks, main_sha, last_asked_at, error}`, `state` one of
    # `pending`, `passed`, `failed`, `failing_on_main`, `not_finished`; and when the head it reads
    # was pushed, which the cutoff on asking is counted from (FR-5). Null until a push with the
    # project's CI setting on.
    pr_ci: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    pr_ci_pushed_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # The lead's build conversation, where its briefs are queued (driver `lead`).
    lead_conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    stop_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    stopped_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        Index("ix_builds_project", "project_id", "created_at"),
        Index(
            "ux_builds_document_running",
            "document_id",
            unique=True,
            sqlite_where=text("state = 'running'"),
            postgresql_where=text("state = 'running'"),
        ),
    )


class TaskLanding(Base):
    """One approved task's work on its way to the main branch (`approved-work-merges-in-batches`,
    migration 0155).

    Approval records the verdict and queues this row with the merge targets frozen at that moment
    (`targets`, `task_integration.Target` fields); retrying an integration, landing a mend
    resolution and accepting evidence afterwards queue one too. `landing_queue` is the one writer
    that moves main: without checks it lands the row right after the commit that queued it; with
    checks it lands it in a batch (`LandingBatch`) after one check run. A new attempt is a new row,
    so the rows are the record of every landing a task had.

    `state`: `queued`, `checking` (in a batch being checked), `landing` (main is being moved for
    it), `held` (waits on a prerequisite named by `waits_on`, or its batch waits for the operator),
    `landed`, `not_landed` (the merge was skipped or failed: `reason`, and the integration record),
    or `sent_back` (its batch's checks or a conflict sent the task back: `reason`).
    """

    __tablename__ = "task_landings"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), ForeignKey("tasks.id"), nullable=False)
    # Not a ForeignKey, for the SQLite column-drop reason `Task.spec_document_id` gives.
    batch_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="queued")
    # What queued it: `approval`, `retry`, `resolution` or `evidence`.
    kind: Mapped[str] = mapped_column(String(16), nullable=False, default="approval")
    # The frozen merge targets, `[{"commit_sha", "branch", "evidence_id", "requirement_id",
    # "task_id"}]`; null where approval could not resolve them (no main branch, no repository), so
    # the landing resolves them itself and records why nothing merged.
    targets: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    # Queue order: when it was queued, kept when a batch puts the row back, so it keeps its place.
    order_key: Mapped[float] = mapped_column(Float, nullable=False)
    # The operator approved over a failed per-task check: lands alone, ahead of the queue, unchecked.
    unchecked: Mapped[bool] = mapped_column(Boolean, nullable=False, default=False)
    override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    override_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    actor_kind: Mapped[str] = mapped_column(String(16), nullable=False, default="operator")
    actor: Mapped[str] = mapped_column(String(128), nullable=False, default="")
    waits_on: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    reason: Mapped[str] = mapped_column(Text, nullable=False, default="")
    landed_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # A PR build's push with the CI setting on: CI's result on the commit it pushed, as
    # `Build.pr_ci` reads it, or `superseded` once a later push replaced that head (migration 0170).
    ci: Mapped[Optional[Any]] = mapped_column(JSON, nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (
        Index("ix_task_landings_project_state", "project_id", "state", "order_key"),
        Index("ix_task_landings_task", "task_id", "created_at"),
    )


class LandingBatch(Base):
    """One batch of queued landings, checked once and landed together (migration 0155).

    Built on main's tip `base_sha`: each task's targets merged in queue order with plumbing, each
    task's last merge commit a prefix (`prefixes`, one per task in `task_ids`). The checks run once
    on the last prefix (`merged_sha`), and main is fast-forwarded to exactly that commit. A failure
    of the batch's own is narrowed over the prefixes (`narrowing`); failures main shares follow the
    automatic override (`override_reason`, `override_by`) or wait for the operator (`held`).

    `state`: `checking`, `held`, `landing` (main is being moved), `landed`, `failed` (a task was
    sent back and the rest queued again), `superseded` (main moved under it), or `interrupted` (the
    Hub stopped while it was checked; its tasks are queued again).
    """

    __tablename__ = "landing_batches"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    base_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="checking")
    task_ids: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    prefixes: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    merged_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # The check run recorded for the batch (a `TaskCheckRun` on its first task), where one ran.
    check_run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    results: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    narrowing: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    override_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    override_by: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    # The batch's landing record (`landing-time-and-test-flakiness-are-measured`, FR-7, migration
    # 0181). Null on a batch from before it: not recorded, never zero.
    #: When the earliest of its tasks became ready to land (that landing's `created_at`).
    ready_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    #: When its checks first held a check slot; its wait is `slot_at - ready_at`.
    slot_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    #: When its last check run ended; its check time is `checks_ended_at - slot_at`.
    checks_ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    #: How many check runs it made: first runs, confirmation re-runs, probes and re-runs together.
    check_runs: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)

    __table_args__ = (Index("ix_landing_batches_project", "project_id", "created_at"),)


class KnownFailingTest(Base):
    """One entry on a project's known-failing list (`failures-already-known-are-on-a-list-not-re-
    argued`, FR-1, migration 0165).

    `check_name` is the check's name; `test` the test's id from that check's report, or `""` for the
    whole check (a check that names no failing test). `kind` is `fails on main` or `flaky`
    (`project_checks.FAILS_ON_MAIN`, `FLAKY`). `added_by_run` is the run that added it: a
    `TaskCheckRun` id, or a `MainCheckRun` id for a run on main's tree. `fix_task_id` is its owner
    fix task. `passes` counts the consecutive runs that ran the test and passed it, and
    `counted_runs` names them, so a run read twice counts once (FR-4). An entry that
    comes off the list is deleted; its fix task keeps a note naming the main commit (FR-14).
    """

    __tablename__ = "known_failing_tests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    check_name: Mapped[str] = mapped_column(String(255), nullable=False)
    test: Mapped[str] = mapped_column(String(1024), nullable=False, default="")
    kind: Mapped[str] = mapped_column(String(32), nullable=False)
    first_seen: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    last_seen: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    added_by_run: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    # Not a ForeignKey, for the SQLite column-drop reason `Task.spec_document_id` gives.
    fix_task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    passes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # The runs `passes` counted since it last started again: at most `FLAKY_PASSES_TO_CLEAR`.
    counted_runs: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)

    __table_args__ = (
        Index("uq_known_failing_tests_test", "project_id", "check_name", "test", unique=True),
    )


class UnlistedTestFailure(Base):
    """The last task whose confirmation re-run failed a test that is not on the list (FR-13,
    migration 0165): when a *different* task fails it next, with no pass of it in between, the Hub
    runs that test alone on main's tree once. Deleted when the test passes in a run or is listed."""

    __tablename__ = "unlisted_test_failures"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    check_name: Mapped[str] = mapped_column(String(255), nullable=False)
    test: Mapped[str] = mapped_column(String(1024), nullable=False)
    task_id: Mapped[str] = mapped_column(String(64), nullable=False)
    run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("uq_unlisted_test_failures_test", "project_id", "check_name", "test", unique=True),
    )


class QuarantinedTest(Base):
    """A test quarantined for its check (`the-slow-checks-run-once-per-landing-not-once-per-task-
    and-flaky-tests-are-quarantined`, FR-1, FR-7, migration 0182): its failure counts against no
    gate and is not re-run to confirm (`quarantine`).

    `flake_rate` and `flips` are its rate and the flips in its rate's window when it entered;
    `entered_at` when; `entered_by_run` the check run whose flip admitted it. `passes` counts the
    consecutive runs that ran it and passed it since it entered, a failure setting it to 0; reaching
    the project's `quarantine_exit_passes` releases it, and the row is deleted. `fix_task_id` is its
    fix task, which stays open when it leaves (FR-10).
    """

    __tablename__ = "quarantined_tests"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    check_name: Mapped[str] = mapped_column(String(255), nullable=False)
    test_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    flake_rate: Mapped[float] = mapped_column(Float, nullable=False)
    flips: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    entered_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    entered_by_run: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    passes: Mapped[int] = mapped_column(Integer, nullable=False, default=0, server_default="0")
    # Not a ForeignKey, for the SQLite column-drop reason `Task.spec_document_id` gives.
    fix_task_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)

    __table_args__ = (
        Index("uq_quarantined_tests_test", "project_id", "check_name", "test_id", unique=True),
    )


class NeverQuarantineMark(Base):
    """The operator's mark that a check's test is never to be quarantined (FR-8, migration 0182):
    it does not enter quarantine, and setting the mark takes it out at once."""

    __tablename__ = "never_quarantine_marks"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    check_name: Mapped[str] = mapped_column(String(255), nullable=False)
    test_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    marked_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("uq_never_quarantine_marks_test", "project_id", "check_name", "test_id", unique=True),
    )


class MainCheckRun(Base):
    """A run of checks on main's tree that no task asked for (FR-3, FR-13, migration 0165).

    `reason` `outside_commit`: the full run made once on a main commit the Hub did not land.
    `single_test`: one test re-run alone after it failed for two tasks in a row (`tests` names it).
    `results` as `TaskCheckRun.results`; `state` `running`, `passed`, `failed` or `error`."""

    __tablename__ = "main_check_runs"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    main_sha: Mapped[str] = mapped_column(String(64), nullable=False)
    reason: Mapped[str] = mapped_column(String(32), nullable=False)
    tests: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    state: Mapped[str] = mapped_column(String(16), nullable=False, default="running")
    results: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    error: Mapped[str] = mapped_column(Text, nullable=False, default="")
    started_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    ended_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (Index("ix_main_check_runs_project", "project_id", "main_sha", "reason"),)


class SetupDismissal(Base):
    """A set-up item the operator dismissed for a project (`a-project-says-what-it-still-needs`,
    FR-3, migration 0175).

    Only the repository item can be dismissed (`project_setup.DISMISSABLE`); the route refuses any
    other. A project with no row has nothing dismissed, which is how every project created before
    this table reads. Showing the item again deletes the row.
    """

    __tablename__ = "setup_dismissals"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    item: Mapped[str] = mapped_column(String(32), nullable=False)
    dismissed_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (PrimaryKeyConstraint("project_id", "item", name="pk_setup_dismissals"),)


class Dashboard(Base):
    """A dashboard an agent saved for a project (`ask-any-agent-for-a-dashboard-and-get-one-that-
    stays`, FR-9, migration 0177).

    Its panels are stored, never their results: opening it runs each panel's query
    (`dashboard_query.run_query`). Scoped by `project_id`, so deleting the project sweeps it with
    no code of its own (FR-13).
    """

    __tablename__ = "dashboards"

    #: `dash-` and 12 hex characters.
    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    #: Unique within the project.
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    #: The question the dashboard answers.
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    #: `[{"id": "pnl-…", "title", "query", "kind"}]`; kind is number, table, bar, stacked_bar or line.
    panels: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    #: The agent that saved it, from its run credential, or `operator`.
    author: Mapped[str] = mapped_column(String(32), nullable=False)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    updated_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    #: Up by one on every edit, whole replace and undo (`change-a-dashboard-by-asking`, FR-5,
    #: migration 0178); a write naming an older one is refused as stale.
    version: Mapped[int] = mapped_column(Integer, default=1, server_default="1", nullable=False)
    #: Who last edited it, from the run credential, or `operator`; null until first edited.
    edited_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    edited_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)

    __table_args__ = (UniqueConstraint("project_id", "name", name="uq_dashboards_project_name"),)


class DashboardVersion(Base):
    """The one earlier version of a dashboard the Hub keeps, so one undo restores it
    (`change-a-dashboard-by-asking`, FR-6, migration 0178).

    Every edit, whole replace and undo overwrites it with what that write replaced. Deleting the
    dashboard deletes it explicitly; `project_id` lets the project sweep reach it (FR-9).
    """

    __tablename__ = "dashboard_versions"

    dashboard_id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    version: Mapped[int] = mapped_column(Integer, nullable=False)
    name: Mapped[str] = mapped_column(String(200), nullable=False)
    description: Mapped[str] = mapped_column(Text, nullable=False, default="")
    panels: Mapped[Any] = mapped_column(JSON, nullable=False, default=list)
    edited_by: Mapped[Optional[str]] = mapped_column(String(32), nullable=True)
    edited_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class CheckTestOutcome(Base):
    """One test's outcome in one check run (`landing-time-and-test-flakiness-are-measured`, FR-5,
    migration 0180): every test a check run's report names, passed, failed or skipped, is a row.

    `check_name` and `test_id` identify the test: the id exactly as the report gives it
    (`classname::name`). `file` is the file the report names for it, or `""` where it names none
    (pytest's xunit2). `outcome` is `passed`, `failed`, `skipped`, or `flipped` -- it failed and then passed
    on the confirmation re-run of the same tree in the same check run. `check_run_id` is a
    `TaskCheckRun` id, or a `MainCheckRun` id for a run on main's tree; `phase` is `review`,
    `landing` or `main`; `commit_sha` the commit the checks ran on. History starts at deployment:
    nothing is rebuilt from older runs. `check_history.flake_rates` reads it.
    """

    __test__ = False  # not a pytest test class, whatever its name

    __tablename__ = "test_history"

    id: Mapped[int] = mapped_column(Integer, primary_key=True, autoincrement=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    check_name: Mapped[str] = mapped_column(String(255), nullable=False)
    test_id: Mapped[str] = mapped_column(String(1024), nullable=False)
    # The file the report names for the test, `""` where it names none (pytest's xunit2).
    file: Mapped[str] = mapped_column(String(1024), nullable=False, default="", server_default="")
    # `passed`, `failed`, `skipped`, or `flipped` (failed, then passed on the re-run of the same
    # tree).
    outcome: Mapped[str] = mapped_column(String(16), nullable=False)
    # The check run: a `task_check_runs` id, or a `main_check_runs` id for a run on main's tree.
    check_run_id: Mapped[str] = mapped_column(String(64), nullable=False)
    # `review` (a task's pre-review run), `landing` (a landing batch's) or `main` (main's tree).
    phase: Mapped[str] = mapped_column(String(16), nullable=False)
    # The commit the checks ran on.
    commit_sha: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    recorded_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (
        Index("ix_test_history_test", "project_id", "check_name", "test_id", "id"),
        Index("ix_test_history_run", "check_run_id"),
        # Migration 0197 (`history-stays-bounded`, D4): the retention pass and its preview find a
        # project's results older than the window without scanning the table.
        Index("ix_test_history_project_recorded", "project_id", "recorded_at"),
    )


class HistoryPolicy(Base):
    """A project's retention policy for one kind of history (`history-stays-bounded`, D1, migration
    0197). No row, or a NULL field, means the kind's default in `history_retention.DEFAULTS`
    (D2). The `measured_*` figures and `archive_state` are written by the maintenance pass, and the
    settings route reads them as they are (FR-12)."""

    __tablename__ = "history_policies"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    # `traces`, `test_results`, `agent_output` or `event_log`.
    kind: Mapped[str] = mapped_column(String(32), primary_key=True)
    window_days: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    # `delete` or `archive`.
    action: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    # `active`, `stopped` or `unused`; NULL until a pass has archived or failed to.
    archive_state: Mapped[Optional[str]] = mapped_column(String(16), nullable=True)
    archive_stopped_reason: Mapped[Optional[str]] = mapped_column(Text, nullable=True)
    measured_rows: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    measured_bytes: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)
    oldest_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    measured_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    updated_at: Mapped[datetime] = mapped_column(
        UTCDateTime(), default=_now, onupdate=_now, nullable=False
    )


class HubSettings(Base):
    """The Hub's own settings, one row (`id` 1), not a project's (migration 0180). No row, or a
    NULL column: the Hub's default.

    `check_concurrency` is how many check runs the Hub runs at once
    (`landing-time-and-test-flakiness-are-measured`, FR-10); NULL means
    `project_checks.DEFAULT_CHECK_CONCURRENCY`.
    """

    __tablename__ = "hub_settings"

    id: Mapped[int] = mapped_column(Integer, primary_key=True)
    check_concurrency: Mapped[Optional[int]] = mapped_column(Integer, nullable=True)


class OverviewVisit(Base):
    """When the operator last opened a project's Overview (`overview-at-a-glance-with-dashboard-
    and-briefing-tabs`, FR-9, D2, migration 0191). One row per project, written only by
    `POST /overview/visit` (algorithm 'record-visit'): a visit within 30 minutes of `last_visit_at`
    moves only that; a later one first moves it into `previous_visit_at`, which the Briefing's
    'since you last looked' counts from. No row: the Overview was never opened.
    """

    __tablename__ = "overview_visits"

    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), primary_key=True)
    last_visit_at: Mapped[datetime] = mapped_column(UTCDateTime(), nullable=False)
    previous_visit_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)


class OverviewNote(Base):
    """A note the overview-note manager job wrote for the Briefing (FR-11, D5, migration 0191).

    Kept, not overwritten: the latest is shown, and a failed or refused firing writes no row, so the
    previous note stays. `cites` is `[{type, id, label}]`, each resolved to a task, build, profile or
    question of the project when it was written. `firing_event_id` is the `manager_job_fired` event
    that wrote it.
    """

    __tablename__ = "overview_notes"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(
        String(64), ForeignKey("projects.id"), nullable=False, index=True
    )
    written_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)
    trigger: Mapped[str] = mapped_column(String(16), nullable=False)
    text: Mapped[str] = mapped_column(Text, nullable=False)
    cites: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    firing_event_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)


class SettingsProposal(Base):
    """A change to the operator's settings an agent (or Hub code) proposes and only the operator
    applies (`agents-propose-settings-changes-the-operator-edits-and-applies`, D1, migration 0207).

    `entries` is `[{setting, value_at_proposal, proposed_value, purpose}]`, each `setting` a dotted
    address `settings_registry` resolves. `source` is `agent` (the propose tool; `from_agent`,
    `run_id` and `conversation_id` say who and where) or `manager` (Hub code; all three null).
    `status` is `open`, `applied` or `discarded`; `applied_entries` is what Apply saved,
    `[{setting, value}]`, and `decided_by`/`decided_at` who decided and when.
    """

    __tablename__ = "settings_proposals"

    id: Mapped[str] = mapped_column(String(64), primary_key=True)
    project_id: Mapped[str] = mapped_column(String(64), ForeignKey("projects.id"), nullable=False)
    source: Mapped[str] = mapped_column(String(16), nullable=False)
    from_agent: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    run_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    conversation_id: Mapped[Optional[str]] = mapped_column(String(64), nullable=True, index=True)
    summary: Mapped[str] = mapped_column(Text, default="", nullable=False)
    entries: Mapped[list] = mapped_column(JSON, default=list, nullable=False)
    status: Mapped[str] = mapped_column(String(16), default="open", nullable=False)
    applied_entries: Mapped[Optional[list]] = mapped_column(JSON, nullable=True)
    decided_by: Mapped[Optional[str]] = mapped_column(String(64), nullable=True)
    decided_at: Mapped[Optional[datetime]] = mapped_column(UTCDateTime(), nullable=True)
    created_at: Mapped[datetime] = mapped_column(UTCDateTime(), default=_now, nullable=False)

    __table_args__ = (Index("ix_settings_proposals_project_status", "project_id", "status"),)
