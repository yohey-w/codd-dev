import json
import re
from pathlib import Path
from subprocess import CompletedProcess

import pytest
import yaml

from codd import assembler, generator, restore
from codd.cli import _operation_flows_from_project, _plan_design_doc_nodes
from codd.config import load_project_config
from codd.dag.builder import build_dag
from codd.dag.checks.acceptance_evidence import _declared_operations
from codd.dag.checks.resource_flow_coherence import ResourceFlowCoherenceCheck
from codd.dag.checks.ui_coherence import _has_master_detail_ui, _operation_flow_entries
from codd.deployment.extractor import _iter_design_docs
from codd.e2e_extractor import ScenarioExtractor
from codd.fix.candidate_selector import _node_summaries
from codd.fix.phenomenon_fixer import _build_design_summaries
from codd.frontmatter import parse_frontmatter
from codd.llm.criteria_expander import _operation_flow_records, operation_flow_hint
from codd.llm.design_doc_extractor import SubprocessAiCommandDesignDocExtractor, extract_expected_artifacts_for_file
from codd.llm.plan_deriver import SubprocessAiCommandPlanDeriver
from codd.operational_e2e_audit import _operation_key, build_operational_e2e_audit


DESIGN = "docs/design/release.md"
NOTICE = "See frontmatter for the operation flow."
HEADING = "### Operational Behavior Model"
FLOW = {"operations": [
    {"id": "release_item", "actor": "operator", "verb": "release", "target": "item",
     "expected_outcomes": ["old outcome", "src/release.py", "Batch can drill down to Item", "user login"]},
    {"id": "archive_item", "actor": "operator", "verb": "archive", "target": "item",
     "expected_outcomes": ["item is archived"]},
]}
FENCE = f"```yaml\n{yaml.safe_dump({'operation_flow': FLOW}, sort_keys=False)}```\n"
INTRO = f"# Release\n\n## Overview\n\nRelease items in batches.\n\n{HEADING}\n\n"


def _write(root, path, text):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(text, encoding="utf-8")
    return file


def _document(body, *, flat=False):
    metadata = {"codd": {"node_id": "design:release", "type": "design"}}
    (metadata if flat else metadata["codd"])["operation_flow"] = FLOW
    return f"---\n{yaml.safe_dump(metadata, sort_keys=False)}---\n\n{body}"


def _declaration(quote=None, *, unresolved=None):
    behavior = {"owns": {"release-spec": quote} if quote else {}, "cases": []}
    if unresolved:
        behavior["unresolved"] = [unresolved]
    return f"\n```codd-behavior\n{yaml.safe_dump(behavior, sort_keys=False)}```\n"


def _config(root, *, owns_flow=True):
    config = {
        "project": {"name": "releases"}, "ai_command": "fake-ai",
        "scan": {"doc_dirs": ["docs"], "source_dirs": ["src"]},
        "generate": {"design_consistency": True, "body_retry": {"max_retries": 1}},
        "wave_config": {"1": [{"node_id": "design:release", "output": DESIGN, "title": "Release",
                               "behavior_owners": ["release-spec"], "owns_operation_flow": owns_flow}]},
    }
    _write(root, "codd/codd.yaml", yaml.safe_dump(config))
    return config


def operation_readers(root: Path):
    """Capture the eleven structural readers and the audit's marker identities."""
    config = load_project_config(root)
    dag = build_dag(root)
    nodes = [node for node in dag.nodes.values() if node.kind == "design_doc"]
    scenarios = ScenarioExtractor(root).extract_operational()
    context = {"project_root": root}
    return {
        "doctor": _operation_flows_from_project(root, config),
        "E2E scenarios": scenarios,
        "E2E audit": build_operational_e2e_audit(root),
        "DAG operation_flow": {node.id: node.attributes.get("operation_flow") for node in nodes},
        "DAG frontmatter": {node.id: node.attributes.get("frontmatter") for node in nodes},
        "UI inputs": _operation_flow_entries(dag, config),
        "resource ordering": ResourceFlowCoherenceCheck()._operation_ref_to_index(nodes),
        "acceptance evidence": _declared_operations(config, dag),
        "criteria DAG": _operation_flow_records(context, nodes),
        "criteria files": _operation_flow_records(context, [type(node)(node.id, node.kind, node.path) for node in nodes]),
        "operation_flow_hint": operation_flow_hint(context, nodes),
        "marker keys": {_operation_key(scenario) for scenario in scenarios.scenarios},
    }, dag


