"""Trace explicit design obligations through the canonical VB table and its markers."""

import pytest

from codd import generator
from codd.greenfield.pipeline import GreenfieldPipeline, StageError, _enforce_stage_coverage_gate
from codd.project_types import resolve_layout_profile
from codd.verifiable_behavior_audit import (
    build_vb_coverage_audit,
    collect_declared_vb_ids,
    render_vb_contract,
    run_implement_coverage_gate,
    validate_vb_registry_completeness,
)


OWNER = "docs/design/compute.md"
STRATEGY = "docs/test/test_strategy.md"
DESIGN = """---
codd:
  type: design
  node_id: design:compute
---
```yaml
operation_flow:
  operations:
  - id: add
    dod_obligations:
    - {id: sum.ok, text: Add both operands.}
    - {id: sum.sign, text: Preserve the sign.}
```
"""
ROWS = (
    "| VB | Behavior | Scenario | Obligations |\n"
    "| --- | --- | --- | --- |\n"
    "| VB-01 | Add positive numbers | S1 `obligation=sum.ok` | |\n"
    "| VB-02 | Add negative numbers | S2 | obligation=sum.ok obligation=sum.sign |\n"
)
BLOCKED = "# codd: blocked vb=VB-01 reason=external\n"
SECOND_BLOCKED = "# codd: blocked vb=VB-02 reason=external\n"
COVERED = (
    "from calc import add\n\n"
    "# codd: covers vb=VB-02\n"
    "def test_sum():\n"
    "    result = add(-3, 1)\n"
    "    assert result == -2\n"
)


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")


@pytest.fixture
def project(tmp_path):
    _write(tmp_path / OWNER, DESIGN)
    _write(tmp_path / STRATEGY, ROWS)
    return tmp_path


def _stage(project, messages, **kwargs):
    profile = resolve_layout_profile(language="python", project_name="calc", project_root=project)
    _enforce_stage_coverage_gate(
        project, coverage_gate=True, echo=messages.append, authenticity_profile=profile, **kwargs,
    )


def test_only_canonical_prompt_requests_dod_references():
    def prompt(node_id, output):
        doc = generator.WaveArtifact(1, node_id, output, "Tests", [], [])
        return generator._build_generation_prompt(doc, [], [])

    rule = next(line for line in prompt("test:test-strategy", STRATEGY).splitlines() if "obligation=<id>" in line)
    assert "dod_obligations" in rule and "scenario" in rule and "multiple VB rows" in rule
    assert "obligation=<id>" not in prompt("test:acceptance", "docs/test/acceptance.md")


def test_all_dod_ids_referenced(project):
    assert validate_vb_registry_completeness(project) == []
    contract = render_vb_contract(collect_declared_vb_ids(project))
    first, second = [line for line in contract.splitlines() if line.startswith("   - VB-")]
    assert "sum.ok" in first and "sum.sign" not in first
    assert "sum.ok" in second and "sum.sign" in second
    assert "codd: dod" not in contract


def test_only_planned_owner_supplies_dod_ids(project):
    # Legacy metadata and the modern body declaration have the same authority.
    _write(project / OWNER, (
        "---\ncodd:\n  operation_flow:\n    operations:\n"
        "    - id: add\n      dod_obligations: {sum.ok: Add, sum.sign: Sign}\n---\n"
    ))
    _write(project / "docs/design/other.md", DESIGN.replace("sum.ok", "other.id"))
    config = {"wave_config": {"1": [{"output": OWNER, "owns_operation_flow": True}]}}
    assert validate_vb_registry_completeness(project, config) == []
    _write(project / STRATEGY, ROWS.replace("obligation=sum.sign", ""))
    [issue] = validate_vb_registry_completeness(project, config)
    assert issue.obligation_id == "sum.sign" and OWNER in issue.message


def test_missing_dod_id_reaches_repair(project, monkeypatch):
    _write(project / "codd/codd.yaml", f"""\
project: {{name: calc, language: python}}
ai_command: fake-test-author
wave_config:
  "1":
  - node_id: design:compute
    output: {OWNER}
    title: Compute
  "2":
  - node_id: test:test-strategy
    output: {STRATEGY}
    title: Test Strategy
    depends_on: ["design:compute"]
""")
    # The description, examples and a reference-only document cannot fill a gap.
    _write(project / STRATEGY, (
        "| VB-01 | obligation=sum.sign | S1 obligation=sum.ok |\n"
        "```\n| VB-02 | Example | obligation=sum.sign |\n```\n"
    ))
    _write(project / "docs/test/other.md", "| AC-1 | VB-01 | obligation=sum.sign |\n")
    [issue] = validate_vb_registry_completeness(project)
    assert issue.severity == "error" and issue.obligation_id == "sum.sign"
    assert issue.source_doc == STRATEGY and OWNER in issue.message
    assert "sum.sign" in issue.message and "sum.ok" not in issue.message
    calls = []

    def repair(command, prompt):
        assert command == "fake-test-author"
        calls.append(prompt)
        return (
            "# Test Strategy\n\n## Traceability\n\n" + ROWS
            + "\n```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n"
        )

    monkeypatch.setattr(generator, "_invoke_ai_command", repair)
    GreenfieldPipeline()._enforce_generate_vb_registry_gate(project, {})
    [prompt] = calls
    assert issue.message in prompt and f"Rewrite ONLY {STRATEGY}" in prompt
    assert "Preserve the sign." in prompt
    assert (project / OWNER).read_text() == DESIGN
    assert validate_vb_registry_completeness(project) == []


