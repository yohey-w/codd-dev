from io import StringIO
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from codd.cli import _operation_flows_from_project, main
from codd.dag import Node
from codd.dag.builder import build_dag
from codd.dag.checks.acceptance_evidence import AcceptanceEvidenceCheck, _declared_operations
from codd.dag.checks.resource_flow_coherence import ResourceFlowCoherenceCheck
from codd.dag.checks.ui_coherence import _operation_flow_entries
from codd.design_consistency import validate_document_role, without_behavior_contract
from codd.drift import _extract_design_urls, run_drift
from codd.e2e_extractor import ScenarioExtractor
from codd.fix.design_updater import DesignUpdateError, apply_update, update_design_doc
from codd.fix.phenomenon_parser import PhenomenonAnalysis
from codd.frontmatter import design_operation_flow, parse_frontmatter
from codd.generator import (
    DependencyDocument, WaveArtifact, _build_generation_prompt, _DesignRewrite, _render_document, generate_wave,
)
from codd.implementer import (
    DesignContext, ImplementSpec, _build_implementation_prompt, _load_screen_flow_for_implementation,
)
from codd.llm.criteria_expander import (
    _operation_flow_records, build_criteria_expand_prompt, operation_flow_hint, warn_if_operation_flow_unused,
)
from codd.operational_e2e_audit import build_operational_e2e_audit
from codd.propagator import _write_updated_doc
from codd.restore import restore_wave


DESIGN = "docs/design/operation.md"
ARTIFACT = WaveArtifact(1, "design:operation", DESIGN, "Operations", [], [])
OPERATION = {
    "id": "sheet_print", "actor": "operator", "verb": "print", "target": "sheet",
    "route": "/missing-route", "ui_pattern": "single_form",
}
FLOW = {"operations": [OPERATION]}
METADATA = {"node_id": ARTIFACT.node_id, "type": "design"}
PROSE = "# Operations\n\n## 1. Overview\n\nThe operator can print the sheet.\n"
FLOW_FENCE = (
    "```yaml\n"
    + yaml.safe_dump({"operation_flow": FLOW}, sort_keys=False).replace(
        "route: /missing-route", 'route: "/missing-route"',
    )
    + "```\n"
)
BLOCK = "### Operational Behavior Model\n\n" + FLOW_FENCE
BEHAVIOR = "```codd-behavior\nowns: {}\ncases: []\n```\n"
BODY = PROSE + "\n" + BLOCK
UNHEADED_BODY = PROSE + "\n" + FLOW_FENCE
SETTINGS = {"design_doc_patterns": [DESIGN]}
DRIFT_CONFIG = {"document_url_linking": {"enabled": True}, "scan": {"doc_dirs": ["docs"]}}
TEST_ARTIFACT = WaveArtifact(2, "test:print", "tests/e2e/print.test.py", "Print test", [], [])


def _write(root, relative, content):
    path = root / relative
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _document(body=BODY, *, mirror=False, extra=None):
    metadata = dict(METADATA)
    if mirror:
        metadata["operation_flow"] = FLOW
    return "---\n" + yaml.safe_dump({"codd": metadata, **(extra or {})}, sort_keys=False) + "---\n" + body


def _wave_config(root, **extra):
    return _write(root, "codd/codd.yaml", yaml.safe_dump({
        "ai_command": "fake-ai",
        "wave_config": {1: [{"node_id": ARTIFACT.node_id, "output": DESIGN, "title": ARTIFACT.title}]},
        **extra,
    }))


def _rewrite_with_fix(path, reply):
    update = update_design_doc(
        path, phenomenon_text="Edit the wording", analysis=PhenomenonAnalysis(), ai_invoke=lambda _: reply,
    )
    apply_update(update)


def _scoped_rewrite(monkeypatch, original, revised_body, root):
    monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: revised_body)
    return _DesignRewrite(original, "Edit the wording", ({5}, set())).draft(ARTIFACT, [], "fake-ai", None, root)


