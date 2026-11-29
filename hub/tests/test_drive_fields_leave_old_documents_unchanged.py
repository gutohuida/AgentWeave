"""The drive-criterion fields change nothing about a document that does not set them.

`specs-catch-missing-refresh-paths-and-under-specified-drives-before-the-build` FR-3,
criterion old-documents-unchanged (a guard). Every document under `spec/` is read as it stands:
its requirement and criterion digests are the same with all five fields set on every criterion as
without them, and its rendered page is byte-identical to one rendered with the fields' display
taken out, which is to say the fields show nowhere on it. Scans the tree, so it is in the sweep set.
"""

import copy
import json
from pathlib import Path

import pytest

from hub import spec_render
from hub.spec_digest import digest_of_criterion, payload_digests
from hub.spec_payload import SpecPayload

ROOT = Path(__file__).resolve().parents[2]
DOCUMENTS = sorted((ROOT / "spec").rglob("spec.json"))

FIELDS = {
    "drive": True,
    "runs_on": "its own throwaway instance",
    "if_cannot_run": "report it and stop",
    "stages": [{"name": "working", "min_seconds": 4}],
    "sample_every_seconds": 1,
}


def _payload(path: Path) -> dict:
    stored = json.loads(path.read_text(encoding="utf-8"))
    stored.pop("hub", None)
    return stored


def test_the_corpus_is_found():
    assert len(DOCUMENTS) > 40


@pytest.mark.parametrize("path", DOCUMENTS, ids=lambda p: str(p.relative_to(ROOT)))
def test_old_documents_unchanged(path, monkeypatch):
    raw = _payload(path)
    payload = SpecPayload.model_validate(raw)
    identifiers = {r.key: f"FR-{n}" for n, r in enumerate(payload.requirements, start=1)}

    with_fields = copy.deepcopy(raw)
    for criterion in with_fields.get("acceptance_criteria") or []:
        criterion.update(copy.deepcopy(FIELDS))
    filled = SpecPayload.model_validate(with_fields)

    assert payload_digests(filled, identifiers) == payload_digests(payload, identifiers)
    assert [digest_of_criterion(c) for c in filled.acceptance_criteria] == [
        digest_of_criterion(c) for c in payload.acceptance_criteria
    ]

    def rendered():
        return spec_render.render_document(
            payload, identifiers, phase="exploring", stored_payload=raw
        )

    shown = rendered()
    monkeypatch.setattr(spec_render, "drive_lines", lambda criterion: [])
    assert rendered() == shown
