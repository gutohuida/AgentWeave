"""The step-7b self-check, promoted from a request to a refusal."""

from hub.spec_completeness import check
from hub.spec_payload import SCHEMA_VERSION, validate_payload

from ._spec_confirmations import all_confirmed


def _payload(**overrides):
    base = {"schema_version": SCHEMA_VERSION, "kind": "change-spec", "title": "A change"}
    base.update(overrides)
    return validate_payload(base)


def _complete(**overrides):
    base = {
        "requirements": [{"key": "alpha", "statement": "It responds in 200ms", "modal": "MUST"}],
        "acceptance_criteria": [
            {"key": "c1", "requirement": "alpha", "given": "g", "when": "w", "then": "t"}
        ],
        "tasks": [{"key": "t1", "description": "Build it", "requirements": ["alpha"]}],
        "scope": {"in_scope": ["the thing"], "non_goals": ["the other thing"]},
        "delivery": {"mode": "none"},
    }
    base.update(overrides)
    return _payload(**base)


def _codes(payload):
    return {finding.code for finding in check(payload)}


def test_a_complete_document_has_no_findings():
    assert check(_complete(), confirmations=all_confirmed(_complete())) == []


def test_a_requirement_with_no_acceptance_criterion_is_an_orphan():
    payload = _complete(acceptance_criteria=[])
    assert "requirement_without_criterion" in _codes(payload)


def test_a_requirement_with_no_task_is_an_orphan_in_the_other_direction():
    payload = _complete(tasks=[])
    assert "requirement_without_task" in _codes(payload)


def test_a_task_tracing_to_nothing_is_reported():
    payload = _complete(
        tasks=[{"key": "t1", "description": "Build it", "requirements": []}],
    )
    codes = _codes(payload)
    assert "task_without_requirement" in codes
    # And the requirement it should have covered is now an orphan too — both
    # directions reported, not one standing in for the other.
    assert "requirement_without_task" in codes


def test_empty_non_goals_are_refused():
    payload = _complete(scope={"in_scope": ["x"], "non_goals": []})
    assert "non_goals_empty" in _codes(payload)


def test_a_document_with_no_requirements_is_refused():
    assert "no_requirements" in _codes(_payload())


def test_an_unresolved_question_blocks():
    payload = _complete(open_questions=[{"question": "Which store?", "resolved": False}])
    assert "unresolved_question" in _codes(payload)


def test_a_resolved_question_does_not_block():
    payload = _complete(open_questions=[{"question": "Which store?", "resolved": True}])
    assert "unresolved_question" not in _codes(payload)


def test_a_clarification_marker_left_in_the_text_blocks():
    payload = _complete(summary="We will cache it [NEEDS CLARIFICATION: for how long?]")
    assert "clarification_marker" in _codes(payload)


def test_the_clarification_marker_is_matched_loosely():
    """Habits vary; the check should not depend on exact punctuation."""
    for text in ("[needs clarification: x]", "[Needs-Clarification: x]", "[ NEEDS_CLARIFICATION"):
        assert "clarification_marker" in _codes(_complete(problem=text)), text


def test_a_marker_inside_a_requirement_statement_is_found():
    payload = _complete(
        requirements=[
            {
                "key": "alpha",
                "statement": "Responds fast [NEEDS CLARIFICATION: how fast?]",
                "modal": "MUST",
            }
        ]
    )
    findings = {f.code: f.where for f in check(payload)}
    assert findings["clarification_marker"] == "requirements[0].statement"


def test_every_problem_is_reported_not_just_the_first():
    """Five problems reported one at a time is five round trips."""
    payload = _payload(
        requirements=[{"key": "alpha", "statement": "x", "modal": "MUST"}],
        open_questions=[{"question": "q", "resolved": False}],
    )
    codes = _codes(payload)
    assert {
        "non_goals_empty",
        "requirement_without_criterion",
        "requirement_without_task",
        "unresolved_question",
    } <= codes


def test_a_finding_says_where_to_look():
    payload = _complete(acceptance_criteria=[])
    finding = next(f for f in check(payload) if f.code == "requirement_without_criterion")
    assert finding.where == "requirements[0]"
    assert "alpha" in finding.message


def _requirements(*keys):
    return [{"key": key, "statement": f"Requirement {key}", "modal": "MUST"} for key in keys]


def _criteria(*keys):
    return [
        {"key": f"c-{key}", "requirement": key, "given": "g", "when": "w", "then": "t"}
        for key in keys
    ]