def _reader_outputs(root, text):
    _write(root, DESIGN, text)
    dag = build_dag(root, SETTINGS)
    node = dag.nodes[DESIGN]
    raw_node = Node(DESIGN, "design_doc", path=DESIGN)
    context = {"project_root": root}
    diagnostics = _operation_flows_from_project(root, {})
    collection = ScenarioExtractor(root).extract_operational()
    audit = build_operational_e2e_audit(root)
    warning = StringIO()
    assert warn_if_operation_flow_unused(context, [raw_node], stream=warning)
    dependency = DependencyDocument(ARTIFACT.node_id, Path(DESIGN), text)
    assert "id: sheet_print" in _build_generation_prompt(TEST_ARTIFACT, [dependency], [])
    return {
        "diagnostics": diagnostics,
        "drift URLs": _extract_design_urls(root, DRIFT_CONFIG),
        "scenarios": collection,
        "audit": audit,
        "DAG attributes": node.attributes["operation_flow"],
        "DAG frontmatter": node.attributes["frontmatter"],
        "UI coherence": _operation_flow_entries(dag, {}),
        "resource flow": ResourceFlowCoherenceCheck()._operation_ref_to_index([node]),
        "acceptance evidence": _declared_operations({}, dag),
        "implementation records": _operation_flow_records(context, [raw_node]),
        "criteria prompt hint": build_criteria_expand_prompt(
            task_id="print", static_criteria=[], design_docs=[raw_node],
            expected_extractions=[], project_context=context,
        ).split("## Declared operations (operation_flow)", 1)[1],
        "step hint": operation_flow_hint(context, [raw_node]),
        "unused warning": warning.getvalue(),
        "design consistency": validate_document_role(ARTIFACT, text, required=True),
    }


@pytest.mark.parametrize("body", [BODY, UNHEADED_BODY], ids=["headed", "unheaded"])
def test_all_operation_flow_readers_agree_across_three_storage_forms(tmp_path, body):
    legacy = _reader_outputs(tmp_path, _document(PROSE + BEHAVIOR, mirror=True))
    assert _reader_outputs(tmp_path, _document(body + BEHAVIOR, mirror=True)) == legacy
    assert _reader_outputs(tmp_path, _document(body + BEHAVIOR)) == legacy
    assert legacy["diagnostics"] == [(f"{DESIGN}.codd.operation_flow", FLOW)]
    assert legacy["scenarios"].scenarios
    assert all(row.source_operation == f"{DESIGN}.codd.operation_flow#sheet_print" for row in legacy["audit"].rows)


@pytest.mark.parametrize("restore", [False, True], ids=["generate", "restore"])
@pytest.mark.parametrize("original_form", [
    "new", "new-unheaded", "mirrored", "mirrored-unheaded", "legacy-nested", "legacy-flat",
])
def test_generation_and_restoration_preserve_the_operation_definition(tmp_path, monkeypatch, restore, original_form):
    _wave_config(tmp_path)
    original_body = {
        "new": None, "new-unheaded": None, "mirrored": BODY, "mirrored-unheaded": UNHEADED_BODY,
        "legacy-nested": PROSE, "legacy-flat": PROSE,
    }[original_form]
    if original_body is not None:
        flat = original_form == "legacy-flat"
        _write(tmp_path, DESIGN, _document(
            original_body, mirror=not flat, extra={"operation_flow": FLOW} if flat else None,
        ))
    new_body = BODY if original_body is None else original_body
    if original_form == "new-unheaded":
        new_body = UNHEADED_BODY
    force = original_body is not None
    if restore:
        _write(tmp_path, "codd/extracted/facts.md", (
            "---\ncodd: {node_id: extracted:facts, source: extracted}\n---\n"
            "# Extracted facts\n\nThe operator can print the sheet.\n"
        ))
        monkeypatch.setattr("codd.restore._invoke_ai_command", lambda *_: new_body)
        restore_wave(tmp_path, 1, force=force)
    else:
        monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: new_body)
        generate_wave(tmp_path, 1, force=force)
    parsed = parse_frontmatter((tmp_path / DESIGN).read_text(encoding="utf-8"))
    assert parsed.mapping["codd"].get("operation_flow") == (FLOW if original_form == "legacy-nested" else None)
    assert parsed.mapping.get("operation_flow") == (FLOW if original_form == "legacy-flat" else None)
    assert parsed.body.lstrip("\n") == new_body
    metadata, _ = design_operation_flow(parsed)
    assert (metadata.get("operation_flow") if original_form == "legacy-flat"
            else metadata["codd"].get("operation_flow")) == FLOW


