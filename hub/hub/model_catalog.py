"""The model catalog: what each spawnable provider offers, and how to reach it.

One descriptor per provider (`CATALOG`, keyed by `db.models.RUNNER_CLIS` / `runner_commands`'s
directly-spawnable providers). A provider declares its models — each with the context window it
actually has, never a substitute — and its runtime controls, each declaring its own permitted
values and how it is applied to that provider's command line (`ApplySpec`). Adding a control is a
catalog edit; `render_control_args` renders any `ApplySpec` into argv without knowing what the
control means, which is the whole extensibility claim (design.md).

Model IDs and context windows below are live-verified, not authored from memory:

- Claude: `claude --help` documents `--model`'s accepted full names and aliases; `--effort`'s
  five values (`low, medium, high, xhigh, max`) come directly from that same `--help` output.
  Every context window below was live-verified from Claude's own
  `result.modelUsage.<model>.contextWindow` (see `runner_parsing.py`'s docstring), on 2026-08-09:
  Opus 5, Sonnet 5 and Fable 5 at 1,000,000, Haiku 4.5 at 200,000. Re-verified 2026-09-23 (CLI
  2.1.280): the `opus` alias now resolves to `claude-opus-5-5` and `fable` to `claude-fable-5-1`,
  both 1,000,000, and `claude-opus-5`/`claude-fable-5` still resolve by full name.

  *(This paragraph previously said Opus 5 and Fable 5 declared `context_window=None` because no
  window had been verified for them, while the code declared 1,000,000 for both. The measurement
  above settles it in the code's favour; the prose was stale, and a docstring claiming this
  catalog's central rule is being followed where it visibly was not is worse than no docstring.)*

  **One model, one window — do not add a per-model window choice.** `--model` tolerates a `[1m]`
  suffix, and it is tempting to read that as a selectable second window. It is not. Every model in
  the current line has exactly one context window: Opus 5, Sonnet 5 and Fable 5 are natively
  1,000,000, so the suffix asks them for what they already have and changes nothing; Haiku 4.5 is
  200,000 and has no long-context form at all, so `claude-haiku-4-5-20251001[1m]` fails.

  That Haiku failure is worth naming, because its wording misleads: it comes back as *"The long
  context beta is not yet available for this subscription"*, which reads like an entitlement gate
  in front of a real 1M Haiku. There is no 1M Haiku. A window-variant mechanism was built on that
  misreading and reverted; if the suffix tempts you again, check the model's published context
  window before declaring anything.
- Codex: read at runtime from `$CODEX_HOME/models_cache.json`, else `~/.codex/models_cache.json`
  — the CLI's own server-synced catalog (has a `fetched_at` timestamp, an `etag` and a
  `client_version`), the same resolution `read_codex_rollout_accounting` uses
  (`runner_parsing.py:677`) — not from the CLI's `--help` text, which lists no models. Only
  entries with `"visibility": "list"` are offered (`codex-auto-review`, visibility `"hide"`, is an
  internal review model, not one an operator selects), in the cache's `priority` order, taking each
  entry's own `display_name` and `context_window`. The first becomes the default: the Hub follows
  whatever the CLI it will actually spawn was told, not a value chosen here. See
  `the-codex-models-offered-are-the-ones-its-cli-lists` (F267, F174: two GPT-6 models were declared
  here from a changelog alone, for a CLI version this machine never ran, and drifted from what the
  installed CLI was actually offered).

  **The list below is the fallback**, used when the cache is absent, unreadable, malformed, or
  lists no model — a machine with no Codex CLI, CI, or a Docker Hub whose container has no Codex
  home. `scripts/check_model_catalog.py` compares it against a real cache and reports when it has
  drifted from what *some* installed CLI was offered; a report no longer means the Hub offers the
  wrong list, only that the fallback would, on a machine with no cache to prefer instead.

  The effort control's values are the INTERSECTION of every listed model's
  `supported_reasoning_levels` (`low, medium, high, xhigh`) — not the union. The cache shows
  `"minimal"` is not declared by any current model and `"ultra"` only by one of four
  (2026-09-23); a shared provider-level control offering either would let the Hub accept a value that a specific model
  would actually reject or (per the CLI's own asymmetric validation — see proposal.md) silently
  discard, which is exactly the failure mode this catalog exists to prevent. Precise per-model
  control values would be the more accurate fix but requires extending the schema to scope a
  control's values by model, not just by provider — flagged as a follow-up, not done here.
- OpenCode (`opencode-is-a-fourth-runner`, Contract): read at runtime from OpenCode's own cache of
  the models.dev catalogue, `$XDG_CACHE_HOME/opencode/models.json`, else
  `~/.cache/opencode/models.json` (the same file on Windows; probed 2026-12-03, v2.4.4; v2.5.1 no
  longer writes it, 2026-12-12). Ids are
  `<provider>/<model>`, as `opencode models` prints them. Only the providers a project's OpenCode
  can reach are offered (`opencode_sources`): its free `opencode` provider always, its models
  costing nothing and not deprecated -- exactly the eleven `opencode models` listed with no
  sign-in on 2026-12-12 (v2.5.1) -- and each model's `detail` says where it comes from. OpenCode's effort levels
  differ per model, so each model declares its own (`ModelDescriptor.efforts`, from its
  `reasoning_options`), within the provider control's values, which `validate_overrides` holds
  an effort to. The literal below is the fallback for a machine with no cache.
"""

from __future__ import annotations

import json
import os
from dataclasses import dataclass, field, replace
from pathlib import Path
from typing import Any, Dict, List, Optional, Sequence, Tuple


@dataclass(frozen=True)
class ModelDescriptor:
    id: str
    label: str
    aliases: Tuple[str, ...] = ()
    context_window: Optional[int] = None
    default: bool = False
    # Where the model comes from, for a provider whose models come from several (OpenCode's: its
    # free models, a provider signed in with OpenCode, or one set up through AgentWeave).
    detail: Optional[str] = None
    # The `effort` values this model offers, where they differ per model (OpenCode's); None is
    # every value of the provider's `effort` control.
    efforts: Optional[Tuple[str, ...]] = None


@dataclass(frozen=True)
class CacheReading:
    """A successful read of a provider CLI's own model cache (design D1)."""

    models: Tuple[ModelDescriptor, ...]
    fetched_at: Optional[str]
    client_version: Optional[str]


@dataclass(frozen=True)
class CatalogSource:
    """Where a provider's offered models came from (design D2)."""

    kind: str  # "cli_cache" | "built_in"
    fetched_at: Optional[str] = None
    client_version: Optional[str] = None
    reason: Optional[str] = None