@pytest.mark.parametrize("flat", [False, True], ids=["codd", "top-level"])
def test_y1_structural_readers_match_across_three_forms(tmp_path, flat):
    _config(tmp_path)
    source = DESIGN + (".operation_flow" if flat else ".codd.operation_flow")
    _write(tmp_path, "tests/e2e/test_release.py", f"# codd: covers operation={source}#release_item axis=positive\n")
    readings = []
    for body in (INTRO + FENCE, INTRO, INTRO + NOTICE + "\n"):
        _write(tmp_path, DESIGN, _document(body, flat=flat))
        readings.append(operation_readers(tmp_path)[0])
    assert readings[0] == readings[1] == readings[2]
    assert readings[0]["marker keys"] == {f"{source}#{operation['id']}" for operation in FLOW["operations"]}
    assert not readings[0]["E2E audit"].orphan_cover_markers
    assert all(readings[0].values())


def _assert_compact(text):
    parsed = parse_frontmatter(text)
    assert parsed.body.count(NOTICE) == 1
    assert HEADING in parsed.body and "```yaml" not in parsed.body
    return parsed


@pytest.mark.parametrize("writer", ["generate", "restore"])
@pytest.mark.parametrize("mixed", [False, True], ids=["single-key", "mixed-keys"])
def test_y3_generation_and_restoration_save_one_copy(tmp_path, monkeypatch, writer, mixed):
    _config(tmp_path)
    good = INTRO + FENCE + _declaration("Release items in batches.")
    bad = good.replace("```yaml\n", "```yaml\nadditional: keep me\n", 1)
    responses = iter([bad, good] if mixed else [good])
    prompts = []

    def fake(_command, prompt):
        prompts.append(prompt)
        assert not (tmp_path / DESIGN).exists()
        return next(responses)

    if writer == "restore":
        _write(tmp_path, "codd/extracted/release.md",
               "---\ncodd: {node_id: extracted:release, source: extracted}\n---\n# Release\n")
        monkeypatch.setattr(restore, "_invoke_ai_command", fake)
        restore.restore_wave(tmp_path, 1)
    else:
        monkeypatch.setattr(generator, "_invoke_ai_command", fake)
        generator.generate_wave(tmp_path, 1)

    assert len(prompts) == (2 if mixed else 1)
    if mixed:
        assert "operation_flow YAML block must contain only operation_flow" in prompts[1]
    assert _assert_compact((tmp_path / DESIGN).read_text()).mapping["codd"]["operation_flow"] == FLOW