@pytest.mark.parametrize("writer", ["reconciliation", "propagate", "fix", "reconcile-design"])
@pytest.mark.parametrize("original_body", [BODY, UNHEADED_BODY, PROSE], ids=["headed", "unheaded", "legacy"])
def test_rewrites_keep_definitions_and_remove_only_mirrors(tmp_path, monkeypatch, writer, original_body):
    mirror = {"operation_flow": FLOW} if original_body != PROSE else None
    original = _document(original_body, mirror=True, extra=mirror)
    revised_body = original_body.replace("can print", "may print")
    path = _write(tmp_path, DESIGN, original)

    if writer == "reconciliation":
        path.write_text(_scoped_rewrite(monkeypatch, original, revised_body, tmp_path), encoding="utf-8")
    elif writer == "propagate":
        _write_updated_doc(path, original, revised_body)
    elif writer == "fix":
        _rewrite_with_fix(path, _document(revised_body, mirror=True, extra=mirror))
    else:
        _wave_config(tmp_path)
        monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: BEHAVIOR)
        result = CliRunner().invoke(main, ["generate", "--reconcile-design", ARTIFACT.node_id, "--path", str(tmp_path)])
        assert result.exit_code == 0, result.output
        revised_body = original_body

    parsed = parse_frontmatter(path.read_text(encoding="utf-8"))
    assert without_behavior_contract(parsed.body).rstrip() == revised_body.rstrip()
    assert "operation_flow" not in parsed.mapping
    assert parsed.mapping["codd"].get("operation_flow") == (FLOW if original_body == PROSE else None)
    metadata, _ = design_operation_flow(parsed)
    assert metadata["codd"]["operation_flow"] == FLOW


def test_drift_reports_quoted_operation_route_without_a_mirror(tmp_path):
    path = _write(tmp_path, DESIGN, _document(mirror=True))
    config = _wave_config(tmp_path, **DRIFT_CONFIG)
    baseline = run_drift(tmp_path, config.parent)
    assert baseline.exit_code == 1
    assert [(row.kind, row.url) for row in baseline.drift] == [("design-only", "/missing-route")]
    path.write_text(_document(), encoding="utf-8")
    assert run_drift(tmp_path, config.parent) == baseline


def test_null_alias_keeps_strict_acceptance_evidence_verdict(tmp_path):
    _write(tmp_path, "docs/requirements/requirements.md", (
        "## 3. 機能要件\n\n| ID | 要件 | 検収条件 |\n| --- | --- | --- |\n"
        "| R-1 | 印刷用の一覧を出す | 一覧が印刷される <sub>`operation_flow.sheet_print`</sub> |\n"
    ))
    _write(tmp_path, "tests/test_sheet.py", "# R-1\ndef test_sheet():\n    assert sheet_print().printed\n")
    settings = {
        **SETTINGS, "test_file_patterns": ["tests/test_sheet.py"],
        "extraction": {"frontmatter_alias": {"workflow": "operation_flow"}},
    }
    config = {
        "acceptance_evidence": {"mode": "strict"}, "test_coverage": {"require_vb_table": False},
        "requirement_reconciliation": {"enabled": True, "sections": ["機能要件"]},
    }

    path = _write(tmp_path, DESIGN, _document(mirror=True, extra={"workflow": None}))
    baseline = AcceptanceEvidenceCheck().run(build_dag(tmp_path, settings), tmp_path, codd_config=config)
    assert baseline.status == "fail" and not baseline.passed
    assert "runtime_evidence_not_executable" in {row["type"] for row in baseline.violations}

    path.write_text(_document(extra={"workflow": None}), encoding="utf-8")
    dag = build_dag(tmp_path, settings)
    assert AcceptanceEvidenceCheck().run(dag, tmp_path, codd_config=config) == baseline
    assert dag.nodes[DESIGN].attributes["operation_flow"] == FLOW