@dataclass(frozen=True)
class ApplySpec:
    """How a control reaches the provider's command line.

    `style="flag"` renders `template.format(value=value)` and splits it into argv tokens
    directly (e.g. "--effort high" -> ["--effort", "high"]). `style="config"` renders the
    same formatted template as one `-c KEY=VALUE` pair (Codex's configuration-override
    syntax; no other provider uses this style today). `style="none"` renders nothing.
    """

    style: str
    template: str = ""


@dataclass(frozen=True)
class ControlValue:
    """One permitted value of an enum control.

    `apply`, when set, replaces the *control's* `ApplySpec` for this value alone. Almost every
    value renders through its control's single template, substituting itself for `{value}`; a
    value needs its own spec only when it does not name itself on the command line. Claude's
    "Workspace only" posture is the case that motivated this: it is a distinct choice to the
    operator but spells itself `--permission-mode manual`, the same mode as "Ask first", and is
    distinguished from it by a second flag that only `_build_claude_command` can decide to emit.
    """

    id: str
    label: str
    apply: Optional[ApplySpec] = None


@dataclass(frozen=True)
class ControlDescriptor:
    id: str
    label: str
    kind: str  # "enum" | "boolean" | "number"
    values: Tuple[ControlValue, ...] = ()
    default: Optional[str] = None
    apply: ApplySpec = field(default_factory=lambda: ApplySpec(style="none"))


@dataclass(frozen=True)
class ProviderDescriptor:
    provider: str
    label: str
    models: Tuple[ModelDescriptor, ...]
    controls: Tuple[ControlDescriptor, ...]

    def model(self, model_id: str) -> Optional[ModelDescriptor]:
        """The descriptor whose `id` or `aliases` contain *model_id* (a declared alias is a model
        choice, not a shorthand the Hub resolves away — see `a-model-alias-is-a-model-choice`)."""
        for m in self.models:
            if m.id == model_id or model_id in m.aliases:
                return m
        return None

    def control(self, control_id: str) -> Optional[ControlDescriptor]:
        for c in self.controls:
            if c.id == control_id:
                return c
        return None


def _enum(*ids: str) -> Tuple[ControlValue, ...]:
    return tuple(ControlValue(id=v, label=v.replace("_", " ").capitalize()) for v in ids)


# The `permission_mode` value naming the Hub as the answerer for a run's permission requests.
# Deliberately not one of Claude's own mode spellings: it selects Claude's `manual` mode *plus*
# `--permission-prompt-tool`, and needs an identity of its own to be distinguishable from a bare
# `manual` in stored overrides and in `_build_claude_command`.
WORKSPACE_PERMISSION_MODE = "workspace"

# The `permission_mode` value meaning "no restraint" — Claude's own spelling, which Codex adopts
# so an operator does not learn two vocabularies for one choice.
#
# It lives here, beside the posture it has to stay ordered against, rather than beside the one
# thing that happened to need it first. It was defined in `api/v1/agents.py`, whose only interest
# in it is reconciling the legacy `config["yolo"]` flag when the *agent default* is set — so the
# Codex transport, which decides a thread's sandbox from the posture, could not see it and fell
# through to the default. That made "Full access" strictly *less* permissive than "Workspace
# only" whenever the posture arrived by any route that does not write `yolo`, which is every
# per-run override the composer sends.
FULL_ACCESS_PERMISSION_MODE = "bypassPermissions"

# The model ids `copilot help config` printed under `model` (build 1.0.125, 2026-12-12; 1.0.98 on
# 2026-10-16, first refreshed from 1.0.94-3 in `the-copilot-catalog-tracks-the-cli`), in its order. The
# newest help, not the build the Hub spawns: the list is the service's, and every model an older build
# offers live is in it (fix-D5, wpc3-c). A model that leaves it keeps working where it is stored (wpc3-b).
_COPILOT_MODEL_IDS: Tuple[str, ...] = (
    "claude-sonnet-5.5",
    "claude-sonnet-5",
    "claude-fable-5.2",
    "claude-fable-5.1",
    "claude-fable-5",
    "claude-opus-5.5",
    "claude-opus-4.8",
    "claude-opus-4.8-fast",
    "claude-sonnet-4.6",
    "claude-haiku-5.5",
    "claude-haiku-4.5",
    "gpt-6.2-sol",
    "gpt-6.2-astra",
    "gpt-6.1-sol",
    "gpt-6.1-terra",
    "gpt-6-sol",
    "gpt-6-luna",
    "gpt-6-astra",
    "gpt-5.6-sol",
    "gpt-5.6-luna",
    "gpt-5.3-codex",
    "mai-code-2",
    "mai-code-2-flash",
    "mai-code-1.1-flash",
    "gemini-4-neon",
    "gemini-4-hydrogen",
    "gemini-4-carbon",
    "gemini-4-argon",
    "gemini-3.8-flash",
    "grok-4.7",
    "grok-4.6",
    "kimi-k3",
    "claude-mythos-5",
    "claude-mythos-5.1",
    "claude-mythos-5.2",
)

_UPPERCASE_WORDS = {"gpt", "mai"}


def _copilot_model_label(model_id: str) -> str:
    """A label derived from the id: `gpt-5.6-sol` -> "GPT 5.6 Sol"."""
    return " ".join(
        word.upper() if word in _UPPERCASE_WORDS else word.capitalize()
        for word in model_id.split("-")
    )


#: OpenCode's effort levels (`opencode-is-a-fourth-runner`, Contract): the values any model's
#: `reasoning_options` effort names, in OpenCode's order, plus `default`, which leaves it to the
#: model. A model's own `efforts` are drawn from these.
OPENCODE_EFFORTS: Tuple[str, ...] = ("minimal", "low", "medium", "high", "xhigh", "max", "default")
OPENCODE_DEFAULT_EFFORT = "default"
#: OpenCode's own provider, whose free models every OpenCode can run without a sign-in.
OPENCODE_FREE_PROVIDER = "opencode"
OPENCODE_FREE_DETAIL = "OpenCode's free models"
#: The model OpenCode itself starts a session on with no sign-in (probed 2026-12-03).
OPENCODE_DEFAULT_MODEL = "opencode/big-pickle"


def _opencode_efforts(levels: Tuple[str, ...]) -> Tuple[str, ...]:
    """A model's own effort values, within `OPENCODE_EFFORTS` and in its order, plus `default`.
    A level OpenCode's contract does not name (`none`) is not offered."""
    return tuple(e for e in OPENCODE_EFFORTS if e in levels or e == OPENCODE_DEFAULT_EFFORT)