def test_a_task_naming_five_requirements_is_proposable():
    keys = ["a", "b", "c", "d", "e"]
    payload = _complete(
        requirements=_requirements(*keys),
        acceptance_criteria=_criteria(*keys),
        tasks=[{"key": "t1", "description": "Build it", "requirements": keys}],
    )
    assert check(payload, confirmations=all_confirmed(payload)) == []


def test_a_requirement_served_by_no_task_is_still_refused():
    keys = ["a", "b", "c", "d", "e"]
    payload = _complete(
        requirements=_requirements(*keys),
        acceptance_criteria=_criteria(*keys),
        tasks=[{"key": "t1", "description": "Build it", "requirements": keys[:-1]}],
    )
    assert "requirement_without_task" in _codes(payload)


def test_the_same_document_split_into_two_and_two_proposes_cleanly():
    keys = ["a", "b", "c", "d"]
    payload = _complete(
        requirements=_requirements(*keys),
        acceptance_criteria=_criteria(*keys),
        tasks=[
            {"key": "t1", "description": "Build the first half", "requirements": ["a", "b"]},
            {"key": "t2", "description": "Build the second half", "requirements": ["c", "d"]},
        ],
    )
    assert check(payload, confirmations=all_confirmed(payload)) == []


# --- task-dependencies section 2: unresolved depends_on, cycles, unapproved imports ---


def test_an_unresolved_depends_on_key_is_reported():
    payload = _complete(
        tasks=[
            {
                "key": "t1",
                "description": "Build it",
                "requirements": ["alpha"],
                "depends_on": ["ghost"],
            }
        ]
    )
    finding = next(f for f in check(payload) if f.code == "depends_on_unresolved")
    assert finding.where == "tasks[0].depends_on[0]"
    assert "ghost" in finding.message


def test_a_depends_on_key_naming_a_declared_sibling_is_not_reported():
    keys = ["a", "b"]
    payload = _complete(
        requirements=_requirements(*keys),
        acceptance_criteria=_criteria(*keys),
        tasks=[
            {"key": "t1", "description": "First", "requirements": ["a"]},
            {"key": "t2", "description": "Second", "requirements": ["b"], "depends_on": ["t1"]},
        ],
    )
    assert "depends_on_unresolved" not in _codes(payload)


def test_a_depends_on_key_naming_an_imported_entrys_key_is_not_reported():
    payload = _complete(
        tasks=[
            {"key": "imported-1", "from": {"document": "spec/other.md", "key": "ot1"}},
            {
                "key": "t1",
                "description": "Build it",
                "requirements": ["alpha"],
                "depends_on": ["imported-1"],
            },
        ]
    )
    assert "depends_on_unresolved" not in _codes(payload)


def test_a_cycle_among_local_tasks_is_reported():
    payload = _complete(
        requirements=_requirements("a", "b"),
        acceptance_criteria=_criteria("a", "b"),
        tasks=[
            {"key": "t1", "description": "First", "requirements": ["a"], "depends_on": ["t2"]},
            {"key": "t2", "description": "Second", "requirements": ["b"], "depends_on": ["t1"]},
        ],
    )
    finding = next(f for f in check(payload) if f.code == "dependency_cycle")
    assert "t1" in finding.message
    assert "t2" in finding.message
    assert "within this document only" in finding.message


def test_a_local_task_depending_on_an_imported_entry_is_not_a_cycle():
    """An imported entry is a leaf by construction — it cannot be part of a within-document cycle."""
    payload = _complete(
        tasks=[
            {"key": "imported-1", "from": {"document": "spec/other.md", "key": "ot1"}},
            {
                "key": "t1",
                "description": "Build it",
                "requirements": ["alpha"],
                "depends_on": ["imported-1"],
            },
        ]
    )
    assert "dependency_cycle" not in _codes(payload)


def test_an_import_naming_an_unapproved_document_is_reported():
    payload = _complete(tasks=[{"key": "t1", "from": {"document": "spec/other.md", "key": "ot1"}}])
    finding = next(f for f in check(payload) if f.code == "import_not_approved")
    assert "spec/other.md" in finding.message
    assert "ot1" in finding.message


def test_an_import_naming_an_approved_document_is_not_reported():
    payload = _complete(tasks=[{"key": "t1", "from": {"document": "spec/other.md", "key": "ot1"}}])
    codes = {f.code for f in check(payload, approved_document_paths={"spec/other.md"})}
    assert "import_not_approved" not in codes