def test_project_under_requirements_keeps_design_flow_but_ignores_requirement_body(tmp_path):
    root = tmp_path / "docs/requirements/projects/demo"
    _write(root, "docs/requirements.md", BODY)
    assert _operation_flows_from_project(root, {}) == []
    assert ScenarioExtractor(root).extract_operational().scenarios == []

    _write(root, DESIGN, _document())
    assert _operation_flows_from_project(root, {}) == [(f"{DESIGN}.codd.operation_flow", FLOW)]
    assert ScenarioExtractor(root).extract_operational().scenarios
    assert build_dag(root, SETTINGS).nodes[DESIGN].attributes["operation_flow"] == FLOW


@pytest.mark.parametrize("writer", ["propagate", "fix"])
def test_ai_rewrite_that_loses_the_operation_block_is_not_saved(tmp_path, writer):
    original = _document()
    path = _write(tmp_path, DESIGN, original)
    new_prose = PROSE.replace("can print", "may print")

    if writer == "propagate":
        with pytest.raises(ValueError, match="removed the operation_flow"):
            _write_updated_doc(path, original, new_prose)
    else:
        with pytest.raises(DesignUpdateError, match="removed the operation_flow"):
            _rewrite_with_fix(path, _document(new_prose))
    assert path.read_text(encoding="utf-8") == original


def test_reconcile_design_command_drops_mirror_without_editing_body(tmp_path, monkeypatch):
    path = _write(tmp_path, DESIGN, _document(mirror=True).replace("\n", "\r\n"))
    original_body = parse_frontmatter(path.read_bytes().decode()).body
    _wave_config(tmp_path)
    monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: BEHAVIOR)

    result = CliRunner().invoke(main, ["generate", "--reconcile-design", ARTIFACT.node_id, "--path", str(tmp_path)])
    assert result.exit_code == 0, result.output
    parsed = parse_frontmatter(path.read_bytes().decode())
    assert parsed.mapping == {"codd": METADATA}
    assert parsed.body == original_body + "\r\n" + BEHAVIOR.replace("\n", "\r\n")


def test_scoped_rewrite_accepts_nested_flow_when_legacy_top_level_differs(tmp_path, monkeypatch):
    stale = {"operations": [{"id": "old_operation"}]}
    original = _document(BODY + "\n" + BEHAVIOR, mirror=True, extra={"operation_flow": stale})
    revised = (BODY + "\n" + BEHAVIOR).replace("can print", "may print")
    updated = _scoped_rewrite(monkeypatch, original, revised, tmp_path)

    assert validate_document_role(ARTIFACT, updated, required=True).operations == {"sheet_print": DESIGN}
    assert parse_frontmatter(updated).body == revised


@pytest.mark.parametrize("nested", [False, True], ids=["flat-legacy", "nested-mirror"])
def test_scoped_rewrite_keeps_existing_e2e_marker_identity(tmp_path, monkeypatch, nested):
    key = ".codd.operation_flow" if nested else ".operation_flow"
    original_body = (BODY if nested else PROSE) + "\n" + BEHAVIOR
    original = _document(original_body, mirror=nested, extra=None if nested else {"operation_flow": FLOW})
    path = _write(tmp_path, DESIGN, original)
    _write(tmp_path, "tests/e2e/test_print.py", (
        f"# codd: covers operation={DESIGN}{key}#sheet_print axis=happy_path\n"
        "def test_print():\n    assert print_sheet()\n"
    ))
    before = build_operational_e2e_audit(tmp_path)
    assert not before.orphan_cover_markers
    assert any(row.matched_tests for row in before.rows)
    revised = original_body.replace("can print", "may print")
    path.write_text(_scoped_rewrite(monkeypatch, original, revised, tmp_path), encoding="utf-8")
    assert build_operational_e2e_audit(tmp_path) == before