# The fallback: the eleven models `opencode models` printed with no sign-in (v2.5.1, 2026-12-12), each
# with the window and effort levels models.dev declared for it that day. v2.5.1 also prints three
# models models.dev marks deprecated (flint-40b, seaglass-alpha, tinsel-alpha), which the runtime
# read skips (`opencode_sources`), so they are not offered here either.
_OPENCODE_FREE_MODELS: Tuple[ModelDescriptor, ...] = tuple(
    ModelDescriptor(
        id=f"{OPENCODE_FREE_PROVIDER}/{model_id}",
        label=label,
        context_window=window,
        default=f"{OPENCODE_FREE_PROVIDER}/{model_id}" == OPENCODE_DEFAULT_MODEL,
        detail=OPENCODE_FREE_DETAIL,
        efforts=_opencode_efforts(levels),
    )
    for model_id, label, window, levels in (
        ("big-pickle", "Big Pickle", 200_000, ()),
        ("deepseek-v4.1-flash-free", "DeepSeek V4.1 Flash Free", 200_000, ("low", "high", "max")),
        ("flint-v1.1-free", "Flint 1.1 Free", 262_144, ()),
        ("hy4-flash-free", "Hy4 flash Free", 1_048_576, ("none", "high")),
        ("iceman-free", "Iceman Free", 262_144, ()),
        ("mimo-v2.6-flash-free", "MiMo-V2.6-Flash Free", 200_000, ()),
        (
            "muse-ember-1.1-free",
            "Muse Ember 1.1 Free",
            1_048_576,
            ("minimal", "low", "medium", "high", "xhigh", "max"),
        ),
        ("nemotron-3.5-lightning-free", "Nemotron 3.5 Lightning Free", 262_144, ()),
        (
            "nemotron-3.5-super-vl-free",
            "Nemotron 3.5 Super VL Free",
            1_048_576,
            ("none", "minimal", "low", "medium", "high", "xhigh"),
        ),
        ("subq-savant-1.4-free", "SubQ Savant 1.4 Free", 4_194_304, ("low", "high", "max")),
        (
            "tidepool-alpha-free",
            "Tidepool Alpha Free",
            1_048_576,
            ("minimal", "low", "medium", "high", "xhigh", "max"),
        ),
    )
)

