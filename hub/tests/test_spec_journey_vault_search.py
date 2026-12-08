"""The requirements step's duty opens with a vault search (`STGVE-2`); nothing waits on one."""

from hub import spec_journey
from hub.api.v1.agents import _vault_search_subject

SEARCH = "search the vault"


def _duty(step, size, steps=None, subject=""):
    return spec_journey.duty(step, steps, size=size, subject=subject)


def _opens_with_search(text: str) -> bool:
    lines = text.split("\n")
    return SEARCH in lines[1] and "`facts`" in lines[1]


def test_small_requirements_duty_opens_with_search():
    text = _duty("requirements-and-acceptance", "small")
    assert _opens_with_search(text)
    assert len(spec_journey.vault_search_line("x" * 100)) < spec_journey.TEXT_CAP


def test_large_and_unsized_requirements_duty_opens_with_search():
    for size in ("large", None):
        assert _opens_with_search(_duty("requirements", size))


def test_no_search_duty_elsewhere():
    for step in ("intake", "acceptance", "approach", "tasks", "build"):
        assert SEARCH not in _duty(step, "large")
    for step in ("intake", "tasks", "build"):
        assert SEARCH not in _duty(step, "fix")


def test_custom_step_before_requirements_changes_nothing(tmp_path):
    custom = spec_journey.Step("lint", title="Lint", instructions="Do it.")
    built_in = spec_journey.BUILT_IN.steps
    steps = spec_journey.ProjectSteps((built_in[0], custom) + built_in[1:])
    assert _opens_with_search(_duty("requirements", "large", steps))


def test_duty_names_title_and_slice():
    subject = "'Spec turns get the vault entries their document needs' (roadmap slice 'Turns')"
    assert subject in _duty("requirements-and-acceptance", "small", subject=subject)


def test_subject_reads_title_and_slice(monkeypatch):
    from hub.api.v1 import agents

    roadmap = {"slices": [{"key": "s1", "title": "Slice one"}]}
    monkeypatch.setattr(agents.spec_documents, "read_payload", lambda w, p: roadmap)
    payload = {"title": "Doc", "roadmap": {"document": "spec/r/spec.json", "slice": "s1"}}
    assert _vault_search_subject(None, payload) == "'Doc' (roadmap slice 'Slice one')"
    assert _vault_search_subject(None, {"title": "Doc"}) == "'Doc'"
