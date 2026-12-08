"""Schemas for the agent-facing document-creation route.

`create_spec_document` takes no `path` — deriving it from a caller is exactly
what the route must not offer (design D2 of `agent-created-documents`). What is
left to accept is a plain optional title and, since C1a, a `kind` limited to the
two an agent may begin.
"""

from typing import Optional

from pydantic import BaseModel, Field

from .common import RequestModel


class SpecDocumentCreate(BaseModel):
    """What an agent may say when starting an exploration: a title, and which of its two kinds.

    `kind` is `change-spec` (the default) or `roadmap` (C1a D5); the route refuses
    any other, naming both — a capability document is created directly in its
    current phase and could then never be filled in by an agent.

    No `path`, `actor`, `agent` or `run_id` field exists to declare —
    the route never reads the body for any of them, so a caller that sends one
    anyway is not rejected, it is simply not listened to (design D2, D3:
    unexpressible, not merely refused). `extra` is left at its pydantic
    default (ignore) rather than `"forbid"`, unlike this route's siblings —
    here the whole point is that stray identity or placement fields cost the
    caller nothing to send and gain them nothing either.

    So this model deliberately does **not** inherit `RequestModel`, and is the
    one named entry in `LAX_BY_DESIGN` (hub/tests/test_request_strictness.py).
    Two shipped requirements stand behind that: `agent-document-creation`'s
    "unexpressible rather than merely refused", and `spec-document-authority`'s
    *The payload contract is versioned and forward compatible* — "no validation
    error is raised on their account". Forbidding here would breach both.
    """

    title: Optional[str] = Field(default=None, max_length=256)
    kind: Optional[str] = Field(default=None, max_length=32)


class SpecDocumentCreateResponse(BaseModel):
    """The minted placeholder: a path to rename later, and the phase it starts in."""

    path: str
    phase: str


class NamedTest(RequestModel):
    """One test a piece of test evidence names, on both record-evidence routes
    (`evidence-is-shown-to-fail-without-the-change-and-test-edits-are-visible`, FR-1): its id as
    the project's check reports it, and `expect`, `fails_first` (also when omitted) or `guard`.
    `expect` is a plain string so that a wrong mark is refused `invalid_expect` by
    `requirement_evidence.check_tests`, naming the marks, rather than by a bare validation error."""

    id: str = Field(min_length=1, max_length=1024)
    expect: Optional[str] = Field(default=None, max_length=32)