CATALOG: Dict[str, ProviderDescriptor] = {
    "claude": ProviderDescriptor(
        provider="claude",
        label="Claude Code",
        models=(
            # Verified 2026-12-22 (CLI 2.1.346): `--model claude-opus-5-6` and
            # `--model claude-sonnet-5-6` ran as themselves with `modelUsage.contextWindow`
            # 1,000,000, the CLI warning `unrecognized_model` on stderr while still running them.
            # That CLI resolves `opus` and `sonnet` to 5.5, so the aliases and the default stay
            # there until the CLI moves them (as with Haiku 5.5 and Fable 5.2 below).
            ModelDescriptor(
                id="claude-opus-5-6",
                label="Opus 5.6",
                context_window=1_000_000,
            ),
            ModelDescriptor(
                id="claude-sonnet-5-6",
                label="Sonnet 5.6",
                context_window=1_000_000,
            ),
            ModelDescriptor(
                id="claude-opus-5-5",
                label="Opus 5.5",
                aliases=("opus",),
                context_window=1_000_000,
            ),
            # Verified 2026-10-10 (CLI 2.1.291): `--model sonnet` and `--model claude-sonnet-5-5`
            # both ran as `claude-sonnet-5-5` with `modelUsage.contextWindow` 1,000,000 (F507/F575).
            ModelDescriptor(
                id="claude-sonnet-5-5",
                label="Sonnet 5.5",
                aliases=("sonnet",),
                context_window=1_000_000,
                default=True,
            ),
            # Verified 2026-10-16 (CLI 2.1.301): `--model haiku` and `--model claude-haiku-5-5`
            # both ran as `claude-haiku-5-5` with `modelUsage.contextWindow` 1,000,000. CLI
            # 2.1.291 does not know it (`unrecognized_model`) and still resolves `haiku` to 4.5.
            ModelDescriptor(
                id="claude-haiku-5-5",
                label="Haiku 5.5",
                aliases=("haiku",),
                context_window=1_000_000,
            ),
            # The alias moved on with 2.1.301; the full name still resolves (Haiku 4.5 has one
            # 200,000 window and no long-context form, above).
            ModelDescriptor(
                id="claude-haiku-4-5-20251001",
                label="Haiku 4.5",
                context_window=200_000,
            ),
            # Verified 2026-12-12 (CLI 2.1.346): `--model fable` and `--model claude-fable-5-2`
            # both ran as `claude-fable-5-2` with `modelUsage.contextWindow` 1,000,000. CLI
            # 2.1.301 does not know it (`unrecognized_model`) and still resolves `fable` to 5.1.
            ModelDescriptor(
                id="claude-fable-5-2",
                label="Fable 5.2",
                aliases=("fable",),
                context_window=1_000_000,
            ),
            # The alias moved on with 2.1.346; the full name still resolves.
            ModelDescriptor(id="claude-fable-5-1", label="Fable 5.1", context_window=1_000_000),
            # The previous generation, kept because the CLI still resolves both (verified
            # 2026-09-23) and runner records name `claude-opus-5`; the aliases moved on with it.
            ModelDescriptor(id="claude-sonnet-5", label="Sonnet 5", context_window=1_000_000),
            ModelDescriptor(id="claude-opus-5", label="Opus 5", context_window=1_000_000),
            ModelDescriptor(id="claude-fable-5", label="Fable 5", context_window=1_000_000),
        ),
        controls=(
            ControlDescriptor(
                id="effort",
                label="Effort",
                kind="enum",
                values=_enum("low", "medium", "high", "xhigh", "max"),
                default="medium",
                apply=ApplySpec(style="flag", template="--effort {value}"),
            ),
            # Values are written out rather than built with `_enum`, whose derived labels
            # (`id.replace("_"," ").capitalize()`) would read "Acceptedits" and "Bypasspermissions".
            # An operator picks by what the agent may do, not by the CLI's spelling.
            ControlDescriptor(
                id="permission_mode",
                label="Permissions",
                kind="enum",
                values=(
                    ControlValue(id="acceptEdits", label="Edit files"),
                    # Spells itself `manual` — the same mode as "Ask first" — and is separated
                    # from it by `--permission-prompt-tool`, which names the Hub as the answerer.
                    # Only `_build_claude_command` knows whether that answerer exists for a given
                    # run, so it appends that flag; the catalog declares the mode alone.
                    ControlValue(
                        id=WORKSPACE_PERMISSION_MODE,
                        label="Workspace only",
                        apply=ApplySpec(style="flag", template="--permission-mode manual"),
                    ),
                    # `manual` now means what the label always promised: each call is put to the
                    # operator through the Hub's approval tool. Until 2026-08-07 nothing could
                    # answer it, so it refused everything.
                    ControlValue(id="manual", label="Ask me"),
                    ControlValue(id="bypassPermissions", label="Full access"),
                ),
                # The posture a Claude run the Hub can answer gets at rest
                # (`ClaudeAdapter.posture_at_rest`, F283); a pill with nothing else to go on
                # shows this, so it must be true.
                default=WORKSPACE_PERMISSION_MODE,
                apply=ApplySpec(style="flag", template="--permission-mode {value}"),
            ),
        ),
    ),
    "codex": ProviderDescriptor(
        provider="codex",
        label="Codex CLI",
        # The fallback: `codex debug models` of CLI 0.177.3 (2026-12-12, an empty CODEX_HOME), its
        # `visibility: "list"` entries in `priority` order, the first as default (module docstring).
        models=(
            ModelDescriptor(
                id="gpt-6.3-astra", label="GPT-6.3-Astra", context_window=272_000, default=True
            ),
            ModelDescriptor(id="gpt-6.2-sol", label="GPT-6.2-Sol", context_window=500_000),
            ModelDescriptor(id="gpt-6.2-astra", label="GPT-6.2-Astra", context_window=272_000),
            ModelDescriptor(id="gpt-6.1-terra", label="GPT-6.1 Terra", context_window=500_000),
            ModelDescriptor(id="gpt-6.1-sol", label="GPT-6.1-Sol", context_window=500_000),
            ModelDescriptor(id="gpt-6-astra", label="GPT-6-Astra", context_window=272_000),
            ModelDescriptor(id="gpt-6-sol", label="GPT-6-Sol", context_window=272_000),
            ModelDescriptor(id="gpt-6-luna", label="GPT-6-Luna", context_window=272_000),
            ModelDescriptor(id="gpt-5.6-sol", label="GPT-5.6-Sol", context_window=272_000),
            ModelDescriptor(id="gpt-5.6-terra", label="GPT-5.6-Terra", context_window=272_000),
            ModelDescriptor(id="gpt-5.6-luna", label="GPT-5.6-Luna", context_window=272_000),
            ModelDescriptor(id="gpt-5.5", label="GPT-5.5", context_window=272_000),
        ),
        controls=(
            ControlDescriptor(
                id="effort",
                label="Effort",
                kind="enum",
                values=_enum("low", "medium", "high", "xhigh"),
                default="medium",
                apply=ApplySpec(style="config", template="model_reasoning_effort={value}"),
            ),
            # Codex's approvals are answered by the Hub over the app-server protocol, not
            # selected by a command-line flag, so this renders nothing to argv (style="none")
            # and is read at trigger time instead. The labels match Claude's deliberately: an
            # operator should not have to learn two vocabularies for the same choice.
            ControlDescriptor(
                id="permission_mode",
                label="Permissions",
                kind="enum",
                values=(
                    ControlValue(id="acceptEdits", label="Edit files"),
                    ControlValue(id=WORKSPACE_PERMISSION_MODE, label="Workspace only"),
                    ControlValue(id="manual", label="Ask me"),
                    ControlValue(id="bypassPermissions", label="Full access"),
                ),
                default="acceptEdits",
                apply=ApplySpec(style="none"),
            ),
        ),
    ),
    # `a-copilot-agent-runs-over-acp` design D13. The model list is the one `copilot help config`
    # prints (build 1.0.125 since 2026-12-12; 1.0.98 from 2026-10-16; 1.0.94-3 in `the-copilot-catalog-tracks-the-cli`;
    # first 1.0.88), captured in `tests/fixtures/copilot/help-config-1.0.125.txt`. It is a literal,
    # not a runtime read: Copilot keeps no model file to read, and printing the list costs a
    # spawn, which a read route must not do. Drift is checked by
    # `scripts/check_model_catalog.py --provider copilot`. Every window is `None` because Copilot
    # reports it per turn (`usage_update.size`, D11). `auto` is an id, not an alias.
    "copilot": ProviderDescriptor(
        provider="copilot",
        label="GitHub Copilot",
        models=(
            ModelDescriptor(id="auto", label="Auto", default=True),
            *(
                ModelDescriptor(id=model_id, label=_copilot_model_label(model_id))
                for model_id in _COPILOT_MODEL_IDS
            ),
        ),
        controls=(
            ControlDescriptor(
                id="effort",
                label="Effort",
                kind="enum",
                values=_enum("low", "medium", "high", "xhigh", "max"),
                default="medium",
                apply=ApplySpec(style="flag", template="--reasoning-effort {value}"),
            ),
            # The window is `context_tier`, offered only on a runner whose transport is the SDK
            # (`validate_overrides`, the picker): over ACP neither `--context long_context` nor a
            # persisted `contextTier` changes it (F780, drive 2026-10-19, CLI 1.0.99). It is not
            # the old `context`, so a conversation that stored that before F780 still has it dropped.
            # The SDK sets it as `inference.context_tier` and renders no argv.
            ControlDescriptor(
                id="context_tier",
                label="Context window",
                kind="enum",
                values=(
                    ControlValue(id="default", label="Standard"),
                    ControlValue(id="long_context", label="Long"),
                ),
                default="long_context",
                apply=ApplySpec(style="none"),
            ),
            # Codex's four values and labels, applied by the Hub over ACP rather than on argv.
            # The default is Workspace only, not Codex's Edit files: Copilot has no sandbox of its
            # own to fall back on, so an unset posture is judged as `workspace` (D8), and the
            # control has to say the same thing the run does.
            ControlDescriptor(
                id="permission_mode",
                label="Permissions",
                kind="enum",
                values=(
                    ControlValue(id="acceptEdits", label="Edit files"),
                    ControlValue(id=WORKSPACE_PERMISSION_MODE, label="Workspace only"),
                    ControlValue(id="manual", label="Ask me"),
                    ControlValue(id="bypassPermissions", label="Full access"),
                ),
                default=WORKSPACE_PERMISSION_MODE,
                apply=ApplySpec(style="none"),
            ),
        ),
    ),
    # `opencode-is-a-fourth-runner`. Models are read from OpenCode's cache at runtime
    # (`_effective_catalog`); these are the fallback. Effort and the posture reach OpenCode over ACP
    # and its Hub-written config (D1, D4), never argv, so neither renders anything.
    "opencode": ProviderDescriptor(
        provider="opencode",
        label="OpenCode",
        models=_OPENCODE_FREE_MODELS,
        controls=(
            ControlDescriptor(
                id="effort",
                label="Effort",
                kind="enum",
                values=_enum(*OPENCODE_EFFORTS),
                default=OPENCODE_DEFAULT_EFFORT,
                apply=ApplySpec(style="none"),
            ),
            # Copilot's four values, labels and default: OpenCode has no sandbox of its own either,
            # so every request reaches the Hub's judge (D4) and an unset posture is `workspace`.
            ControlDescriptor(
                id="permission_mode",
                label="Permissions",
                kind="enum",
                values=(
                    ControlValue(id="acceptEdits", label="Edit files"),
                    ControlValue(id=WORKSPACE_PERMISSION_MODE, label="Workspace only"),
                    ControlValue(id="manual", label="Ask me"),
                    ControlValue(id="bypassPermissions", label="Full access"),
                ),
                default=WORKSPACE_PERMISSION_MODE,
                apply=ApplySpec(style="none"),
            ),
        ),
    ),
}