@pytest.mark.parametrize("prompt_kind", ["test-generation", "screen-flow"])
@pytest.mark.parametrize(("heading", "fence"), [
    pytest.param("### Operational Behavior Model\n\n", FLOW_FENCE, id="headed"),
    pytest.param("", FLOW_FENCE, id="unheaded"),
    pytest.param("", FLOW_FENCE.replace("```", "````"), id="longer-fence"),
])
def test_late_operation_block_reaches_truncated_prompt(tmp_path, prompt_kind, heading, fence):
    long_body = PROSE + "\n" + "Supporting decision.\n" * 450 + "\n" + heading + fence
    if prompt_kind == "test-generation":
        dependency = DependencyDocument(ARTIFACT.node_id, Path(DESIGN), _document(long_body))
        prompt = _build_generation_prompt(TEST_ARTIFACT, [dependency], [])
    else:
        _write(tmp_path, "docs/screen-flow.md", _document(long_body))
        prompt = _build_implementation_prompt(
            config={}, design_context=DesignContext(ARTIFACT.node_id, Path(DESIGN), PROSE),
            spec=ImplementSpec(ARTIFACT.node_id, ["src"]), dependency_documents=[], conventions=[],
            coding_principles=None, screen_flow_content=_load_screen_flow_for_implementation(tmp_path),
        )
    assert "\n" + fence in prompt
    assert "### Operational Behavior Model" not in prompt


@pytest.mark.parametrize("block", [BLOCK, FLOW_FENCE], ids=["headed", "unheaded"])
def test_unrelated_bad_yaml_does_not_affect_doctor_dag_or_e2e(tmp_path, block):
    body = PROSE + "\n```yaml\ndue: 2026-02-31\n```\n\n" + block + "\n" + BEHAVIOR
    path = _write(tmp_path, DESIGN, _document(body, mirror=True))

    def outputs():
        return (
            _operation_flows_from_project(tmp_path, {}),
            build_dag(tmp_path, SETTINGS).nodes[DESIGN].attributes,
            build_operational_e2e_audit(tmp_path),
            validate_document_role(ARTIFACT, path.read_text(encoding="utf-8"), required=True),
        )

    baseline = outputs()
    assert baseline[0] and baseline[2].rows
    path.write_text(_document(body), encoding="utf-8")
    assert outputs() == baseline


@pytest.mark.parametrize(("block", "error"), [
    (BLOCK + "\n" + FLOW_FENCE, "Only one operation_flow"),
    (BLOCK + "\n" + BLOCK, "Only one operation_flow"),
    (FLOW_FENCE + "\n" + BLOCK, "Only one operation_flow"),
    (BLOCK.replace("actor: operator", "id: duplicate"), "duplicate key"),
    (BLOCK.replace("actor: operator", "actor: ["), "Invalid operation_flow YAML"),
])
def test_consistency_rejects_invalid_operation_declarations(block, error):
    with pytest.raises(ValueError, match=error):
        validate_document_role(ARTIFACT, _document(PROSE + "\n" + block + BEHAVIOR), required=True)


def test_consistency_uses_body_when_nested_mirror_disagrees():
    original = _document(BODY + BEHAVIOR, mirror=True)
    stale = original.replace("id: sheet_print", "id: old_operation", 1)
    assert validate_document_role(ARTIFACT, stale, required=True).operations == {"sheet_print": DESIGN}


def test_drift_preserves_custom_url_pattern_indentation(tmp_path):
    path = _write(tmp_path, DESIGN, _render_document(ARTIFACT, [], [], BODY))
    config = _wave_config(tmp_path, **{
        **DRIFT_CONFIG, "document_url_linking": {"enabled": True, "url_pattern": r"^      route: (/[^\s]+)$"},
    })
    result = run_drift(tmp_path, config.parent)
    assert result.design_urls == ["/missing-route"]
    assert result.exit_code == 1
    path.write_text(_document().replace("codd:", 'unrelated: "/quoted-note"\ncodd:', 1), encoding="utf-8")
    assert _extract_design_urls(tmp_path, DRIFT_CONFIG)[0] == ["/missing-route"]


@pytest.mark.parametrize("flat", [False, True], ids=["nested-type", "flat-type"])
def test_explicit_design_type_overrides_requirements_directory(tmp_path, flat):
    relative = "docs/requirements/architecture/operation.md"
    metadata = METADATA if flat else {"codd": METADATA}
    _write(tmp_path, relative, "---\n" + yaml.safe_dump(metadata) + "---\n" + BODY)
    source = relative + (".operation_flow" if flat else ".codd.operation_flow")
    assert _operation_flows_from_project(tmp_path, {}) == [(source, FLOW)]
    assert list(_declared_operations({}, build_dag(tmp_path, {"scan": {"doc_dirs": ["docs"]}}))) == ["sheet_print"]
    result = CliRunner().invoke(main, ["e2e", "audit", "--path", str(tmp_path), "--output", "audit.json"])
    assert result.exit_code == 0, result.output
    assert "1 scenario(s)" in result.output
    assert "1 strictly uncovered" in result.output


