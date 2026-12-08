from dataclasses import replace
import json
from pathlib import Path

import pytest

from codd.elicit.decisions import _decision_prompt
from codd.elicit.finding import Finding
from codd.generator import DependencyDocument, WaveArtifact, _DesignRewrite, _build_generation_prompt

from tests.test_design_consistency import _block, _document


REQUIREMENT = "The importer validates 500 input records within 2 seconds."
REQUIREMENTS = DependencyDocument("req:import", Path("docs/requirements/import.md"), REQUIREMENT)
DESIGN = WaveArtifact(1, "design:import", "docs/design/import.md", "Record import", [], [])
VERIFICATION_GUIDANCE = (
    "Base each mandatory verification condition only on a stated requirement, a recorded decision "
    "(provisional or human-confirmed, including provisional decisions stated in this document's body), "
    "or a design document this document depends on, and keep incidental setup choices such as how test data "
    "is created out of the pass criteria.\n"
    "Cover every behavior defined by those sources, including boundary cases, using the smallest sufficient "
    "evidence under the stated conditions and applying the existing scope, coverage, and boundary guidance "
    "within those conditions."
)
NO_VERIFICATION_GUIDANCE = (
    "Do not write verification conditions or test viewpoints in this document because they belong "
    "in the test strategy's verifiable-behavior table."
)
REQUIREMENTS_VB_GUIDANCE = (
    "Also enumerate verifiable behaviors directly from the requirements documents, including requirements "
    "that no dependency design document covers."
)
STRATEGY_OUTPUT = "docs/test/test_strategy.md"
REFERENCE_OUTPUT = "docs/test/acceptance_criteria.md"


def _assert_verification_guidance(prompt):
    assert prompt.count(VERIFICATION_GUIDANCE) == 1
    assert (
        "Trace each mandatory verification condition to a stated requirement or a previously recorded decision"
        not in prompt
    )
    assert "Cover every required behavior with the smallest sufficient evidence" not in prompt


def test_provisional_decision_prompt_uses_minimal_verification_conditions():
    finding = Finding(
        id="import-verification",
        kind="coverage_gap",
        severity="medium",
        question="How many workers should run concurrently in the performance check?",
        related_requirement_ids=[REQUIREMENTS.node_id],
    )

    prompt = _decision_prompt(REQUIREMENT, {finding.id: finding}, [], {})
    instructions, _ = prompt.split("Requirements and existing decisions:\n", 1)

    assert (
        "Do not add acceptance conditions absent from the requirements, such as concurrent participants "
        "or sessions, operation scope, durations, or data volumes. "
        "Choose the smallest sufficient check that demonstrates the stated target under the stated conditions, "
        "and use the smallest conditions consistent with the requirements wherever they leave a choice open."
    ) in instructions
    assert "If a choice cannot be made, use status 'undecided' with an empty decision" in instructions
    assert instructions.count("undecided") == 1


def test_design_generation_prompt_traces_verification_conditions():
    strategy = WaveArtifact(2, "test:test-strategy", "docs/test/test_strategy.md", "Test strategy", [], [])
    boundary = "The importer accepts a file with a header and no rows."
    dependency = DependencyDocument(DESIGN.node_id, Path(DESIGN.output), boundary)
    prompt = _build_generation_prompt(strategy, [REQUIREMENTS, dependency], [], behavior_contract=True)

    _assert_verification_guidance(prompt)
    assert boundary in prompt
    assert "enumerate ALL verifiable behaviors from the dependency design documents" in prompt
    assert "Copy the owner's exact spec id, surface name, input and conditions" in prompt


def test_design_reconciliation_prompt_traces_verification_conditions(tmp_path, monkeypatch):
    dependency = DependencyDocument(
        "design:parser", Path("docs/design/parser.md"), "The parser reports only whether it accepted the file."
    )
    old_rule = "Import shows the parser's reason on rejection."
    new_rule = "Provisional decision: Show a generic error on rejection."
    before = _document(old_rule, _block(old_rule, "reject", owner=True))
    after = _document(new_rule, _block(new_rule, "reject", owner=True))
    rewrite = _DesignRewrite(
        before,
        "The parser does not provide a detailed rejection reason.",
        requirements=(REQUIREMENTS,),
    )
    changed_lines = [
        number
        for number, (old, new) in enumerate(zip(before.splitlines(), after.splitlines(), strict=True), 1)
        if old != new
    ]
    prompts = []

    def fake_invoke(_command, prompt):
        prompts.append(prompt)
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"replace_lines": changed_lines, "insert_after": []})
        return after

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake_invoke)

    assert rewrite.draft(DESIGN, [dependency], "fake-ai", None, tmp_path) == after
    assert len(prompts) == 2
    for prompt in prompts:
        assert prompt.count(NO_VERIFICATION_GUIDANCE) == 1
        assert all(line not in prompt for line in VERIFICATION_GUIDANCE.splitlines())
        assert dependency.content in prompt
        assert new_rule not in prompt
        assert (
            "State provisional decisions in the body when requirements leave a choice open, and align boundary cases."
            in prompt
        )


@pytest.mark.parametrize(
    "output",
    [
        "docs/requirements/import.md", "docs/design/import.md", "docs/detailed_design/import.md",
        "docs/plan/import.md", "docs/governance/import.md", "docs/operations/import.md", "docs/other/import.md",
        STRATEGY_OUTPUT, REFERENCE_OUTPUT,
    ],
)
def test_generation_routes_verification_guidance_by_document_type(output):
    conventions = [{"targets": ["import"], "reason": "Reject invalid records."}]
    prompt = _build_generation_prompt(replace(DESIGN, output=output), [REQUIREMENTS], conventions, behavior_contract=True)

    expected = "give the local concrete design or cite its owning section"
    if output in {STRATEGY_OUTPUT, REFERENCE_OUTPUT, "docs/requirements/import.md"}:
        _assert_verification_guidance(prompt)
        assert NO_VERIFICATION_GUIDANCE not in prompt
        expected = "give the local concrete design and verification measure or cite its owning section"
    else:
        assert prompt.count(NO_VERIFICATION_GUIDANCE) == 1
        assert all(line not in prompt for line in VERIFICATION_GUIDANCE.splitlines())
        assert "and verification measure" not in prompt
    assert expected in prompt
    assert prompt.count(REQUIREMENTS_VB_GUIDANCE) == (1 if output == STRATEGY_OUTPUT else 0)
    assert "Reject invalid records." in prompt


@pytest.mark.parametrize("output", [STRATEGY_OUTPUT, REFERENCE_OUTPUT])
def test_test_document_reconciliation_keeps_verification_guidance(output, tmp_path, monkeypatch):
    rule = "An import with no records succeeds."
    before = _document(f"Pending review.\n{rule}", _block(rule, "accept"))
    after = before.replace("Pending review.", "Reviewed.")
    review_line = before.splitlines().index("Pending review.") + 1
    prompts = []

    def fake_invoke(_command, prompt):
        prompts.append(prompt)
        if prompt.startswith("Select reconciliation edit locations"):
            return json.dumps({"replace_lines": [review_line], "insert_after": []})
        return after

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake_invoke)
    rewrite = _DesignRewrite(before, "Confirm the result for empty input.")

    assert rewrite.draft(replace(DESIGN, output=output), [REQUIREMENTS], "fake-ai", None, tmp_path) == after
    assert len(prompts) == 2
    for prompt in prompts:
        _assert_verification_guidance(prompt)
        assert NO_VERIFICATION_GUIDANCE not in prompt
        assert REQUIREMENTS_VB_GUIDANCE not in prompt