@pytest.mark.parametrize(("case", "diagnostic"), [
    ("two-fences", "Only one operation_flow body declaration is allowed"),
    ("duplicate-key", "duplicate key 'operations'"),
    ("unknown-pattern", "unknown operation_flow ui_pattern 'invented' at generated_document.operation_flow.operations[0]"),
    ("different-mirror", "operation_flow in frontmatter differs from the body"),
    ("fence-only-quote", "quote is absent from document text outside the block"),
])
def test_y4_generation_retries_invalid_operation_candidates(tmp_path, monkeypatch, case, diagnostic):
    _config(tmp_path)
    good = INTRO + FENCE + _declaration("Release items in batches.")
    bad = {
        "two-fences": good + FENCE,
        "duplicate-key": good.replace("operation_flow:\n", "operation_flow:\n  operations: []\n", 1),
        "unknown-pattern": good.replace("    actor: operator", "    actor: operator\n    ui_pattern: invented", 1),
        "different-mirror": good,
        "fence-only-quote": INTRO + FENCE.replace("operation_flow:\n", "operation_flow:\n  # evidence only here\n", 1)
        + _declaration("# evidence only here"),
    }[case]
    prompts = []

    def fake(_command, prompt):
        prompts.append(prompt)
        assert not (tmp_path / DESIGN).exists()
        return bad if len(prompts) == 1 else good

    if case == "different-mirror":
        render = generator._render_document

        def mismatched_render(*args, **kwargs):
            text = render(*args, **kwargs)
            return text.replace("id: release_item", "id: other_item", 1) if len(prompts) == 1 else text

        monkeypatch.setattr(generator, "_render_document", mismatched_render)
    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    generator.generate_wave(tmp_path, 1)
    assert len(prompts) == 2
    assert diagnostic in prompts[1]


@pytest.mark.parametrize("mode", ["legacy-edit", "frontmatter-edit", "frontmatter-delete"])
def test_y3_y5_reconciliation_edits_operations_and_records_the_diff(tmp_path, monkeypatch, mode):
    from tests.test_design_consistency import (
        CONSUMER, DISPUTE, OWNER, PEER, RECONCILIATIONS, UNBOUNDED, _upstream_disagreement_project,
    )

    _upstream_disagreement_project(tmp_path)
    path = tmp_path / PEER
    declaration = path.read_text()
    flat = mode == "frontmatter-edit"
    metadata = _document("", flat=flat).replace("design:release", "design:validation")
    body = declaration + HEADING + "\n\n"
    path.write_text(metadata + body + (FENCE if mode == "legacy-edit" else NOTICE + "\n") + "\nEnd of the model.\n")
    prompts = []

    def fake(_command, prompt):
        prompts.append(prompt)
        if prompt.startswith("Select reconciliation edit locations"):
            proposal = prompt.split("Original body:\n", 1)[1].splitlines()
            for item in FLOW["operations"]:
                assert f"id: {item['id']}" in "\n".join(proposal)
            first = next(i for i, line in enumerate(proposal, 1) if line.endswith(": ```yaml"))
            edit = next(i for i, line in enumerate(proposal, 1) if "old outcome" in line)
            last = next(i for i in range(first + 1, len(proposal) + 1) if proposal[i - 1].endswith(": ```"))
            replace = list(range(first, last + 1)) if mode.endswith("delete") else [edit]
            return json.dumps({"replace_lines": replace, "insert_after": []})
        if prompt.startswith("Reconcile the Markdown document"):
            numbered = prompt.split("Original body (numbered for reference):\n", 1)[1]
            source = re.sub(r"(?m)^\d+: ", "", numbered)
            assert all(f"id: {item['id']}" in source for item in FLOW["operations"])
            if mode.endswith("delete"):
                return re.sub(r"```yaml\n.*?\n```\n", "", source, count=1, flags=re.DOTALL)
            return source.replace("old outcome", "new outcome")
        assert "Node ID: test:acceptance" in prompt
        if len(prompts) == 1:
            return f"# Acceptance\n\n## Overview\n\n{DISPUTE}\n" + _declaration(
                unresolved={"documents": [OWNER, PEER], "quote": DISPUTE},
            )
        return "# Acceptance\n\n## Overview\n\nThe accepted limit applies.\n" + _declaration()

    monkeypatch.setattr(generator, "_invoke_ai_command", fake)
    generator.generate_wave(tmp_path, 4)
    text = path.read_text()
    audit = json.loads((tmp_path / RECONCILIATIONS).read_text())
    assert len(prompts) == 4 and UNBOUNDED in text and (tmp_path / CONSUMER).is_file()
    assert "old outcome" in audit["change"]
    if mode.endswith("delete"):
        assert "operation_flow" not in parse_frontmatter(text).mapping["codd"]
        assert "```yaml" not in text
    else:
        frontmatter = _assert_compact(text).mapping
        location = frontmatter if flat else frontmatter["codd"]
        operations = location["operation_flow"]["operations"]
        if flat:
            assert "operation_flow" not in frontmatter["codd"]
        assert operations[0]["expected_outcomes"][0] == "new outcome"
        assert operations[1] == FLOW["operations"][1]
        assert "new outcome" in audit["change"]