@pytest.mark.parametrize("writer", ["propagate", "fix"])
@pytest.mark.parametrize("replacement", [
    "operation_flow: {operations: typo}",
    "operation_flow: [",
    "'operation_flow': null",
])
def test_ai_rewrite_that_breaks_all_operations_is_not_saved(tmp_path, writer, replacement):
    original = _document(mirror=True)
    path = _write(tmp_path, DESIGN, original)
    expected = build_operational_e2e_audit(tmp_path)
    new_body = PROSE + "\n```yaml\n" + replacement + "\n```\n"
    if writer == "propagate":
        with pytest.raises(ValueError, match="removed the operation_flow"):
            _write_updated_doc(path, original, new_body)
    else:
        with pytest.raises(DesignUpdateError, match="removed the operation_flow"):
            _rewrite_with_fix(path, _document(new_body, mirror=True))
    assert path.read_text(encoding="utf-8") == original
    assert expected.rows
    assert build_operational_e2e_audit(tmp_path) == expected


def test_dag_ignores_undeclared_design_role_of_conventional_requirement(tmp_path):
    _write(tmp_path, "docs/requirements.md", (
        "## 3. 機能要件\n\n| ID | 要件 | 検収条件 |\n| --- | --- | --- |\n"
        "| R-1 | 印刷用の一覧を出す | 一覧が印刷される <sub>`operation_flow.sheet_print`</sub> |\n\n"
        + FLOW_FENCE
    ))
    _write(tmp_path, "tests/test_sheet.py", "# R-1\ndef test_sheet():\n    assert sheet_print().printed\n")
    config = {
        "scan": {"doc_dirs": ["docs"], "test_dirs": ["tests"]},
        "acceptance_evidence": {"mode": "strict"}, "test_coverage": {"require_vb_table": False},
        "requirement_reconciliation": {"enabled": True, "sections": ["機能要件"]},
    }
    dag = build_dag(tmp_path, config)
    result = AcceptanceEvidenceCheck().run(dag, tmp_path, codd_config=config)
    assert _declared_operations({}, dag) == {}
    assert result.status == "warn" and result.passed
    assert [issue["type"] for issue in result.violations] == ["reachability_unknown"]


def test_rewritten_flat_mirror_keeps_existing_e2e_marker(tmp_path):
    original = _document(extra={"operation_flow": FLOW})
    path = _write(tmp_path, DESIGN, original)
    marker = f"{DESIGN}.operation_flow#sheet_print"
    _write(tmp_path, "tests/e2e/test_print.py", (
        f"# codd: covers operation={marker} axis=happy_path\n"
        "def test_print():\n    assert print_sheet()\n"
    ))
    baseline = build_operational_e2e_audit(tmp_path)
    assert not baseline.orphan_cover_markers
    assert {row.source_operation for row in baseline.rows} == {marker}
    assert any(row.matched_tests for row in baseline.rows)

    _write_updated_doc(path, original, BODY.replace("can print", "may print"))

    assert parse_frontmatter(path.read_text(encoding="utf-8")).mapping == {"codd": METADATA}
    assert build_operational_e2e_audit(tmp_path) == baseline
    assert {scenario.source for scenario in ScenarioExtractor(tmp_path).extract_operational().scenarios} == {
        marker.split("#")[0],
    }


def test_consistency_checks_invalid_body_despite_requirement_type():
    artifact = WaveArtifact(1, ARTIFACT.node_id, DESIGN, ARTIFACT.title, [], [], owns_operation_flow=False)
    text = _document(PROSE + BEHAVIOR + "```yaml\noperation_flow: [\n```\n")
    with pytest.raises(ValueError, match="Invalid operation_flow YAML"):
        validate_document_role(
            artifact, text.replace("type: design", "type: requirement"),
            required=True, operation_flow_owner_elsewhere=True,
        )


