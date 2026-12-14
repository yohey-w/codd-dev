from dataclasses import replace
import json
from pathlib import Path

import pytest
import yaml

from codd import generator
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
RETAIN_DESIGN_GUIDANCE = (
    "Apply all conventions and retain the design rules, boundaries, outcomes, completion conditions, "
    "operational steps and release decisions owned here, including when to stop or recover, while referring "
    "to the test strategy for test procedures and their pass criteria without repeating them or inventing IDs."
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
    assert "enumerate ALL verifiable behaviors: every system action, state transition, or output that the requirements or recorded decisions state or necessarily imply" in prompt
    assert "takes precedence over the general verification-condition guidance above" in prompt
    assert "Declare a VB for every required outcome" in prompt
    assert "copy only the exact case_ref (owner's spec and case id joined with #) and state this document's own outcome" in prompt


def test_within_requirements_guidance_reaches_managed_prompts_only():
    from codd.generator import _WITHIN_REQUIREMENTS_GUIDANCE

    strategy = WaveArtifact(2, "test:test-strategy", "docs/test/test_strategy.md", "Test strategy", [], [])
    managed_design = _build_generation_prompt(DESIGN, [REQUIREMENTS], [], behavior_contract=True)
    legacy_design = _build_generation_prompt(DESIGN, [REQUIREMENTS], [])
    managed_strategy = _build_generation_prompt(strategy, [REQUIREMENTS], [], behavior_contract=True)
    legacy_strategy = _build_generation_prompt(strategy, [REQUIREMENTS], [])

    assert _WITHIN_REQUIREMENTS_GUIDANCE in managed_design
    assert _WITHIN_REQUIREMENTS_GUIDANCE not in legacy_design
    # The registry owner states its own counting rule instead of the design sentence.
    assert _WITHIN_REQUIREMENTS_GUIDANCE not in managed_strategy
    legacy_rule = "enumerate ALL verifiable behaviors from the dependency design documents."
    assert legacy_rule in legacy_strategy and "Declare a VB for every outcome" in legacy_strategy
    assert legacy_rule not in managed_strategy and "gets no VB row of its own" in managed_strategy
    assert "gets no VB row of its own" not in legacy_strategy


@pytest.mark.parametrize("opt_in", [{}, {"omit_verification_conditions": True}], ids=["default", "omit"])
def test_design_reconciliation_prompt_traces_verification_conditions(tmp_path, monkeypatch, opt_in):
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

    assert rewrite.draft(DESIGN, [dependency], "fake-ai", None, tmp_path, **opt_in) == after
    assert len(prompts) == 2
    for prompt in prompts:
        if opt_in:
            assert prompt.count(NO_VERIFICATION_GUIDANCE) == 1
            assert all(line not in prompt for line in VERIFICATION_GUIDANCE.splitlines())
        else:
            _assert_verification_guidance(prompt)
            assert NO_VERIFICATION_GUIDANCE not in prompt
        assert dependency.content in prompt
        assert new_rule not in prompt
        assert (
            "State provisional decisions in the body when requirements leave a choice open, and align boundary cases."
            in prompt
        )


@pytest.mark.parametrize(
    ("output", "omit"),
    [
        ("docs/requirements/import.md", False), ("docs/requirements.md", False), ("REQUIREMENTS.md", False),
        ("docs/design/import.md", True), ("docs/detailed_design/import.md", True),
        ("docs/infra/import.md", True),
        ("docs/plan/import.md", True), ("docs/governance/import.md", True), ("docs/operations/import.md", True),
        ("docs/other/import.md", False), (STRATEGY_OUTPUT, False), (REFERENCE_OUTPUT, False),
    ],
)
def test_generation_routes_verification_guidance_by_document_type(output, omit, tmp_path):
    conventions = [{"targets": ["import"], "reason": "Reject invalid records."}]
    artifact = replace(DESIGN, output=output)
    baseline = _build_generation_prompt(artifact, [REQUIREMENTS], conventions, behavior_contract=True)
    _assert_verification_guidance(baseline)
    assert NO_VERIFICATION_GUIDANCE not in baseline
    assert "and verification measure" in baseline
    prompt = _build_generation_prompt(
        artifact, [REQUIREMENTS], conventions, behavior_contract=True,
        omit_verification_conditions=generator._omit_verification_conditions(tmp_path, {}, output),
    )

    if omit:
        assert prompt.count(NO_VERIFICATION_GUIDANCE) == 1
        assert all(line not in prompt for line in VERIFICATION_GUIDANCE.splitlines())
        expected = NO_VERIFICATION_GUIDANCE
        if output in {"docs/infra/import.md", "docs/operations/import.md"}:
            expected += "\n" + RETAIN_DESIGN_GUIDANCE
        assert prompt == baseline.replace(VERIFICATION_GUIDANCE, expected).replace(
            " and verification measure", "",
        )
    else:
        assert prompt == baseline
    assert prompt.count(REQUIREMENTS_VB_GUIDANCE) == (1 if output == STRATEGY_OUTPUT else 0)
    assert "Reject invalid records." in prompt


@pytest.mark.parametrize("section", ["acceptance_evidence", "requirement_reconciliation", "test_coverage"])
@pytest.mark.parametrize("pin", ["docs/design/../design/import.md", "docs/design", STRATEGY_OUTPUT])
@pytest.mark.parametrize("on_disk", [False, True], ids=["pending", "existing"])
def test_configured_evidence_controls_generation_guidance(tmp_path, monkeypatch, section, pin, on_disk):
    config_path = tmp_path / "codd/codd.yaml"
    config_path.parent.mkdir()
    config_path.write_text(yaml.safe_dump({
        "generate": {"design_consistency": False},
        "wave_config": {"1": [{"node_id": DESIGN.node_id, "output": DESIGN.output, "title": DESIGN.title}]},
        section: {"docs": [pin]},
    }), encoding="utf-8")
    output = tmp_path / DESIGN.output
    body = "## Overview\n\nAn empty import succeeds.\n"
    if on_disk:
        output.parent.mkdir(parents=True)
        output.write_text(body, encoding="utf-8")
    prompts = []

    def fake_invoke(command, prompt):
        assert command == "fake-ai"
        prompts.append(prompt)
        return body

    monkeypatch.setattr(generator, "_invoke_ai_command", fake_invoke)
    [result] = generator.generate_wave(tmp_path, 1, force=True, ai_command="fake-ai")

    assert result.status == "generated"
    assert prompts
    for prompt in prompts:
        if pin == STRATEGY_OUTPUT:
            assert prompt.count(NO_VERIFICATION_GUIDANCE) == 1
            assert all(line not in prompt for line in VERIFICATION_GUIDANCE.splitlines())
        else:
            _assert_verification_guidance(prompt)
            assert NO_VERIFICATION_GUIDANCE not in prompt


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


@pytest.mark.parametrize("reader", ["requirement_reconciliation", "vb_references"])
@pytest.mark.parametrize("on_disk", [False, True], ids=["pending", "existing"])
def test_pinning_one_reader_keeps_verification_guidance_for_the_other(tmp_path, reader, on_disk):
    output = "docs/infra/import.md"
    target = tmp_path / output
    target.parent.mkdir(parents=True)
    if on_disk:
        target.write_text("# Import\n", encoding="utf-8")
    if reader == "requirement_reconciliation":
        config = {
            "acceptance_evidence": {"docs": ["docs/requirements.md"]},
            "requirement_reconciliation": {"docs": [output]},
        }
    else:
        config = {"test_coverage": {"docs": [STRATEGY_OUTPUT]}}
        alias = tmp_path / REFERENCE_OUTPUT
        alias.parent.mkdir()
        alias.symlink_to(target)
    assert not generator._omit_verification_conditions(tmp_path, config, output)


def test_documents_the_readers_reach_keep_verification_guidance(tmp_path):
    design = tmp_path / "docs/design/import.md"
    design.parent.mkdir(parents=True)
    design.write_text("# Import\n", encoding="utf-8")
    assert generator._omit_verification_conditions(tmp_path, {}, "docs/design/import.md")

    # A default requirement location that is the same file under another name.
    (tmp_path / "docs/requirements.md").symlink_to("design/import.md")
    assert not generator._omit_verification_conditions(tmp_path, {}, "docs/design/import.md")
    (tmp_path / "docs/requirements.md").unlink()

    # A pinned document that shares the file through a hard link.
    (tmp_path / "vault").mkdir()
    (tmp_path / "vault/evidence.md").hardlink_to(design)
    pinned = {"test_coverage": {"docs": ["vault/evidence.md"]}}
    assert not generator._omit_verification_conditions(tmp_path, pinned, "docs/design/import.md")

    # Settings the readers cannot load leave the original guidance in place.
    unreadable = {"acceptance_evidence": {"enabled": False, "max_findings": float("inf")}}
    assert not generator._omit_verification_conditions(tmp_path, unreadable, "docs/design/import.md")
