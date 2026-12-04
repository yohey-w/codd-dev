from pathlib import Path

from codd.elicit.decisions import _decision_prompt
from codd.elicit.finding import Finding
from codd.generator import DependencyDocument, WaveArtifact, _DesignRewrite, _build_generation_prompt


REQUIREMENT = "The importer validates 500 input records within 2 seconds."
REQUIREMENTS = DependencyDocument("req:import", Path("docs/requirements/import.md"), REQUIREMENT)
DESIGN = WaveArtifact(1, "design:import", "docs/design/import.md", "Record import", [], [])
VERIFICATION_GUIDANCE = (
    "Trace each mandatory verification condition to a stated requirement or a previously recorded decision "
    "(provisional or human-confirmed), keeping incidental setup choices such as how test data is created "
    "out of the pass criteria.\n"
    "Cover every required behavior with the smallest sufficient evidence under the stated conditions, "
    "applying the existing scope, coverage, and boundary guidance within those conditions."
)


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
    prompt = _build_generation_prompt(DESIGN, [REQUIREMENTS], [])

    assert VERIFICATION_GUIDANCE in prompt


def test_design_reconciliation_prompt_traces_verification_conditions(tmp_path, monkeypatch):
    heading = "# Record import\n\n## Overview\n\n"
    before = heading + "The import check requires 20 concurrent workers.\n"
    after = heading + REQUIREMENT + "\n"
    rewrite = _DesignRewrite(
        before,
        "The import check adds a worker count absent from the requirements.",
        scope=({5}, set()),
        requirements=(REQUIREMENTS,),
    )
    prompts = []

    def fake_invoke(_command, prompt):
        prompts.append(prompt)
        return after

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake_invoke)

    assert rewrite.draft(DESIGN, [], "fake-ai", None, tmp_path) == after
    assert len(prompts) == 1
    assert VERIFICATION_GUIDANCE in prompts[0]