@pytest.mark.parametrize("key", ['"operation_flow"', "'operation_flow'"])
def test_consistency_rejects_bad_date_under_quoted_operation_flow_key(key):
    artifact = WaveArtifact(1, ARTIFACT.node_id, DESIGN, ARTIFACT.title, [], [], owns_operation_flow=False)
    text = _document(PROSE + BEHAVIOR + f"```yaml\n{key}:\n  operations: [{{id: test, due: 2026-02-31}}]\n```\n")
    with pytest.raises(ValueError, match="day is out of range for month"):
        validate_document_role(artifact, text, required=True, operation_flow_owner_elsewhere=True)


@pytest.mark.parametrize("inline", [False, True], ids=["block-map", "flow-map"])
@pytest.mark.parametrize("writer", ["reconcile-design", "propagate", "fix"])
def test_design_writers_drop_operation_flow_without_reformatting_other_metadata(tmp_path, monkeypatch, inline, writer):
    common = "---\r\n# Keep this comment\r\n"
    if inline:
        before = (
            common + 'codd: {node_id: "design:operation", operation_flow: {operations: [{id: sheet_print}]},'
            " type: 'design', conventions: [ 'keep me' ]} # keep too\r\n---\r\n"
        )
        expected = before.replace(" operation_flow: {operations: [{id: sheet_print}]},", "")
    else:
        before = (
            common + 'codd:\r\n  node_id: "design:operation" # keep too\r\n'
            "  operation_flow:\r\n    operations: [{id: sheet_print}]\r\n"
            "  # Keep this other comment\r\n  type: 'design'\r\n  conventions: [ 'keep me' ]\r\n---\r\n"
        )
        expected = before.replace("  operation_flow:\r\n    operations: [{id: sheet_print}]\r\n", "")
    body = BODY.replace("\n", "\r\n")
    path = _write(tmp_path, DESIGN, before + body)
    revised = BODY.replace("can print", "may print")
    if writer == "propagate":
        _write_updated_doc(path, before + body, revised)
    elif writer == "fix":
        _rewrite_with_fix(path, before.replace("\r\n", "\n") + revised)
    else:
        _wave_config(tmp_path)
        monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: BEHAVIOR)
        result = CliRunner().invoke(main, ["generate", "--reconcile-design", ARTIFACT.node_id, "--path", str(tmp_path)])
        assert result.exit_code == 0, result.output
        revised = body + "\r\n" + BEHAVIOR.replace("\n", "\r\n")
    assert path.read_bytes().decode() == expected + revised


@pytest.mark.parametrize("prompt_kind", ["test-generation", "screen-flow"])
def test_long_double_form_prompt_has_one_complete_operation_definition(prompt_kind):
    def prompt_for(content):
        if prompt_kind == "test-generation":
            dependency = DependencyDocument(ARTIFACT.node_id, Path(DESIGN), content)
            return _build_generation_prompt(TEST_ARTIFACT, [dependency], [])
        return _build_implementation_prompt(
            config={}, design_context=DesignContext(ARTIFACT.node_id, Path(DESIGN), PROSE),
            spec=ImplementSpec(ARTIFACT.node_id, ["src"]), dependency_documents=[], conventions=[],
            coding_principles=None, screen_flow_content=content,
        )

    for padding in (7600, 8500):
        body = PROSE + "\n" + "x" * padding + "\n\n" + FLOW_FENCE
        prompt = prompt_for(_document(body, mirror=True))
        assert prompt.count("id: sheet_print") == 1
        assert "```yaml" not in prompt or FLOW_FENCE in prompt
    target = "a" * 10000
    long_body = PROSE + "\n" + "x" * 8500 + "\n\n" + FLOW_FENCE.replace("target: sheet", f"target: {target}")
    equal = _document(long_body, mirror=True).replace("target: sheet", f"target: {target}", 1)
    for content in (_document(long_body, mirror=True), equal):
        prompt = prompt_for(content)
        assert prompt.count("id: sheet_print") == 1
        assert prompt.count(target) == 1
        assert "route: \"/missing-route\"\n" in prompt and "\n```\n" in prompt