#: The provider whose models are read from an installed CLI's own cache at runtime (design D1).
_CACHE_BACKED_PROVIDER = "codex"

#: `(str(path), st_mtime_ns, st_size) -> CacheReading`, for the last *successful* read only
#: (design D1.2 / operator review). A failed reading is never stored here, so it is retried on
#: the next call rather than sticking to the fallback until the file's mtime happens to move
#: again — the trap a memo keyed on mtime alone would fall into (design test 5b).
_codex_cache_memo: Optional[Tuple[Tuple[str, int, int], CacheReading]] = None


def _codex_cache_path() -> Path:
    """`$CODEX_HOME/models_cache.json`, else `~/.codex/models_cache.json` — the same resolution
    `read_codex_rollout_accounting` uses (`runner_parsing.py:677`). A module-level function, not a
    module-level constant, so tests can monkeypatch it (design D4) without touching `os.environ`.
    """
    return Path(os.environ.get("CODEX_HOME", str(Path.home() / ".codex"))) / "models_cache.json"


def _codex_models_from_cache() -> Tuple[Optional[CacheReading], Optional[str]]:
    """Read `_codex_cache_path()` and reduce it to a `CacheReading`, or `(None, reason)`.

    Never raises (design D1.5): a missing file, an unreadable one, one that is not the shape a
    Codex model cache has, or one that lists no `"visibility": "list"` model all fall back with a
    reason string naming why, rather than crashing a route that only wanted a model list.
    """
    global _codex_cache_memo
    path = _codex_cache_path()
    try:
        stat = path.stat()
    except OSError:
        return None, f"no Codex model cache at {path}"

    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _codex_cache_memo is not None and _codex_cache_memo[0] == key:
        return _codex_cache_memo[1], None

    try:
        # `json.loads` on `bytes` detects UTF-8/16/32 itself (RFC 8259) — a text-mode open with
        # the platform's default codec does not, and fails on this machine's real cache (see
        # design.md D1.3: `charmap` cannot decode a byte this cache actually contains).
        data: Any = json.loads(path.read_bytes())
    except Exception as exc:  # a half-written or corrupt cache is a fallback, not a crash
        return None, f"Codex model cache unreadable: {type(exc).__name__}"

    if not isinstance(data, dict) or not isinstance(data.get("models"), list):
        return None, "Codex model cache lists no models"

    listed = [
        entry
        for entry in data["models"]
        if isinstance(entry, dict)
        and entry.get("visibility") == "list"
        and isinstance(entry.get("slug"), str)
        and entry["slug"]
    ]
    if not listed:
        return None, "Codex model cache lists no models"

    # Sort by priority *after* the visibility filter — a hidden low-priority entry (this
    # machine's real cache has one at priority 3) would otherwise become the default (R2).
    # A missing priority sorts last; ties keep the file's own order (a stable sort).
    listed.sort(
        key=lambda entry: (
            entry.get("priority")
            if isinstance(entry.get("priority"), (int, float))
            else float("inf")
        )
    )

    def _window(entry: Dict[str, Any]) -> Optional[int]:
        try:
            return int(entry.get("context_window")) or None
        except (TypeError, ValueError):
            return None

    models = tuple(
        ModelDescriptor(
            id=entry["slug"],
            label=entry.get("display_name") or entry["slug"],
            context_window=_window(entry),
            default=(index == 0),
        )
        for index, entry in enumerate(listed)
    )
    reading = CacheReading(
        models=models,
        fetched_at=data.get("fetched_at"),
        client_version=data.get("client_version"),
    )
    _codex_cache_memo = (key, reading)
    return reading, None


@dataclass(frozen=True)
class OpenCodeSource:
    """One provider whose models a project's OpenCode can run (`opencode-is-a-fourth-runner`, D6):
    its id in OpenCode's catalogue, what each of its models' `detail` says, and whether only its
    models costing nothing are offered (OpenCode's own free provider)."""

    provider: str
    detail: str
    free_only: bool = False


def opencode_sources(
    hub_set: Sequence[Tuple[str, str]] = (),
) -> Tuple[OpenCodeSource, ...]:
    """The providers whose models the OpenCode catalog offers: OpenCode's free models, always,
    then each provider the user signed in to with OpenCode's own login (D6), read through
    `opencode_home.user_signed_in` -- which runs OpenCode again whenever the user's credential
    store changed, so a sign-in or sign-out is seen on the next read.

    *hub_set* adds a project's providers set up through the Hub, as `(id, label)`: the catalog
    itself is not project-scoped, so only a caller that knows the project passes them. Never
    raises."""
    from .opencode_home import user_signed_in

    sources = [OpenCodeSource(OPENCODE_FREE_PROVIDER, OPENCODE_FREE_DETAIL, free_only=True)]
    seen = {OPENCODE_FREE_PROVIDER}
    for provider, name in user_signed_in():
        if provider not in seen:
            seen.add(provider)
            sources.append(OpenCodeSource(provider, f"{name} · signed in with OpenCode"))
    for provider, name in hub_set:
        if provider not in seen:
            seen.add(provider)
            sources.append(OpenCodeSource(provider, f"{name} · set up in AgentWeave"))
    return tuple(sources)


def opencode_model_count(provider: str, *, free_only: bool = False) -> int:
    """How many models OpenCode's cached catalogue offers for *provider* (not deprecated; costing
    nothing, with *free_only*); 0 when the cache cannot be read."""
    cache, _reason = _opencode_cache()
    if cache is None:
        return 0
    return len(_opencode_source_models(cache, OpenCodeSource(provider, "", free_only=free_only)))