def test_a_document_with_all_three_dependency_problems_returns_all_three_findings():
    """Design D7: these are reported in `blocking`, never a submission refusal — all three survive
    together in one `check()` call, the same way five unrelated problems already do above."""
    payload = _complete(
        requirements=_requirements("a", "b"),
        acceptance_criteria=_criteria("a", "b"),
        tasks=[
            {
                "key": "t1",
                "description": "First",
                "requirements": ["a"],
                "depends_on": ["t2", "ghost"],
            },
            {"key": "t2", "description": "Second", "requirements": ["b"], "depends_on": ["t1"]},
            {"key": "t3", "from": {"document": "spec/other.md", "key": "ot1"}},
        ],
    )
    codes = _codes(payload)
    assert {"depends_on_unresolved", "dependency_cycle", "import_not_approved"} <= codes


def test_a_criterion_written_inside_its_requirement_is_named_where_it_went():
    """F502. A real agent nested its criteria under each requirement; the schema kept them, the
    check counted none, and the refusal said only that there were none. The finding has to say the
    field is not read and where criteria go."""
    payload = _complete(
        requirements=[
            {
                "key": "alpha",
                "statement": "It responds in 200ms",
                "modal": "MUST",
                "acceptance_criteria": [{"statement": "it does"}],
            }
        ],
        acceptance_criteria=[],
    )
    findings = [f for f in check(payload) if f.code == "unknown_field"]
    assert [f.where for f in findings] == ["requirements[0].acceptance_criteria"]
    assert "top-level acceptance_criteria" in findings[0].message


def test_a_roadmap_slice_whose_done_says_nothing_is_reported():
    """F502: `done: "false"` passed, and the drafting turn printed "Done when: false"."""
    payload = _payload(
        kind="roadmap",
        scope={"in_scope": ["x"], "non_goals": ["y"]},
        slices=[
            {"key": "s1", "title": "One", "intent": "i", "done": "false"},
            {"key": "s2", "title": "Two", "intent": "i", "done": "Overdue tasks are listed"},
            {"key": "s3", "title": "Three", "intent": "i", "done": "no"},
        ],
    )
    findings = [f for f in check(payload) if f.code == "slice_done_empty"]
    assert [f.where for f in findings] == ["slices[0].done", "slices[2].done"]


def test_a_boolean_done_is_refused_with_what_the_field_means():
    """The second real drive: `done: false` six times, then `"no"` once a string was demanded."""
    import pytest

    from hub.spec_payload import PayloadError

    with pytest.raises(PayloadError) as refused:
        _payload(
            kind="roadmap",
            slices=[{"key": "s1", "title": "One", "intent": "i", "done": False}],
        )
    assert "not whether it is finished" in str(refused.value)


# ---------------------------------------------------------------------------
# The acceptance drive's criterion (`specs-catch-missing-refresh-paths-...` FR-1, FR-2)
# ---------------------------------------------------------------------------


def _drive_document(drive_criterion=None, *, with_drive_task=True):
    """A change whose first task is the acceptance drive serving `drive` (which also carries a
    unit-test criterion), and one build task after it."""
    unit = {"key": "unit", "requirement": "drive", "given": "g", "when": "w", "then": "t"}
    criteria = [
        unit,
        {"key": "build-c", "requirement": "built", "given": "g", "when": "w", "then": "t"},
    ]
    if drive_criterion is not None:
        criteria.append(
            {
                "key": "the-drive",
                "requirement": "drive",
                "given": "g",
                "when": "w",
                "then": "t",
                **drive_criterion,
            }
        )
    tasks = [
        {"key": "write-drive", "description": "Write it", "requirements": ["drive"]},
        {
            "key": "build",
            "description": "Build it",
            "requirements": ["built"],
            "depends_on": ["write-drive"] if with_drive_task else [],
        },
    ]
    return _payload(
        requirements=[
            {"key": "drive", "statement": "It drives", "modal": "MUST"},
            {"key": "built", "statement": "It is built", "modal": "MUST"},
        ],
        acceptance_criteria=criteria,
        tasks=tasks,
    )


def _drive_gaps(payload):
    from hub.spec_completeness import approval_gaps

    return [
        (f.code, f.where, f.message) for f in approval_gaps(payload) if f.code.startswith("drive_")
    ]


WHERE = "a throwaway Hub on a reserved port"
IF_NOT = "report_cannot_satisfy, no retry"


def test_missing_where_warns_a_drive_task_with_no_drive_criterion_names_the_task():
    gaps = _drive_gaps(_drive_document())
    assert [(code, where) for code, where, _ in gaps] == [("drive_criterion_unmarked", "tasks[0]")]
    assert "'write-drive'" in gaps[0][2]
    assert "runs_on" in gaps[0][2] and "if_cannot_run" in gaps[0][2]


