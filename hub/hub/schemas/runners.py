"""Runner schemas."""

from datetime import datetime
from typing import Any, Dict, List, Optional

from pydantic import BaseModel, Field, field_validator, model_validator

from ..db.models import RUNNER_CLIS, RUNNER_TRANSPORTS
from ..model_catalog import get_provider
from ..runner_provider import OPENCODE_PROVIDER_FIELDS, OPENCODE_PROVIDER_TYPE, is_provider_model
from .common import RequestModel, VisibleName

TRANSPORT_NOT_COPILOT = "Only a Copilot runner has a transport to choose."


def _valid_transport(value: Optional[str]) -> Optional[str]:
    if value is not None and value not in RUNNER_TRANSPORTS:
        raise ValueError(f"transport must be one of {RUNNER_TRANSPORTS}")
    return value


class RunnerCreate(RequestModel):
    name: VisibleName
    cli: str = Field(max_length=16)
    model: Optional[str] = Field(default=None, max_length=256)
    flags: Optional[List[str]] = None
    # `{type, base_url, api_key_var}` for a Copilot runner on a model provider (design D7). Typed
    # `Any` on purpose: the route checks it and answers 400 with a sentence that never repeats a
    # value, where a schema check would answer 422 with a pasted key in `detail[].input`.
    provider_config: Optional[Any] = None
    # A Copilot runner's transport, `acp` or `sdk` (D1). Absent or null is `acp`; any other CLI
    # with a value is refused with 422.
    transport: Optional[str] = Field(default=None, max_length=8)

    @field_validator("cli")
    @classmethod
    def validate_cli(cls, v: str) -> str:
        if v not in RUNNER_CLIS:
            raise ValueError(f"cli must be one of {RUNNER_CLIS}")
        return v

    @field_validator("transport")
    @classmethod
    def validate_transport(cls, v: Optional[str]) -> Optional[str]:
        return _valid_transport(v)

    @model_validator(mode="after")
    def _transport_is_copilots(self) -> "RunnerCreate":
        if self.transport is not None and self.cli != "copilot":
            raise ValueError(TRANSPORT_NOT_COPILOT)
        return self


class RunnerUpdate(RequestModel):
    name: Optional[VisibleName] = None
    model: Optional[str] = Field(default=None, max_length=256)
    flags: Optional[List[str]] = None
    # As on create. Absent and explicit `null` differ, as for `model`: `null` removes the provider.
    provider_config: Optional[Any] = None
    # As on create. Absent leaves it; `null` is `acp`. The route refuses a value on a runner that
    # is not Copilot's, since the CLI is not in this body to judge it here.
    transport: Optional[str] = Field(default=None, max_length=8)

    @field_validator("transport")
    @classmethod
    def validate_transport(cls, v: Optional[str]) -> Optional[str]:
        return _valid_transport(v)


class ProviderConfig(BaseModel):
    """A stored provider: the address and the *name* of the variable holding its key."""

    type: str
    base_url: str
    api_key_var: str


class OpenCodeProviderConfig(BaseModel):
    """An OpenCode runner's stored provider (`opencode-is-a-fourth-runner`, D6): which of
    OpenCode's providers, and the *name* of the variable holding its key."""

    type: str
    provider: str
    api_key_var: str


class RunnerResponse(BaseModel):
    id: str = Field(max_length=64)
    project_id: str = Field(max_length=64)
    name: str = Field(max_length=256)
    cli: str = Field(max_length=16)
    model: Optional[str] = None
    flags: Optional[List[str]] = None
    provider_config: Optional[OpenCodeProviderConfig | ProviderConfig] = None
    # `acp` or `sdk` for a Copilot runner (a stored NULL reads as `acp`); null for every other CLI.
    transport: Optional[str] = None
    created_at: datetime
    updated_at: datetime
    # True when `model` is set but the catalog does not declare it for `cli` — a runner
    # created before this catalog existed, or naming a model a newer CLI release added.
    # Existing runners stay fully readable and usable; this only flags it for the
    # operator when editing (runner-registry spec: "Existing runners keep working").
    model_unrecognised: bool = False

    model_config = {"from_attributes": True}

    @field_validator("provider_config", mode="before")
    @classmethod
    def _read_stored_provider(cls, value: Any) -> Optional[Dict[str, Any]]:
        # A damaged row must not 500 the whole runner list; it reads as no provider here, and
        # launchability reports the runner unlaunchable (design D7).
        if not isinstance(value, dict):
            return None
        fields = (
            OPENCODE_PROVIDER_FIELDS
            if value.get("type") == OPENCODE_PROVIDER_TYPE
            else tuple(ProviderConfig.model_fields)
        )
        if not all(isinstance(value.get(k), str) for k in fields):
            return None
        return {k: value[k] for k in fields}

    @model_validator(mode="after")
    def _read_transport(self) -> "RunnerResponse":
        if self.cli == "copilot":
            self.transport = self.transport if self.transport in RUNNER_TRANSPORTS else "acp"
        else:
            self.transport = None
        return self

    @model_validator(mode="after")
    def _flag_unrecognised_model(self) -> "RunnerResponse":
        if self.provider_config is not None:
            # A provider runner's model comes from its provider (the Claude API ids, or an
            # OpenCode provider's `<provider>/<model>`), not its CLI's catalog.
            self.model_unrecognised = not is_provider_model(
                self.model, self.provider_config.model_dump()
            )
            return self
        if self.model is None:
            return self
        provider_entry = get_provider(self.cli)
        recognised = provider_entry is not None and provider_entry.model(self.model) is not None
        if not recognised:
            self.model_unrecognised = True
        return self