#: `(str(path), st_mtime_ns, st_size) -> the cache's provider entries`, for the last successful
#: read only, as `_codex_cache_memo` (a 6 MB file is not parsed on every catalog read).
_opencode_cache_memo: Optional[Tuple[Tuple[str, int, int], Dict[str, Any]]] = None


def _opencode_cache_path() -> Path:
    """OpenCode's cache of the models.dev catalogue: `$XDG_CACHE_HOME/opencode/models.json`, else
    `~/.cache/opencode/models.json`. A function, so tests can monkeypatch it."""
    base = os.environ.get("XDG_CACHE_HOME") or str(Path.home() / ".cache")
    return Path(base) / "opencode" / "models.json"


def _opencode_cache() -> Tuple[Optional[Dict[str, Any]], Optional[str]]:
    """The cache's provider entries keyed by provider id, or `(None, reason)`. Never raises."""
    global _opencode_cache_memo
    path = _opencode_cache_path()
    try:
        stat = path.stat()
    except OSError:
        return None, f"no OpenCode model cache at {path}"
    key = (str(path), stat.st_mtime_ns, stat.st_size)
    if _opencode_cache_memo is not None and _opencode_cache_memo[0] == key:
        return _opencode_cache_memo[1], None
    try:
        data: Any = json.loads(path.read_bytes())
    except Exception as exc:  # a half-written or corrupt cache is a fallback, not a crash
        return None, f"OpenCode model cache unreadable: {type(exc).__name__}"
    if not isinstance(data, dict) or not all(isinstance(v, dict) for v in data.values()):
        return None, "OpenCode model cache lists no providers"
    _opencode_cache_memo = (key, data)
    return data, None


def opencode_model_accepts_images(model: Optional[str]) -> bool:
    """Whether OpenCode's catalogue lists `<provider>/<model>` as taking images (`modalities.input`
    names `image`). False for a model it does not list, or when the cache cannot be read: a file is
    attached only where the model is known to read it."""
    if not isinstance(model, str) or "/" not in model:
        return False
    provider_id, model_id = model.split("/", 1)
    cache, _reason = _opencode_cache()
    provider = (cache or {}).get(provider_id)
    models = provider.get("models") if isinstance(provider, dict) else None
    entry = models.get(model_id) if isinstance(models, dict) else None
    modalities = entry.get("modalities") if isinstance(entry, dict) else None
    inputs = modalities.get("input") if isinstance(modalities, dict) else None
    return isinstance(inputs, list) and "image" in inputs


def _free(entry: Dict[str, Any]) -> bool:
    cost = entry.get("cost")
    return isinstance(cost, dict) and cost.get("input") == 0 and cost.get("output") == 0


def _cached_efforts(entry: Dict[str, Any]) -> Tuple[str, ...]:
    levels: List[str] = []
    for option in entry.get("reasoning_options") or ():
        if isinstance(option, dict) and option.get("type") == "effort":
            levels += [v for v in option.get("values") or () if isinstance(v, str)]
    return _opencode_efforts(tuple(levels))


def _opencode_source_models(cache: Dict[str, Any], source: OpenCodeSource) -> List[ModelDescriptor]:
    provider = cache.get(source.provider)
    models = provider.get("models") if isinstance(provider, dict) else None
    if not isinstance(models, dict):
        return []
    offered: List[ModelDescriptor] = []
    for model_id, entry in models.items():
        if not isinstance(model_id, str) or not isinstance(entry, dict):
            continue
        if entry.get("status") == "deprecated" or (source.free_only and not _free(entry)):
            continue
        limit = entry.get("limit")
        window = limit.get("context") if isinstance(limit, dict) else None
        full_id = f"{source.provider}/{model_id}"
        offered.append(
            ModelDescriptor(
                id=full_id,
                label=str(entry.get("name") or model_id),
                context_window=window if isinstance(window, int) and window > 0 else None,
                default=full_id == OPENCODE_DEFAULT_MODEL,
                detail=source.detail,
                efforts=_cached_efforts(entry),
            )
        )
    return offered


def _opencode_models_from_cache(
    hub_set: Sequence[Tuple[str, str]] = (),
) -> Tuple[Optional[Tuple[ModelDescriptor, ...]], Optional[str]]:
    """The models of every `opencode_sources()` provider the cache lists, sorted by id, or
    `(None, reason)` when the cache cannot be read or offers none."""
    cache, reason = _opencode_cache()
    if cache is None:
        return None, reason
    models: List[ModelDescriptor] = []
    for source in opencode_sources(hub_set):
        models += _opencode_source_models(cache, source)
    if not models:
        return None, "OpenCode model cache lists none of this machine's providers' models"
    models.sort(key=lambda m: m.id)
    if not any(m.default for m in models):
        first = models[0]
        models[0] = replace(first, default=True)
    return tuple(models), None


def _effective_catalog() -> Dict[str, ProviderDescriptor]:
    """`CATALOG`, with each cache-backed provider's models (Codex's, design D1; OpenCode's) replaced
    by a live cache reading when one exists. Controls are never replaced — only the models a
    cache-backed provider offers are per-machine; its controls stay the literal, declared values
    (proposal.md)."""
    effective = dict(CATALOG)
    reading, _ = _codex_models_from_cache()
    if reading is not None:
        literal = CATALOG[_CACHE_BACKED_PROVIDER]
        effective[_CACHE_BACKED_PROVIDER] = ProviderDescriptor(
            provider=literal.provider,
            label=literal.label,
            models=reading.models,
            controls=literal.controls,
        )
    opencode_models, _ = _opencode_models_from_cache()
    if opencode_models is not None:
        literal = CATALOG["opencode"]
        effective["opencode"] = ProviderDescriptor(
            provider=literal.provider,
            label=literal.label,
            models=opencode_models,
            controls=literal.controls,
        )
    return effective


def opencode_provider_with(hub_set: Sequence[Tuple[str, str]]) -> ProviderDescriptor:
    """The OpenCode provider as one project sees it: the effective catalog's, plus the models of
    the providers that project set up through the Hub (D6), each `detail` saying so."""
    literal = CATALOG["opencode"]
    models, _ = _opencode_models_from_cache(hub_set)
    current = _effective_catalog()["opencode"]
    return ProviderDescriptor(
        provider=literal.provider,
        label=literal.label,
        models=models if models is not None else current.models,
        controls=literal.controls,
    )


