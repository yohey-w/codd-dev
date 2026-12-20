"""Scenario names and obligation lists share one cell in the canonical VB table."""

import pytest

from codd import generator
from codd.greenfield.pipeline import GreenfieldPipeline
from codd.verifiable_behavior_audit import collect_declared_vb_ids, validate_vb_registry_completeness


OWNER = "docs/design/parcel.md"
STRATEGY = "docs/test/test_strategy.md"
EXAMPLE = "Pack `obligation=a, b` <br> Ship `obligation=c`"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


def _design(obligations):
    return f"""\
```yaml
operation_flow:
  operations:
  - id: dispatch
    dod_obligations: {obligations}
```
"""


@pytest.fixture
def project(tmp_path):
    _write(tmp_path / OWNER, _design("{a: Weigh the parcel, b: Seal the parcel, c: Track the parcel}"))
    _write(tmp_path / "codd/codd.yaml", f"""\
project: {{name: parcel, language: python}}
ai_command: fake-author
wave_config:
  1:
  - node_id: design:parcel
    output: {OWNER}
    title: Dispatch
  2:
  - node_id: test:test-strategy
    output: {STRATEGY}
    title: Test Strategy
    depends_on: ["design:parcel"]
  3:
  - node_id: test:acceptance
    output: docs/test/acceptance.md
    title: Acceptance
    depends_on: ["design:parcel"]
""")
    return tmp_path


def _strategy(cell):
    return (
        "# Test Strategy\n\n## Traceability\n\n"
        "| VB | Behavior | Scenarios |\n| --- | --- | --- |\n"
        f"| VB-PARCEL | Dispatch a parcel | {cell} |\n\n"
        "```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n"
    )


@pytest.mark.parametrize("comma", [",", "、", "，"])
def test_comma_continues_the_id_list_even_before_a_scenario_name(project, comma):
    cell = f"Pack `obligation=a{comma} b`{comma} Ship `obligation=c`"
    _write(project / STRATEGY, _strategy(cell))
    [issue] = validate_vb_registry_completeness(project)
    assert (issue.kind, issue.severity, issue.vb_id, issue.obligation_id) == (
        "unknown_dod_reference", "error", "VB-PARCEL", "Ship",
    )
    assert collect_declared_vb_ids(project)[0].obligation_ids == ("a", "b", "c")


def test_unlabelled_typo_still_reports_both_unknown_and_missing_ids(project):
    _write(project / STRATEGY, _strategy("Pack obligation=a, b Ship obligation=c"))
    assert validate_vb_registry_completeness(project) == []
    _write(project / STRATEGY, _strategy("Pack obligation=a, B Ship obligation=c"))
    issues = validate_vb_registry_completeness(project)
    assert sorted((i.kind, i.obligation_id, i.severity) for i in issues) == [
        ("missing_dod_reference", "b", "error"),
        ("unknown_dod_reference", "B", "error"),
    ]
    assert collect_declared_vb_ids(project)[0].obligation_ids == ("a", "c")


def test_scenario_guidance_reaches_first_draft_and_registry_repair(project, monkeypatch):
    prompts = []
    ambiguous = "Pack `obligation=a, b`, Ship `obligation=c`"

    def author(command, prompt):
        prompts.append(prompt)
        return _strategy(ambiguous if len(prompts) == 1 else EXAMPLE)

    monkeypatch.setattr(generator, "_invoke_ai_command", author)
    generator.generate_wave(project, 2)
    [issue] = validate_vb_registry_completeness(project)
    GreenfieldPipeline()._enforce_generate_vb_registry_gate(project, {})

    first, repair = prompts
    assert issue.message in repair and ambiguous in repair
    assert f"Rewrite ONLY {STRATEGY}" in repair
    for prompt in (first, repair):
        [rule] = [line for line in prompt.splitlines() if "obligation=<id>" in line]
        assert "even without `obligation=`" in rule
        assert "whitespace or <br>" in rule and "next scenario name, never a comma" in rule
        assert EXAMPLE in rule and prompt.count(EXAMPLE) == 1
    assert validate_vb_registry_completeness(project) == []
    [row] = collect_declared_vb_ids(project)
    assert row.declared_scenarios == EXAMPLE
    assert row.obligation_ids == ("a", "b", "c")


def test_guidance_excludes_reference_docs_and_designs_without_explicit_ids(project, monkeypatch):
    prompts = []

    def author(command, prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return "# Acceptance\n\n## Dispatch\n\nCheck parcel tracking after shipment.\n"
        return _strategy("Pack and ship")

    monkeypatch.setattr(generator, "_invoke_ai_command", author)
    generator.generate_wave(project, 3)
    _write(project / OWNER, _design("[Track the parcel]"))
    generator.generate_wave(project, 2)
    reference, no_ids = prompts
    assert "REFERENCE-ONLY" in reference and "CANONICAL" in no_ids
    for prompt in prompts:
        assert "obligation=<id>" not in prompt and EXAMPLE not in prompt
