from dataclasses import replace
from hashlib import sha256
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
SCOPE = {"project_scope": "Define record import validation."}
SCOPED_DESIGN = replace(DESIGN, required_artifact_id="design:record_import", required_artifact_scope=SCOPE)
STRATEGY = WaveArtifact(2, "test:test-strategy", "docs/test/test_strategy.md", "Test strategy", [], [])
SCOPED_STRATEGY = replace(STRATEGY, required_artifact_id="test:test_strategy", required_artifact_scope=SCOPE)
IMPORT_DESIGN = DependencyDocument(
    DESIGN.node_id, Path(DESIGN.output), "The importer accepts a file with a header and no rows."
)
VERIFICATION_BASIS = (
    "Base each mandatory verification condition only on a stated requirement, a recorded decision "
    "(provisional or human-confirmed, including provisional decisions stated in this document's body), "
    "or a design document this document depends on, and keep incidental setup choices such as how test data "
    "is created out of the pass criteria."
)
VERIFICATION_GUIDANCE = (
    f"{VERIFICATION_BASIS}\n"
    "Cover every behavior defined by those sources, including boundary cases, using the smallest sufficient "
    "evidence under the stated conditions and applying the existing scope, coverage, and boundary guidance "
    "within those conditions."
)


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
    prompt = _build_generation_prompt(STRATEGY, [REQUIREMENTS, IMPORT_DESIGN], [], behavior_contract=True)

    _assert_verification_guidance(prompt)
    assert IMPORT_DESIGN.content in prompt
    assert "enumerate ALL verifiable behaviors from the dependency design documents" in prompt
    assert "Copy the owner's exact spec id, surface name, input and conditions" in prompt


@pytest.mark.parametrize("output", [
    "docs/design/import.md", "docs/detailed_design/import.md", "docs/test/import_validation.md",
])
def test_scoped_generation_prompt_limits_content_to_owned_scope(output):
    artifact = replace(SCOPED_DESIGN, output=output)
    prompt = _build_generation_prompt(artifact, [REQUIREMENTS], [], behavior_contract=True)

    dependency_guidance = (
        "Use the dependency documents below as context for facts and existing decisions, and write a complete "
        "Markdown document body for what this document owns. Decide everything inside this document's scope that "
        "the requirements and dependency documents call for, including what a dependency document needs from "
        "this scope without defining it. Do not restate what a dependency document already "
        "defines; cite its section or specification id and state only what this document adds or decides."
    )
    verification = (
        "State verification only for the behavior this document owns, including its boundary cases, using the "
        "smallest sufficient evidence under the stated conditions. For behavior that another document owns, "
        "cite that owner's section or specification id; do not restate its rules, cases or verification. "
        "The test strategy enumerates every verifiable behavior."
    )
    questions = (
        "Open Questions: list only questions this document owns. If a dependency document already reports a "
        "question, cite it instead of repeating it."
    )
    for line in (dependency_guidance, VERIFICATION_BASIS, verification, questions):
        assert prompt.count(line) == 1
    assert f"{VERIFICATION_BASIS}\n{verification}\n{questions}\nUse concrete tool names," in prompt
    assert "synthesize them" not in prompt
    assert "Cover every behavior defined by those sources" not in prompt


# Prompt hashes captured from main 63222bb with these synthetic inputs.
@pytest.mark.parametrize(("artifact", "expected"), [
    pytest.param(DESIGN, "8d27469847ba3e5d43374462d5f494d4ac79ab92117ae3116cf3ea4f67120537", id="unscoped-design"),
    pytest.param(
        replace(DESIGN, required_artifact_scope={}),
        "8d27469847ba3e5d43374462d5f494d4ac79ab92117ae3116cf3ea4f67120537", id="empty-design-scope",
    ),
    pytest.param(
        replace(DESIGN, node_id="plan:import", output="docs/plan/import.md"),
        "0bdbe1e6432d87a6a05622d7c7940594001535c10c982c23b656866f552c890e", id="unscoped-plan",
    ),
    pytest.param(STRATEGY, "2d3ccaea1ea8b9edb1e264e55573cf1ba8647ac573fd257feab2542db4c5af8a", id="unscoped-strategy"),
    pytest.param(
        replace(SCOPED_STRATEGY, node_id="test:import-verification"),
        "3d573b96604b6f48c32f45f0ea175cc1260925c8d55cd6e73250c611385e4c38", id="scoped-strategy-by-path",
    ),
    pytest.param(
        replace(SCOPED_STRATEGY, output="docs/test/import_verification.md"),
        "16b8ab9931a95a825d90f7772903798bf83fb874b3552507887dfb3682bde78a", id="scoped-strategy-by-node",
    ),
])
def test_out_of_scope_generation_prompt_matches_main(artifact, expected):
    dependencies = [REQUIREMENTS, IMPORT_DESIGN] if artifact.output.startswith("docs/test/") else [REQUIREMENTS]
    prompt = _build_generation_prompt(artifact, dependencies, [], behavior_contract=True)

    assert sha256(prompt.encode("utf-8")).hexdigest() == expected


@pytest.mark.parametrize(("artifact", "draft_hash"), [
    pytest.param(DESIGN, "796fd8f6a1ecd80dd36f6853aa61f5877e833c075a6fe8618a9088eb1a97698b", id="unscoped"),
    pytest.param(SCOPED_DESIGN, "784deca5c2f0b51884f5cafa4fe3b63873c70562d1a6f2d55a874d39eafe2781", id="scoped"),
])
def test_design_reconciliation_prompt_traces_verification_conditions(tmp_path, monkeypatch, artifact, draft_hash):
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

    assert rewrite.draft(artifact, [dependency], "fake-ai", None, tmp_path) == after
    assert len(prompts) == 2
    assert [sha256(prompt.encode("utf-8")).hexdigest() for prompt in prompts] == [
        "404f87cc1140e61917400241a24ecacc0bd6f2d8b9e38ad7102f9fba4836a6e6",
        draft_hash,
    ]
    for prompt in prompts:
        _assert_verification_guidance(prompt)
        assert dependency.content in prompt
        assert new_rule not in prompt
        assert (
            "State provisional decisions in the body when requirements leave a choice open, and align boundary cases."
            in prompt
        )