def codex_catalog_source() -> CatalogSource:
    """Where the Codex provider's currently offered models came from (design D2)."""
    reading, reason = _codex_models_from_cache()
    if reading is None:
        return CatalogSource(kind="built_in", reason=reason)
    return CatalogSource(
        kind="cli_cache", fetched_at=reading.fetched_at, client_version=reading.client_version
    )


def opencode_catalog_source() -> CatalogSource:
    """Where the OpenCode provider's currently offered models came from."""
    models, reason = _opencode_models_from_cache()
    if models is None:
        return CatalogSource(kind="built_in", reason=reason)
    return CatalogSource(kind="cli_cache")


def catalog_source(provider: str) -> Optional[CatalogSource]:
    """Where *provider*'s currently offered models came from, or `None` for a provider with no
    cache-backed source (design D2). The one knowledge of which provider is cache-backed stays
    here, not in a runner-name comparison at the route."""
    if provider == _CACHE_BACKED_PROVIDER:
        return codex_catalog_source()
    if provider == "opencode":
        return opencode_catalog_source()
    return None


def providers() -> List[ProviderDescriptor]:
    return list(_effective_catalog().values())


def get_provider(provider: str) -> Optional[ProviderDescriptor]:
    return _effective_catalog().get(provider)


def default_model(provider: str) -> Optional[str]:
    """The id of the model *provider* marks `default`, or `None` when it marks none (or is unknown).

    What "no model chosen" means for a job that runs on the catalog's everyday model rather than on
    whatever its runner names (the mender: `the-mender-wakes-only-for-real-stalls`).
    """
    entry = get_provider(provider)
    if entry is None:
        return None
    return next((m.id for m in entry.models if m.default), None)


def undeclared_model_reason(
    provider: str, model: str, entry: Optional[ProviderDescriptor] = None
) -> str:
    """Why *model* is refused for *provider*, naming what would be accepted (F175, F182).

    The one sentence for every site that refuses an undeclared model. A declared alias is itself
    an accepted choice (`ProviderDescriptor.model` resolves it), so it is refused here only when
    it is neither a declared id nor a declared alias, and is named among what would be accepted.
    *entry* is the descriptor as the caller's project sees it, where that differs from the
    catalog's (an OpenCode project's Hub-set providers); by default, the catalog's.
    """
    if entry is None:
        entry = get_provider(provider)
    if entry is None:
        return f"unknown provider {provider!r}; expected one of: {', '.join(sorted(CATALOG))}"
    declared = ", ".join(
        m.id if not m.aliases else f"{m.id} (or {', '.join(m.aliases)})" for m in entry.models
    )
    return f"{model!r} is not a model {provider!r} declares; expected one of: {declared}"


def model_applies_to_cli(cli: str, model: str) -> bool:
    """Whether a model stored on a conversation is one the bound runner's *cli* can be launched
    with (`rebinding-an-agents-runner-starts-clean`, D4).

    It is when that CLI declares it, by id or alias (`ProviderDescriptor.model`), or when no CLI in
    the catalog declares it: a model that left the catalog keeps working where it is stored
    (`the-copilot-catalog-tracks-the-cli`, D2), and the catalog has no standing to refuse what it
    never knew. It is not when another CLI declares it and this one does not, as Claude's `haiku`
    is not a model Copilot offers: passed anyway, Copilot ran its default and the Hub recorded
    `haiku`.
    """
    entry = get_provider(cli)
    if entry is not None and entry.model(model) is not None:
        return True
    return not any(other.model(model) is not None for other in providers())


def model_context_window(provider: str, model_id: str) -> Optional[int]:
    """The catalog's declared context window for *model_id*, or None if unknown or undeclared.

    Consults the effective (cache-backed) catalog first and, on a miss, the literal `CATALOG`
    (design D1, operator review) — a run on a model the cache no longer lists still keeps its
    context window. Only this reading falls back; whether the model is *accepted* never does
    (see `undeclared_model_reason`, `validate_overrides`).
    """
    entry = get_provider(provider)
    model = entry.model(model_id) if entry is not None else None
    if model is not None:
        return model.context_window
    literal_entry = CATALOG.get(provider)
    literal_model = literal_entry.model(model_id) if literal_entry is not None else None
    return literal_model.context_window if literal_model is not None else None


def _context_window_in(catalog: Dict[str, ProviderDescriptor], normalized: str) -> Optional[int]:
    best: Optional[ModelDescriptor] = None
    for entry in catalog.values():
        for model in entry.models:
            if model.id == normalized or normalized in model.aliases:
                return model.context_window
            if normalized.startswith(model.id) and (best is None or len(model.id) > len(best.id)):
                best = model
    return best.context_window if best is not None else None


def context_window_for_model(model_id: str) -> Optional[int]:
    """The declared context window for *model_id*, searched across every provider.

    A usage sample carries the model the run actually used, not the provider — the CLI reports
    what it loaded, and nothing upstream re-derives which catalog entry that was. Matching is
    exact id, then alias, then longest declared id that the reported one starts with: providers
    report dated snapshots (`claude-haiku-4-5-20251001`) that the catalog may hold undated, and a
    window that is right for the family is a better answer than none. Returns None rather than
    guessing when nothing matches — an unknown window means no percentage, which is honest.

    Consults the effective (cache-backed) catalog first and, on a miss, the literal `CATALOG`
    (design D1, operator review), same fallback as `model_context_window`.
    """
    normalized = (model_id or "").strip()
    if not normalized:
        return None
    result = _context_window_in(_effective_catalog(), normalized)
    if result is not None:
        return result
    return _context_window_in(CATALOG, normalized)


PERMISSION_MODE_CONTROL = "permission_mode"
EFFORT_CONTROL = "effort"


def model_efforts(provider: str, model_id: Optional[str]) -> List[str]:
    """The effort values *model_id* offers on *provider*: the model's own where it declares them
    (OpenCode's), else every value of the provider's `effort` control; empty when it has none."""
    entry = get_provider(provider)
    if entry is None:
        return []
    model = entry.model(model_id) if model_id else None
    if model is not None and model.efforts is not None:
        return list(model.efforts)
    control = entry.control(EFFORT_CONTROL)
    return [value.id for value in control.values] if control is not None else []


def permission_mode_values() -> List[ControlValue]:
    """Every posture any provider declares, in catalog order, deduplicated by id.

    An agent's *default* posture is a property of the agent, and an agent may have no runner
    bound — so it cannot be validated against one provider's control the way a per-run override
    is. Both providers deliberately declare the same four values with the same labels ("an
    operator should not have to learn two vocabularies for the same choice"), so the union is
    that same set; deriving it here rather than restating it means a provider that adds a fifth
    does not silently make it unofferable as a default.
    """
    seen: Dict[str, ControlValue] = {}
    for entry in _effective_catalog().values():
        control = entry.control(PERMISSION_MODE_CONTROL)
        if control is None:
            continue
        for value in control.values:
            seen.setdefault(value.id, value)
    return list(seen.values())