def test_repair_targets_the_audited_strategy(tmp_path, monkeypatch):
    target = "docs/test/nested/test_strategy.md"
    _write(tmp_path / OWNER, DESIGN)
    _write(tmp_path / target, ROWS.replace("obligation=sum.sign", ""))

    def repair(root, *, output_path, feedback, **kwargs):
        assert output_path == target and f"Rewrite ONLY {target}" in feedback
        _write(root / output_path, ROWS)

    monkeypatch.setattr(generator, "regenerate_artifact", repair)
    GreenfieldPipeline()._enforce_generate_vb_registry_gate(tmp_path, {})
    assert (tmp_path / target).read_text() == ROWS


def test_unknown_dod_id_reaches_repair_limit(project, monkeypatch):
    _write(project / STRATEGY, ROWS + "| VB-03 | Another sum | S3 obligation=sum.ok.extra |\n")
    [issue] = validate_vb_registry_completeness(project)
    assert issue.severity == "error" and issue.vb_id == "VB-03"
    assert "sum.ok.extra" in issue.message and "VB-03" in issue.message
    calls = []
    monkeypatch.setattr(generator, "regenerate_artifact", lambda root, **kw: calls.append(kw["feedback"]))
    with pytest.raises(StageError, match="sum.ok.extra"):
        GreenfieldPipeline(max_repair_attempts=1)._enforce_generate_vb_registry_gate(project, {})
    assert len(calls) == 1 and issue.message in calls[0]


@pytest.mark.parametrize(("second", "covered"), [
    pytest.param(SECOND_BLOCKED, False, id="blocked"),
    pytest.param(SECOND_BLOCKED + COVERED, False, id="conflict"),
    pytest.param(COVERED, True, id="covered"),
])
def test_dod_needs_one_covered_vb(project, second, covered):
    _write(project / "calc.py", "def add(a, b):\n    return a + b\n")
    _write(project / "tests/test_calc.py", BLOCKED + second)
    messages = []
    assert run_implement_coverage_gate(
        project, design_node=None, output_paths=["tests/"], echo=messages.append,
    ) is covered
    if covered:
        _stage(project, messages)
        assert any("marker authenticity OK (0 file(s) stage-1-only)" in line for line in messages)
    else:
        assert any("sum.ok" in line and "VB-01" in line and "VB-02" in line for line in messages)
        assert any("sum.sign" in line and "VB-02" in line for line in messages)
        with pytest.raises(StageError, match="coverage gate failed"):
            _stage(project, messages)


def test_dod_cannot_become_blocked_during_authenticity_rework(project):
    test = project / "tests/test_calc.py"
    _write(test, BLOCKED + COVERED.replace("assert result == -2", "pass"))
    messages = []

    def repair(feedback, scope, rows):
        _write(test, BLOCKED + SECOND_BLOCKED)

    with pytest.raises(StageError, match="coverage gate failed"):
        _stage(project, messages, rerun=repair, scope_resolver=lambda docs: None)
    assert any("sum.sign" in line for line in messages)


def test_covered_dod_does_not_excuse_an_uncovered_vb(project):
    _write(project / "tests/test_calc.py", COVERED)
    assert not run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])


def test_covered_vb_only_satisfies_its_own_obligations(project):
    _write(project / "tests/test_calc.py", SECOND_BLOCKED + COVERED.replace("VB-02", "VB-01"))
    messages = []
    assert not run_implement_coverage_gate(
        project, design_node=None, output_paths=["tests/"], echo=messages.append,
    )
    assert "sum.sign" in "\n".join(messages) and "sum.ok" not in "\n".join(messages)


@pytest.mark.parametrize("pin", [False, True])
def test_dod_links_survive_vb_deduplication_and_doc_pin(project, pin):
    other = "docs/test/other.md"
    _write(project / other, "| VB-1 | Add positive numbers | S1 |\n| VB-2 | Add negative numbers | S2 |\n")
    config = {"test_coverage": {"docs": [other]}} if pin else {}
    _write(project / "tests/test_calc.py", BLOCKED + SECOND_BLOCKED)
    assert validate_vb_registry_completeness(project, config) == []
    assert "sum.sign" in render_vb_contract(collect_declared_vb_ids(project, config=config))
    assert not run_implement_coverage_gate(project, config=config, design_node=None, output_paths=["tests/"])


def test_pin_cannot_hide_all_blocked_references(project):
    _write(project / "tests/test_calc.py", BLOCKED + SECOND_BLOCKED)
    config = {"test_coverage": {"docs": ["docs/test/other.md"]}}
    assert not run_implement_coverage_gate(project, config=config, design_node=None, output_paths=["tests/"])


def test_no_explicit_dod_ids_keeps_existing_verdicts(project):
    _write(project / OWNER, DESIGN.replace("id: sum.ok, ", "").replace("id: sum.sign, ", ""))
    _write(project / "docs/design/other.md", "---\ndate: 2026-02-31\n---\n")
    _write(project / STRATEGY, "| VB-01 | Add | S1 obligation=sum.ok |\n")
    assert validate_vb_registry_completeness(project) == []
    assert "sum.ok" not in render_vb_contract(collect_declared_vb_ids(project))
    _write(project / "tests/test_calc.py", BLOCKED)
    assert build_vb_coverage_audit(project).rows[0].coverage_status == "blocked"
    assert run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])
    _write(project / "tests/test_calc.py", "")
    assert not run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])