@pytest.mark.parametrize("position", ["notice", "heading", "end"])
def test_y5_body_only_ai_prompts_include_every_operation(tmp_path, monkeypatch, position):
    config = _config(tmp_path)
    body = INTRO if position != "end" else INTRO.split(HEADING, 1)[0]
    if position == "notice":
        body += NOTICE + "\n\nAfter the operation model.\n"
    path = _write(tmp_path, DESIGN, _document(body))
    nodes = _plan_design_doc_nodes(tmp_path, (DESIGN,))
    prompts = []

    def plan_reply(prompt):
        prompts.append(prompt)
        return '{"tasks": []}'

    def extraction_reply(command, *, input, **kwargs):
        prompts.append(input)
        return CompletedProcess(command, 0, stdout='{"expected_nodes": [], "expected_edges": []}', stderr="")

    planner = SubprocessAiCommandPlanDeriver()
    monkeypatch.setattr(planner, "_invoke", plan_reply)
    planner.derive_tasks(nodes, "detailed", {"project_root": tmp_path, "write_cache": False})
    extractor = SubprocessAiCommandDesignDocExtractor(ai_command="fake-ai", runner=extraction_reply)
    extract_expected_artifacts_for_file(path, tmp_path, extractor=extractor)
    extractor.extract_expected_artifacts(nodes[0], {"project_root": tmp_path})
    prompts.append(assembler._build_assemble_prompt(config, assembler._collect_design_documents(tmp_path, config), [], "src"))

    assert len(prompts) == 4
    for prompt in prompts:
        assert all(f"id: {item['id']}" in prompt for item in FLOW["operations"])
        assert NOTICE not in prompt
        if position != "end":
            assert prompt.index(HEADING) < prompt.index("id: release_item")
        if position == "notice":
            assert prompt.index("id: archive_item") < prompt.index("After the operation model.")


def test_y6_literal_operation_evidence_is_preserved(tmp_path):
    _config(tmp_path)
    _write(tmp_path, "src/release.py", "def release():\n    pass\n")
    results = []
    for body in (INTRO + FENCE, INTRO + NOTICE + "\n"):
        path = _write(tmp_path, DESIGN, _document(body))
        dag = build_dag(tmp_path)
        edges = {(edge.from_id, edge.to_id) for edge in dag.edges if edge.kind == "expects"}
        ui = _has_master_detail_ui(dag, {"parent": "Batch", "child": "Item"}, tmp_path)
        parsed = parse_frontmatter(path.read_text())
        criteria = next(iter(_iter_design_docs([{"id": DESIGN, "frontmatter": parsed.mapping, "body": parsed.body}])))["criteria"]
        results.append((edges, ui, "user login" in criteria))
    assert results == [({(DESIGN, "src/release.py")}, True, True)] * 2


def test_y5_fix_summary_keeps_its_first_body_line(tmp_path):
    _config(tmp_path)
    intro = f"# Release\n\n## Overview\n\n{HEADING}\n\n"
    path = _write(tmp_path, DESIGN, _document(intro + NOTICE + "\n"))
    dag = build_dag(tmp_path)
    assert _node_summaries(dag.nodes.values(), tmp_path) == {DESIGN: "operation_flow:"}
    assert _build_design_summaries(dag, tmp_path) == {DESIGN: "operation_flow:"}
    assert NOTICE in path.read_text()
