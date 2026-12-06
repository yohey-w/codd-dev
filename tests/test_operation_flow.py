from __future__ import annotations

from pathlib import Path
import warnings

import pytest
import yaml

from codd.action_outcome import compare_action_outcome_coverage, extract_action_requirements
from codd.cli import _operation_flows_from_project
from codd.dag import Node
from codd.dag.builder import build_dag
from codd.dag.checks.acceptance_evidence import _declared_operations
from codd.dag.checks.resource_flow_coherence import ResourceFlowCoherenceCheck
from codd.dag.checks.ui_coherence import _operation_flow_entries
from codd.e2e_extractor import ScenarioExtractor
from codd.frontmatter import parse_frontmatter
from codd.llm.criteria_expander import _operation_flow_records, build_criteria_expand_prompt, operation_flow_hint
from codd.operational_e2e_audit import build_operational_e2e_audit
from codd.requirements_meta import normalize_operation_flow


def _write(path: Path, content: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(content, encoding="utf-8")
    return path


def _doc_with_frontmatter(frontmatter: dict, body: str = "# Requirement\n") -> str:
    return yaml.safe_dump(frontmatter, explicit_start=True, sort_keys=False) + "---\n" + body


def _settings() -> dict:
    return {
        "design_doc_patterns": ["docs/requirements/*.md"],
        "impl_file_patterns": ["src/**/*.py"],
        "test_file_patterns": ["tests/**/*.py"],
        "lexicon_file": "project_lexicon.yaml",
    }


def _operation_flow() -> dict:
    return {
        "operations": [
            {
                "id": "configure_delivery",
                "actor": "central_admin",
                "verb": "manage_collection",
                "target": "delivery_target",
                "parent": "course",
                "ui_pattern": "master_detail",
            }
        ]
    }


@pytest.mark.parametrize("nested", [True, False], ids=["nested", "flat"])
def test_operation_flow_reaches_each_reader_from_all_storage_forms(tmp_path, nested):
    path = "docs/design/collection.md"
    flow = _operation_flow()
    flow["operations"][0].update(route="/items", expected_outcomes=["assignment persists"])
    flow["operations"].append({"id": "list-items", "actor": "viewer", "verb": "list", "route": "/items"})
    section = f"\n### Operational Behavior Model\n\n```yaml\n{yaml.safe_dump({'operation_flow': flow})}```\n"
    context = {"project_root": tmp_path}
    outputs = {}

    for form in ("frontmatter-only", "both", "body-only"):
        meta = {"node_id": "design:collection", "type": "design"}
        if form != "body-only":
            meta["operation_flow"] = flow
        body = "# Collection\n" + (section if form != "frontmatter-only" else "")
        text = _doc_with_frontmatter({"codd": meta} if nested else meta, body)
        _write(tmp_path / path, text)
        physical = parse_frontmatter(text).mapping
        assert ("operation_flow" in (physical["codd"] if nested else physical)) == (form != "body-only")

        dag = build_dag(tmp_path, {"design_doc_patterns": [path]})
        node = dag.nodes[path]
        raw_node = Node(path, "design_doc", path=path)
        frontmatter = node.attributes["frontmatter"]
        outputs[form] = {
            "CLI diagnostics": _operation_flows_from_project(tmp_path, {}),
            "E2E scenarios": ScenarioExtractor(tmp_path).extract_operational(),
            "E2E audit": build_operational_e2e_audit(tmp_path),
            "DAG operation_flow": node.attributes.get("operation_flow"),
            "DAG frontmatter": (frontmatter["codd"] if nested else frontmatter).get("operation_flow"),
            "UI coherence": _operation_flow_entries(dag, {}),
            "resource ordering": ResourceFlowCoherenceCheck()._operation_ref_to_index([node]),
            "acceptance evidence": _declared_operations({}, dag),
            "criteria from DAG": _operation_flow_records(context, [node]),
            "criteria from file": _operation_flow_records(context, [raw_node]),
            "operation_flow_hint": operation_flow_hint(context, [raw_node]),
        }

    reference = outputs["frontmatter-only"]
    assert reference["E2E scenarios"].scenarios
    assert reference["E2E audit"].rows
    assert reference["resource ordering"]["list-items"] == {(path, 1)}
    assert reference["criteria from file"] == flow["operations"]
    assert outputs["both"] == reference
    assert outputs["body-only"] == reference


@pytest.mark.parametrize("explicit", [None, {"operations": [{"id": "old"}]}], ids=["null", "flow"])
def test_explicit_frontmatter_operation_flow_wins_over_body(tmp_path, explicit):
    body = "# Collection\n\n```yaml\noperation_flow:\n  operations: [{id: new}]\n```\n"
    text = _doc_with_frontmatter({"operation_flow": explicit}, body)
    path = "docs/design/collection.md"
    _write(tmp_path / path, text)

    dag = build_dag(tmp_path, {"design_doc_patterns": [path]})
    assert dag.nodes[path].attributes.get("operation_flow") == explicit
    flows = _operation_flows_from_project(tmp_path, {})
    assert flows == ([(f"{path}.operation_flow", explicit)] if explicit else [])
    node = Node(path, "design_doc", attributes={"content": text})
    assert _operation_flow_records({"project_root": tmp_path}, [node]) == (explicit["operations"] if explicit else [])


def test_t08_operation_flow_frontmatter_reaches_node_attributes_and_prompt(tmp_path: Path):
    _write(
        tmp_path / "docs" / "requirements" / "course.md",
        _doc_with_frontmatter({"operation_flow": _operation_flow()}),
    )

    dag = build_dag(tmp_path, _settings())
    node = dag.nodes["docs/requirements/course.md"]

    assert node.attributes["operation_flow"]["operations"][0]["id"] == "configure_delivery"
    hint = operation_flow_hint({"project_root": tmp_path}, [node])
    assert "## Declared operations (operation_flow)" in hint
    assert "configure_delivery" in hint
    assert "master_detail" in hint

    template = tmp_path / "template.md"
    template.write_text("OPS\n{operation_flow_hint}\nEND", encoding="utf-8")
    prompt = build_criteria_expand_prompt(
        task_id="task",
        static_criteria=[],
        design_docs=[node],
        expected_extractions=[],
        project_context={"project_root": tmp_path},
        template_path=template,
    )
    assert "{operation_flow_hint}" not in prompt
    assert "configure_delivery" in prompt


def test_t09_missing_operation_flow_omits_node_attribute_and_hint(tmp_path: Path):
    _write(
        tmp_path / "docs" / "requirements" / "course.md",
        _doc_with_frontmatter({"node_id": "req:course"}),
    )

    dag = build_dag(tmp_path, _settings())
    node = dag.nodes["docs/requirements/course.md"]

    assert "operation_flow" not in node.attributes
    assert operation_flow_hint({"project_root": tmp_path}, [node]) == ""


def test_t10_unknown_ui_pattern_warns_but_is_preserved(tmp_path: Path):
    flow = _operation_flow()
    flow["operations"][0]["ui_pattern"] = "dense_matrix"
    _write(
        tmp_path / "docs" / "requirements" / "course.md",
        _doc_with_frontmatter({"operation_flow": flow}),
    )

    with pytest.warns(UserWarning, match="unknown operation_flow ui_pattern"):
        dag = build_dag(tmp_path, _settings())

    operation = dag.nodes["docs/requirements/course.md"].attributes["operation_flow"]["operations"][0]
    assert operation["ui_pattern"] == "dense_matrix"


def test_operation_flow_common_ui_patterns_do_not_warn():
    flow = {
        "operations": [
            {"id": "submit_record", "ui_pattern": "form_submit"},
            {"id": "view_summary", "ui_pattern": "dashboard_view"},
            {"id": "run_command", "ui_pattern": "command_button"},
            {"id": "download_file", "ui_pattern": "download_link"},
        ]
    }

    with warnings.catch_warnings(record=True) as emitted:
        warnings.simplefilter("always")
        normalize_operation_flow(flow)

    assert not emitted


def test_operation_flow_hint_is_empty_without_operations():
    node = Node("docs/requirements/course.md", "design_doc", "docs/requirements/course.md", {})

    assert operation_flow_hint({}, [node]) == ""


def test_manage_collection_operation_flow_requires_explicit_action_outcome_coverage():
    flow = {
        "operations": [
            {
                "id": "manage_records",
                "actor": "operator",
                "verb": "manage_collection",
                "target": "record",
                "parent": "workspace",
                "ui_pattern": "master_detail",
            }
        ]
    }
    requirements = extract_action_requirements(flow, source="docs/requirements/record.md")
    coverage = compare_action_outcome_coverage(requirements, [])

    assert requirements[0].verb == "manage_collection"
    assert requirements[0].expected_verbs == ("create", "update", "delete")
    assert coverage.gaps[0].missing_verbs == ("create", "update", "delete")
