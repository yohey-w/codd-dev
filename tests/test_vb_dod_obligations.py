"""Trace explicit design obligations through the canonical VB table and its markers."""

from dataclasses import asdict
from types import SimpleNamespace
import warnings

import pytest

from codd import generator, implement_oracle, implementer
from codd.design_consistency import validate_document_role
from codd.greenfield import pipeline, test_rederivation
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
    assert 'obligation="two words"' in rule and "standalone" in rule and r"\|" in rule
    assert "obligation=a, b" in rule and "plain text" in rule and "<br>" in rule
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


@pytest.mark.parametrize("dependencies", ['["design:compute"]', '["design:caller"]', '[]'],
                         ids=["direct", "indirect", "none"])
def test_missing_dod_id_reaches_repair(project, monkeypatch, dependencies):
    _write(project / "docs/design/caller.md", "# Caller\n")
    _write(project / "codd/codd.yaml", f"""\
project: {{name: calc, language: python}}
ai_command: fake-test-author
wave_config:
  "1":
  - node_id: design:compute
    output: {OWNER}
    title: Compute
  - node_id: design:caller
    output: docs/design/caller.md
    title: Caller
    depends_on: ["design:compute"]
  "2":
  - node_id: test:test-strategy
    output: {STRATEGY}
    title: Test Strategy
    depends_on: {dependencies}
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
        rows = ROWS if "Preserve the sign." in prompt else ROWS.replace("obligation=sum.sign", "")
        return (
            "# Test Strategy\n\n## Traceability\n\n" + rows
            + "\n```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n"
        )

    monkeypatch.setattr(generator, "_invoke_ai_command", repair)
    GreenfieldPipeline()._enforce_generate_vb_registry_gate(project, {})
    [prompt] = calls
    assert issue.message in prompt and f"Rewrite ONLY {STRATEGY}" in prompt
    assert "Preserve the sign." in prompt
    feedback = prompt.split("--- REVIEW FEEDBACK", 1)[1]
    assert "| VB-01 | obligation=sum.sign | S1 obligation=sum.ok |" in feedback
    assert "| VB-02 | Example |" not in feedback
    if "design:compute" in dependencies:
        assert "Preserve the sign." not in feedback
    else:
        assert "Add both operands." in prompt
        assert f"--- BEGIN DEPENDENCY {OWNER}" not in prompt
    assert (project / OWNER).read_text() == DESIGN
    assert validate_vb_registry_completeness(project) == []


def test_normal_feedback_does_not_add_dod_definitions(tmp_path, monkeypatch):
    _write(tmp_path / OWNER, DESIGN)
    _write(tmp_path / "codd/codd.yaml", f"""\
project: {{name: calc, language: python}}
wave_config:
  1:
  - node_id: design:compute
    output: {OWNER}
    title: Compute
  2:
  - node_id: test:test-strategy
    output: {STRATEGY}
    title: Test Strategy
""")
    calls = []

    def generate(command, prompt):
        calls.append(prompt)
        return "# Test Strategy\n\n## Traceability\n\n" + ROWS + (
            "\n```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n"
        )

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    generator.generate_wave(tmp_path, 2, ai_command="fake", feedback="Prefer short sentences.")
    [prompt] = calls
    assert "Prefer short sentences." in prompt and "obligation=<id>" in prompt
    assert "Preserve the sign." not in prompt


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


@pytest.mark.parametrize("driver", ["gate", "verify", "oracle-rejected"])
def test_rederivation_keeps_blocked_dod_failure(project, monkeypatch, driver):
    path = "tests/test_calc.py"
    _write(project / "calc.py", "def add(a, b):\n    return a + b\n")
    _write(project / STRATEGY, ROWS.replace("obligation=sum.ok obligation=sum.sign", "obligation=sum.sign"))
    _write(project / path, "# @generated-by: codd implement\n" + COVERED + (
        "# codd: covers vb=VB-01\ndef test_positive():\n    assert add(1, 2) == 4\n"
    ))
    task = pipeline.ImplementTaskRef("calc", "design:compute", (path,), expected_outputs=(path,))
    outcome = SimpleNamespace(blocked_test_paths=[path])
    messages = []

    def rewrite(*args, **kwargs):
        _write(project / path, BLOCKED + COVERED)

    def verify():
        return SimpleNamespace(passed=True, executed_anything=True, failures=[], warnings=[])

    if driver != "gate":
        monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
        monkeypatch.setattr(implementer, "implement_tasks", rewrite)
        oracle = SimpleNamespace(passed=driver == "verify", findings=[SimpleNamespace(message="missing test")])
        monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *a, **kw: oracle)
        with pytest.raises(StageError, match="sum.ok"):
            pipeline._drive_test_rederivation(
                project, outcome, {}, None, messages.append, verification=SimpleNamespace(verify=verify),
                run_repair=lambda seed: pytest.fail("unexpected repair"),
            )
    else:
        result = test_rederivation.run_test_rederivation(
            project, outcome=outcome, config={}, tasks=[task], implement_runner=rewrite,
            verify=verify, echo=messages.append,
        )
        assert result.status == test_rederivation.STATUS_RED and "sum.ok" in result.reason
    assert (project / path).read_text() == BLOCKED + COVERED


@pytest.mark.parametrize("section", [{"greenfield": {"coverage_gate": False}}, {"test_coverage": {"gate": False}}])
def test_rederivation_respects_coverage_opt_out(project, monkeypatch, section):
    path = "tests/test_calc.py"
    _write(project / "calc.py", "def add(a, b):\n    return a + b\n")
    _write(project / STRATEGY, ROWS.replace("obligation=sum.ok obligation=sum.sign", "obligation=sum.sign"))
    _write(project / path, "# @generated-by: codd implement\n" + COVERED)
    task = pipeline.ImplementTaskRef("calc", "design:compute", (path,), expected_outputs=(path,))
    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implementer, "implement_tasks", lambda *a, **kw: _write(project / path, BLOCKED + COVERED))
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *a, **kw: SimpleNamespace(passed=True))
    detail = pipeline._drive_test_rederivation(
        project, SimpleNamespace(blocked_test_paths=[path]), section, None, lambda msg: None,
        verification=SimpleNamespace(verify=lambda: SimpleNamespace(passed=True, executed_anything=True)),
        run_repair=lambda seed: pytest.fail("unexpected repair"),
    )
    assert "tasks: calc" in detail
    assert (project / path).read_text() == BLOCKED + COVERED
    # The pre-existing uncovered-row check is unconditional, even with the opt-out.
    _write(project / path, COVERED)
    with pytest.raises(RuntimeError, match="uncovered"):
        test_rederivation._default_implement_gate(project, section, lambda msg: None)()


@pytest.mark.parametrize("row", [
    r"Left \| obligation=sum.ok | S2",
    "URL | https://example.invalid/?obligation=sum.ok",
    "URL | https://example.invalid/?param=a,obligation=sum.ok",
    'Not standalone | obligation="sum.ok"suffix',
    "Comment | S2 <!-- obligation=sum.ok -->",
    "Comment <!-- | obligation=sum.ok --> | S2",
    "Link | [S2](/search?q=1,obligation=sum.ok)",
    'Link | [S2](/q(a) "example obligation=sum.ok only")',
    'HTML | <span title="example obligation=sum.ok only">S2</span>',
    'HTML | <span title="a > b | obligation=sum.ok here">S2</span>',
    "HTML | It's <span title='example obligation=sum.ok here'>S2</span>",
    "Link | [S2](/search(1) 'title ) obligation=sum.ok here')",
    "Link | Don't [follow](/search(1) 'title ) obligation=sum.ok here')",
    "URL | /search?q=1,obligation=sum.ok",
    "URL | data:,obligation=sum.ok",
    "URL | `GET /items?filter=a,obligation=sum.ok`",
])
def test_only_independent_scenario_references_count(project, row):
    second = f"| VB-02 | {row} | obligation=sum.sign |\n"
    _write(project / STRATEGY, "| VB-01 | Add | S1 |\n" + second)
    issues = validate_vb_registry_completeness(project)
    _write(project / STRATEGY, "| VB-01 | Add | S1 obligation=sum.ok |\n" + second)
    _write(project / "tests/test_calc.py", BLOCKED + COVERED)
    passed = run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])
    assert ([issue.obligation_id for issue in issues], passed) == (["sum.ok"], False)
    assert collect_declared_vb_ids(project)[1].obligation_ids == ("sum.sign",)


@pytest.mark.parametrize("row", [
    "| VB-01 | Add | S1 obligation=sum.ok | <!-- note -->",
    "<!-- note --> | VB-01 | Add | S1 obligation=sum.ok |",
    "| VB-01 <!-- note --> | Add | S1 obligation=sum.ok |",
])
def test_rejected_vb_row_cannot_reference_obligations(project, row):
    _write(project / STRATEGY, row + "\n| VB-02 | Subtract | S2 obligation=sum.sign |\n")
    assert [r.vb_id for r in collect_declared_vb_ids(project)] == ["VB-02"]
    [issue] = validate_vb_registry_completeness(project)
    assert issue.kind == "missing_dod_reference" and issue.obligation_id == "sum.ok"


def test_commented_scenario_provides_no_coverage(project):
    _write(project / STRATEGY, (
        "| VB-01 | Add | S1 obligation=sum.ok obligation=sum.sign |\n"
        "<!--\n| VB-02 | Other | S2 obligation=sum.ok obligation=sum.sign |\n-->\n"
    ))
    _write(project / "tests/test_calc.py", BLOCKED + COVERED)
    assert collect_declared_vb_ids(project)[1].obligation_ids == ()
    assert not run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])


def test_only_link_destinations_are_opaque(project):
    row = "| VB-01 | Add | [S1](/a) (obligation=sum.ok) [S2](/b) obligation=sum.sign |\n"
    _write(project / STRATEGY, row)
    assert validate_vb_registry_completeness(project) == []
    _write(project / STRATEGY, row.replace("(obligation=sum.ok)", "obligation=sum.ok:extra"))
    issues = validate_vb_registry_completeness(project)
    assert {(i.kind, i.obligation_id) for i in issues} == {
        ("missing_dod_reference", "sum.ok"), ("unknown_dod_reference", "sum.ok:extra"),
    }
    _write(project / OWNER, DESIGN.replace("sum.sign", '"a](/b)"'))
    _write(project / STRATEGY, row.replace("obligation=sum.sign", 'obligation="a](/b)"'))
    assert collect_declared_vb_ids(project)[0].obligation_ids == ("a](/b)", "sum.ok")
    assert validate_vb_registry_completeness(project) == []


@pytest.mark.parametrize("prose", ["Use `<!--` to start an HTML comment.", r"Use \<!-- to start a comment."])
def test_comment_syntax_in_prose_keeps_real_flow(project, prose):
    _check_body_obligations(project, DESIGN.split("```yaml")[0] + prose + "\n", planned=True)


@pytest.mark.parametrize("header", [
    "", "---\ncodd:\n  node_id: design:compute\n---\n",
    "---\ncodd:\n  type: design\n  operation_flow: null\n---\n",
    "---\noperation_flow: {operations: [{id: stale}]}\ncodd: {type: design}\n---\n",
    "---\noperation_flow: {operations: [{id: stale, dod_obligations: {old: Old}}]}\ncodd: {type: design}\n---\n",
])
def test_legacy_owner_matches_design_consistency(project, header):
    _check_body_obligations(project, header, planned="stale" in header)


def _check_body_obligations(project, prefix, planned):
    text = prefix + "```codd-behavior\nowns: {}\ncases: []\n```\n" + DESIGN.split("---\n")[-1]
    _write(project / OWNER, text)
    role = {"owns_operation_flow": True} if planned else {}
    owner = generator.WaveArtifact(1, "design:compute", OWNER, "Compute", [], [], **role)
    assert list(validate_document_role(owner, text, required=True).operations) == ["add"]
    config = {"wave_config": {1: [{"output": OWNER, **role}]}}
    _write(project / STRATEGY, ROWS.replace("obligation=sum.sign", ""))
    gaps = validate_vb_registry_completeness(project, config)
    _write(project / STRATEGY, ROWS)
    _write(project / "tests/test_calc.py", BLOCKED + SECOND_BLOCKED)
    passed = run_implement_coverage_gate(project, config=config, design_node=None, output_paths=["tests/"])
    assert ([i.obligation_id for i in gaps], passed) == (["sum.sign"], False)
    assert validate_vb_registry_completeness(project, config) == []


@pytest.mark.parametrize("refs", [
    "参照：`obligation=a`、`obligation=b`", "参照:（obligation=a）【obligation=b】",
    "参照`obligation=a`と`obligation=b`", "obligation=a:obligation=b",
    "obligation=a, b", "obligation=a、b", "obligation=a<br/>`obligation=b`",
])
def test_scenario_lists_match_whole_ids(project, refs):
    _write(project / OWNER, DESIGN.replace("sum.ok", "a").replace("sum.sign", "b"))
    row = f"| VB-01 | Apply | {refs} |\n"
    _write(project / STRATEGY, row)
    assert validate_vb_registry_completeness(project) == []
    assert collect_declared_vb_ids(project)[0].obligation_ids == ("a", "b")
    _write(project / STRATEGY, row + "| VB-02 | Other | 参照：`obligation=ghost` |\n")
    [issue] = validate_vb_registry_completeness(project)
    assert (issue.kind, issue.vb_id, issue.obligation_id) == ("unknown_dod_reference", "VB-02", "ghost")


@pytest.mark.parametrize("metadata", ["", "  node_id: design:compute", "  type: design\n  operation_flow: null"])
def test_planned_owner_body_matches_design_consistency(project, metadata):
    text = f"---\ncodd:\n{metadata}\n---\n" if metadata else ""
    text += "```codd-behavior\nowns: {}\ncases: []\n```\n" + DESIGN.split("---\n")[-1]
    _write(project / OWNER, text)
    _write(project / STRATEGY, ROWS.replace("obligation=sum.sign", ""))
    owner = generator.WaveArtifact(1, "design:compute", OWNER, "Compute", [], [], owns_operation_flow=True)
    assert "add" in validate_document_role(owner, text, required=True).operations
    config = {"wave_config": {1: [{"output": OWNER, "owns_operation_flow": True}]}}
    [issue] = validate_vb_registry_completeness(project, config)
    assert issue.obligation_id == "sum.sign"
    assert collect_declared_vb_ids(project, config=config)[0].obligation_ids == ("sum.ok",)


@pytest.mark.parametrize("wrapper", [
    "````markdown\n{}\n````", "<!--\n{}\n-->", "````markdown\n````~\n{}\n````", "~~~yaml\n{}\n~~~",
])
@pytest.mark.parametrize("real", [False, True])
def test_example_flow_is_not_a_declaration(project, wrapper, real):
    example = DESIGN.split("---\n")[-1].replace("sum.ok", "other.id")
    text = DESIGN.split("```yaml")[0] + wrapper.format(example) + "\n"
    if real:
        text += DESIGN.split("---\n")[-1]
    _write(project / OWNER, text)
    _write(project / STRATEGY, ROWS.replace("obligation=sum.sign", ""))
    issues = validate_vb_registry_completeness(project)
    assert [i.obligation_id for i in issues] == (["sum.sign"] if real else [])


@pytest.mark.parametrize(("value", "ref"), [
    ("step.1", "obligation=step.1。"),
    ("step.1", "**obligation=step.1**"),
    ("step.1", "__obligation=step.1__"),
    ("step.1", r"obligation=step.1\|S3"),
    ("step:1", "obligation=step:1"),
    ("a<b>c", 'obligation="a<b>c"'),
    ("left|right", r'obligation="left\|right"'),
    ('a"b', r'obligation="a\"b"'),
    ("https://id.invalid/step", 'obligation="https://id.invalid/step"'),
    ("two words", 'obligation="two words"'),
    ("two words", "obligation=`two words`"),
])
def test_delimited_reference_is_exact(project, value, ref):
    _write(project / OWNER, DESIGN.replace("sum.sign", value))
    _write(project / STRATEGY, ROWS.replace("obligation=sum.sign", ref))
    assert validate_vb_registry_completeness(project) == []
    assert value in collect_declared_vb_ids(project)[1].obligation_ids
    _write(project / "tests/test_calc.py", SECOND_BLOCKED + COVERED.replace("VB-02", "VB-01"))
    assert not run_implement_coverage_gate(project, design_node=None, output_paths=["tests/"])


@pytest.mark.parametrize("deep", [False, True], ids=["unknown-ui", "deep-yaml"])
def test_no_ids_read_quietly(project, deep):
    text = DESIGN.split("    dod_obligations:")[0] + "    ui_pattern: unknown\n```\n"
    if deep:
        text = "---\nexample: " + "[" * 700 + "x" + "]" * 700 + "\n---\n"
    _write(project / OWNER, text)
    with warnings.catch_warnings(record=True) as seen:
        warnings.simplefilter("always")
        assert validate_vb_registry_completeness(project) == []
        assert "sum.ok" not in render_vb_contract(collect_declared_vb_ids(project))
        assert not seen


@pytest.mark.parametrize("extra", ["", "# codd: covers vb=VB-99\n"])
def test_rework_reports_both_coverage_gaps(project, extra):
    path = project / "tests/test_calc.py"
    _write(path, BLOCKED + COVERED.replace("assert result == -2", "pass"))
    with pytest.raises(StageError) as error:
        _stage(project, [], rerun=lambda *args: _write(path, BLOCKED + extra), scope_resolver=lambda docs: None)
    assert "1 declared verifiable behavior(s) became uncovered" in str(error.value)
    assert "sum.ok" in str(error.value)
    if extra:
        assert "marker-authenticity gate failed" in str(error.value)


def test_no_ids_preserve_issue_fields_and_repair_prompt(project, monkeypatch):
    _write(project / OWNER, DESIGN.replace("id: sum.", "name: sum."))
    _write(project / STRATEGY, "# Empty\n")
    _write(project / "codd/codd.yaml", f"""\
project: {{name: calc, language: python}}
ai_command: fake-test-author
wave_config:
  1:
  - node_id: test:test-strategy
    output: {STRATEGY}
    title: Test Strategy
""")
    [issue] = validate_vb_registry_completeness(project)
    calls = []

    def repair(command, prompt):
        calls.append(prompt)
        return "# Test Strategy\n\n## Traceability\n\n" + ROWS + (
            "\n```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n"
        )

    monkeypatch.setattr(generator, "_invoke_ai_command", repair)
    GreenfieldPipeline()._enforce_generate_vb_registry_gate(project, {})
    [prompt] = calls
    assert "obligation=<id>" not in prompt
    assert set(asdict(issue)) == {"kind", "severity", "vb_id", "source_doc", "message"}
    assert "obligation_ids" not in asdict(collect_declared_vb_ids(project)[0])
    assert "implement_gate_failed" not in asdict(test_rederivation.RederivationOutcome("red"))