def test_missing_where_warns_names_the_criterion_and_each_missing_field():
    cases = {
        "set": WHERE,
        "missing": None,
        "whitespace": "  \t ",
    }
    for runs_name, runs in cases.items():
        for if_name, if_not in cases.items():
            fields = {"drive": True}
            if runs is not None:
                fields["runs_on"] = runs
            if if_not is not None:
                fields["if_cannot_run"] = if_not if if_name != "set" else IF_NOT
            gaps = _drive_gaps(_drive_document(fields))
            expected = []
            if runs_name != "set":
                expected.append(("drive_criterion_incomplete", "acceptance_criteria[2].runs_on"))
            if if_name != "set":
                expected.append(
                    ("drive_criterion_incomplete", "acceptance_criteria[2].if_cannot_run")
                )
            assert [(c, w) for c, w, _ in gaps] == expected, (runs_name, if_name)
            assert all("'the-drive'" in message for _, _, message in gaps)


def test_missing_where_warns_never_for_a_criterion_not_marked_drive():
    # The drive criterion is complete; the unit-test criterion beside it sets neither field.
    assert (
        _drive_gaps(_drive_document({"drive": True, "runs_on": WHERE, "if_cannot_run": IF_NOT}))
        == []
    )
    # Marked false is not marked.
    gaps = _drive_gaps(_drive_document({"drive": False}))
    assert [c for c, _, _ in gaps] == ["drive_criterion_unmarked"]


def test_missing_where_warns_draws_neither_warning_without_an_acceptance_drive_task():
    from hub.spec_completeness import approval_gaps

    payload = _drive_document({"drive": True}, with_drive_task=False)
    codes = {f.code for f in approval_gaps(payload)}
    assert "no_acceptance_drive" in codes
    assert _drive_gaps(payload) == []


def _stage_gaps(stages, sample=None, *, set_sample=True):
    fields = {"drive": True, "runs_on": WHERE, "if_cannot_run": IF_NOT, "stages": stages}
    if set_sample:
        fields["sample_every_seconds"] = sample
    return [(c, w) for c, w, _ in _drive_gaps(_drive_document(fields))]


def _stage(name, least="unset"):
    return {"name": name} if least == "unset" else {"name": name, "min_seconds": least}


def test_stage_sampling_warns():
    at = "acceptance_criteria[2]"
    unsampled, unstated = "drive_stage_unsampled", "drive_sampling_unstated"
    assert _stage_gaps([_stage("a", 0.4), _stage("b", None)], 2) == [
        (unsampled, f"{at}.stages[0]"),
        (unsampled, f"{at}.stages[1]"),
    ]
    assert _stage_gaps([_stage("a", 3), _stage("b", 2)], 1) == []
    assert _stage_gaps([_stage("a", 2)], 2) == [(unsampled, f"{at}.stages[0]")]
    assert _stage_gaps([_stage("a", 0), _stage("b", -1), _stage("c", "3")], 1) == [
        (unsampled, f"{at}.stages[0]"),
        (unsampled, f"{at}.stages[1]"),
        (unsampled, f"{at}.stages[2]"),
    ]
    assert _stage_gaps([_stage("a", 3)], 0) == [(unstated, f"{at}.sample_every_seconds")]
    assert _stage_gaps([_stage("a", 3)], set_sample=False) == [
        (unstated, f"{at}.sample_every_seconds")
    ]


def test_stage_sampling_a_stage_with_no_minimum_and_a_bool_are_not_usable():
    at = "acceptance_criteria[2]"
    assert _stage_gaps([_stage("a"), _stage("b", True)], 1) == [
        ("drive_stage_unsampled", f"{at}.stages[0]"),
        ("drive_stage_unsampled", f"{at}.stages[1]"),
    ]


def test_drive_warnings_are_gaps_never_refusals():
    from hub.spec_completeness import REFUSAL_CODES

    for code in (
        "drive_criterion_unmarked",
        "drive_criterion_incomplete",
        "drive_stage_unsampled",
        "drive_sampling_unstated",
    ):
        assert code not in REFUSAL_CODES
    # And the fields are the criterion's own: none is reported as an unknown field.
    payload = _drive_document(
        {
            "drive": True,
            "runs_on": WHERE,
            "if_cannot_run": IF_NOT,
            "stages": [_stage("a", 3)],
            "sample_every_seconds": 1,
        }
    )
    assert "unknown_field" not in _codes(payload)