#: The Copilot control that picks the session's window (`copilot-runs-through-its-sdk-with-a-context-
#: window-you-choose`, D4), and the transport it is offered on.
CONTEXT_TIER_CONTROL = "context_tier"
SDK_TRANSPORT = "sdk"


@dataclass(frozen=True)
class OverrideRejection:
    control: str
    reason: str


def validate_overrides(
    provider: str,
    overrides: Dict[str, str],
    *,
    stored_model: Optional[str] = None,
    stored_controls: Optional[Dict[str, str]] = None,
    transport: Optional[str] = None,
) -> Tuple[Dict[str, str], Optional[OverrideRejection]]:
    """Validate *overrides* (control id -> value, plus the special key ``"model"``) against
    *provider*'s catalog entry.

    ``"model"`` is validated against the provider's declared `models[]` (it is not itself a
    member of `controls[]` in the schema — see `design.md`'s descriptor shape); every other key
    is validated against `controls[]`. Returns `(accepted, None)` when every override is
    permitted, or `({}, OverrideRejection)` on the first violation — the Hub's own backstop so
    an invalid value is refused before a provider process ever starts, rather than passed
    through to a CLI that might silently discard it (see proposal.md's "What the spike
    established").

    *stored_model* is the model already stored on the conversation: equal to it, an undeclared
    model is accepted, because a model that left the catalog keeps working where it is stored
    (`the-copilot-catalog-tracks-the-cli`, fix-D5 wpc3-b). Only a newly chosen one is refused.

    *stored_controls* are the conversation's stored overrides: a control the provider no longer
    declares, sent with the value already stored, is dropped rather than refused (F780), because
    the composer sends the stored overrides back with every message.

    *transport* is the runner's: the context window (`context_tier`) is a control only a runner on
    the SDK transport has, so on any other it is handled like a control the provider does not
    declare.
    """
    entry = get_provider(provider)
    if entry is None:
        return {}, OverrideRejection(control="*", reason=f"unknown provider {provider!r}")

    accepted: Dict[str, str] = {}
    for key, value in overrides.items():
        if key == "model":
            if entry.model(value) is None and value != stored_model:
                return {}, OverrideRejection(
                    control="model",
                    reason=undeclared_model_reason(provider, value),
                )
            accepted["model"] = value
            continue
        control = entry.control(key)
        if key == CONTEXT_TIER_CONTROL and transport != SDK_TRANSPORT:
            control = None
        if control is None:
            if stored_controls is not None and stored_controls.get(key) == value:
                continue
            return {}, OverrideRejection(
                control=key,
                reason=(
                    "The context window is chosen only on a runner set to the SDK transport."
                    if key == CONTEXT_TIER_CONTROL and entry.control(key) is not None
                    else f"{provider!r} does not declare a {key!r} control"
                ),
            )
        permitted = {v.id for v in control.values}
        if control.kind == "enum" and value not in permitted:
            return {}, OverrideRejection(
                control=key,
                reason=f"{value!r} is not a permitted value for {provider!r}'s {key!r} "
                f"(permitted: {', '.join(sorted(permitted))})",
            )
        # A model that offers only some of the provider's effort levels (OpenCode's) is held to
        # its own: the run's model, chosen here or stored on the conversation.
        model_id = overrides.get("model") or stored_model
        declared = entry.model(model_id) if key == EFFORT_CONTROL and model_id else None
        if declared is not None and declared.efforts is not None and value not in declared.efforts:
            return {}, OverrideRejection(
                control=key,
                reason=f"{value!r} is not an effort {model_id!r} offers "
                f"(it offers: {', '.join(declared.efforts)})",
            )
        accepted[key] = value
    return accepted, None


def render_control_config(provider: str, overrides: Dict[str, str]) -> Dict[str, str]:
    """The same `style="config"` controls `render_control_args` renders as `-c KEY=VALUE`, as a
    key -> value map instead.

    Codex's `app-server` transport has no argv at all — it speaks JSON-RPC, and `thread/start`
    takes the same configuration overrides as a `config` object. Every config-style control was
    therefore silently dropped for every Codex agent created through the Add-agent dialog, since
    app-server is their default transport (F99). This is the second rendering of one declaration,
    not a second declaration: a control is still added once, to the catalog, and this stays as
    ignorant of what any control *means* as its argv sibling.

    Skips `"model"` and unknown controls for the same reasons `render_control_args` does, and
    never rejects — callers validate with `validate_overrides` first.
    """
    entry = get_provider(provider)
    if entry is None:
        return {}
    rendered: Dict[str, str] = {}
    for control_id, value in overrides.items():
        if control_id == "model":
            continue
        control = entry.control(control_id)
        if control is None:
            continue
        selected = next((v for v in control.values if v.id == value), None)
        spec = (
            selected.apply if selected is not None and selected.apply is not None else control.apply
        )
        if spec.style != "config":
            continue
        key, _, rendered_value = spec.template.format(value=value).partition("=")
        rendered[key] = rendered_value
    return rendered


def render_control_args(provider: str, overrides: Dict[str, str]) -> List[str]:
    """Render already-validated *overrides* into argv, per each control's `ApplySpec`.

    ``"model"`` is not itself a control (see `validate_overrides`) and has its own dedicated
    application path in `runner_commands.build_command` — it is skipped here, so a caller may
    pass the full override dict without stripping it out first. An unrecognised provider or an
    otherwise-unknown control also renders nothing rather than raising — callers that need the
    validation failure use `validate_overrides` first, which is what `agent_trigger.py` does
    before this ever runs; this function itself never rejects, it only renders.
    """
    entry = get_provider(provider)
    if entry is None:
        return []
    args: List[str] = []
    for control_id, value in overrides.items():
        if control_id == "model":
            continue
        control = entry.control(control_id)
        if control is None:
            continue
        # A value may override its control's spec (see `ControlValue.apply`). This stays generic:
        # the renderer still does not know what any control means, only that the value it was
        # given may carry its own rendering.
        selected = next((v for v in control.values if v.id == value), None)
        spec = (
            selected.apply if selected is not None and selected.apply is not None else control.apply
        )
        if spec.style == "none":
            continue
        rendered = spec.template.format(value=value)
        if spec.style == "config":
            args += ["-c", rendered]
        else:  # "flag"
            args += rendered.split(" ")
    return args
