import pytest
import yaml

from codd.acceptance_evidence import parse_acceptance_criteria
from codd.config import load_project_config
from codd.dag import DAG, Node
from codd.dag.builder import _add_plan_tasks
from codd.dag.checks.ui_coherence import _prose_evidence_blocks
from codd.dag.extractor import extract_design_doc_metadata
from codd.deployment.extractor import _extract_markdown_sections
from codd.design_consistency import (
    DesignConsistencyError,
    enforce_design_consistency,
    parse_behavior_contract,
    strip_behavior_anchors,
    without_behavior_contract,
)
from codd.design_md import DesignMdExtractor
from codd.e2e_extractor import ScenarioExtractor
from codd.elicit.record_origin import design_documents
from codd.extractor import DocumentUrlLinker
from codd.fix.candidate_selector import _node_summaries
from codd.frontmatter import design_operation_flow, design_prompt_excerpt, design_reader_text, parse_frontmatter
from codd.generator import _validate_generated_body, generate_wave, reconcile_design_artifact
from codd.implementer import _parse_screen_flow_routes_from_text
from codd.knowledge_fetcher import _extract_sources
from codd.propagator import _parse_markdown_token_row
from codd.requirement_reconciliation import parse_requirement_units
from codd.screen_flow_validator import parse_screen_flow_routes
from codd.verifiable_behavior_audit import parse_vb_references, parse_vb_table

from tests.test_design_consistency import (
    ALLOW, CONSUMER, DENY, EXPECTED, OWNER, SPEC, _block, _document, _project, _write,
)


def _behavior(*cases, owns=None, unresolved=()):
    data = {"owns": owns if owns is not None else {}, "cases": list(cases)}
    if unresolved:
        data["unresolved"] = list(unresolved)
    return f"```codd-behavior\n{yaml.safe_dump(data, sort_keys=False)}```\n"


def _owned_case(**overrides):
    case = {
        "id": "b-c1", "spec": SPEC, "surface": "import-file",
        "input": ["id\n"], "conditions": {"format": "csv"}, "outcome": "accept",
    }
    return case | overrides


def _reference(outcome="accept", target="b-c1"):
    return {"id": "b-r1", "case_ref": f"{SPEC}#{target}", "outcome": outcome}


def _owner_text():
    return _document(
        f'<a id="b-{SPEC}"></a><a id="b-c1"></a>{ALLOW}\nThis is the owner’s continuation.',
        _behavior(_owned_case(), owns=[SPEC]),
    )


def _consumer_text(passage=EXPECTED, *, outcome="accept", target="b-c1", anchored=True):
    evidence = '<a id="b-r1"></a>' if anchored else ""
    return _document(evidence + passage, _behavior(_reference(outcome, target)))


def test_mixed_behavior_declarations_in_one_document():
    legacy_case = yaml.safe_load(_block(ALLOW, "accept").split("```")[1].split("\n", 1)[1])["cases"][0]
    text = _document(
        f'<a id="b-{SPEC}"></a><a id="b-c1"></a>{ALLOW}',
        _behavior(legacy_case, _owned_case(), owns=[SPEC]),
    )
    contract = parse_behavior_contract(text, OWNER)
    old, new = contract.cases
    assert old.comparison_key == new.comparison_key
    assert old.location == new.location == contract.owns[SPEC] == f"{OWNER}:5"
    assert old.quote == new.quote == ALLOW


@pytest.mark.parametrize(("passage", "count"), [
    (EXPECTED, 0),
    ('<a id="b-r1"></a><a id="b-r1"></a>' + EXPECTED, 2),
    ('`<a id="b-r1"></a>`' + EXPECTED, 0),
    ('```text\n<a id="b-r1"></a>\n```', 0),
])
def test_missing_and_repeated_anchors_report_id_and_location(passage, count):
    with pytest.raises(ValueError, match=rf"{CONSUMER}:\d+:.*b-r1.*found {count}"):
        parse_behavior_contract(_document(passage, _behavior(_reference())), CONSUMER)


def test_anchor_inside_behavior_block_is_not_evidence():
    block = _behavior(_reference()).replace("```\n", '# <a id="b-r1"></a>\n```\n')
    with pytest.raises(ValueError, match="b-r1.*found 0"):
        parse_behavior_contract(_document(EXPECTED, block), CONSUMER)


def test_declaration_cannot_reuse_an_anchor_id():
    block = _behavior(_owned_case(), _owned_case(), owns=[SPEC])
    with pytest.raises(ValueError, match="duplicate declaration id 'b-c1'"):
        parse_behavior_contract(_document(f'<a id="b-{SPEC}"></a><a id="b-c1"></a>{ALLOW}', block), OWNER)


def test_non_owner_cannot_create_a_referencable_case():
    with pytest.raises(ValueError, match="requires a locally owned spec"):
        parse_behavior_contract(_document('<a id="b-c1"></a>' + EXPECTED, _behavior(_owned_case())), CONSUMER)


@pytest.mark.parametrize("target", ["b-missing", "b-r1"])
def test_reference_must_name_an_owned_case(tmp_path, target):
    root = _project(tmp_path)
    _write(root, OWNER, _owner_text())
    _write(root, CONSUMER, _consumer_text(target=target))
    with pytest.raises(DesignConsistencyError, match=rf"{CONSUMER}:5: case_ref '{SPEC}#{target}'.*owns"):
        enforce_design_consistency(root, load_project_config(root), complete=True)


def test_forward_reference_waits_only_for_pending_owner(tmp_path):
    root = _project(tmp_path)
    config = load_project_config(root)
    candidate = (CONSUMER, _consumer_text(target="b-missing"))
    enforce_design_consistency(root, config, candidate=candidate)
    _write(root, CONSUMER, candidate[1])
    with pytest.raises(DesignConsistencyError, match="planned document is missing"):
        enforce_design_consistency(root, config, complete=True)
    with pytest.raises(DesignConsistencyError, match="case_ref .*b-missing"):
        enforce_design_consistency(root, config, candidate=(OWNER, _owner_text()))


def test_new_case_owners_still_compare_across_specs(tmp_path):
    root = _project(tmp_path)
    config = load_project_config(root)
    peer = "docs/design/other.md"
    config["wave_config"]["1"].append({
        "node_id": "design:other", "output": peer, "title": "Other", "behavior_owners": ["other"],
    })
    _write(root, OWNER, _owner_text())
    _write(root, CONSUMER, _consumer_text())
    _write(root, peer, _document(
        '<a id="b-other"></a><a id="b-c1"></a>The other owner rejects it.',
        _behavior(_owned_case(spec="other", outcome="reject"), owns=["other"]),
    ))
    with pytest.raises(DesignConsistencyError, match=rf"{OWNER}:5 .*conflicts with {peer}:5"):
        enforce_design_consistency(root, config, complete=True)


@pytest.mark.parametrize("anchored", [False, True])
def test_bad_reference_or_anchor_is_retried_once(tmp_path, monkeypatch, anchored):
    root = _project(tmp_path)
    _write(root, OWNER, _owner_text())
    prompts = []

    def fake(command, prompt):
        assert command == "fake-ai"
        prompts.append(prompt)
        if len(prompts) == 1:
            return _consumer_text(target="b-typo", anchored=anchored)
        assert f"Available owner case_ref values: ['{SPEC}#b-c1']" in prompt
        assert ("b-typo" if anchored else 'anchor <a id="b-r1"></a>') in prompt
        assert not (root / CONSUMER).exists()
        return _consumer_text()

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake)
    generate_wave(root, 2)
    assert len(prompts) == 2
    assert enforce_design_consistency(root, load_project_config(root), complete=True).cross_document_cases == 1


def test_outcome_repair_receives_both_paragraphs_and_saves_valid_anchors(tmp_path, monkeypatch):
    root = _project(tmp_path)
    _write(root, OWNER, _owner_text())
    prompts = []
    consumer_passage = DENY + "\nThis is the consumer’s continuation."

    def fake(_command, prompt):
        prompts.append(prompt)
        if len(prompts) == 1:
            return _consumer_text(consumer_passage, outcome="reject")
        diagnostic = prompt.split("conflicts with", 1)[1]
        assert f"{ALLOW}\nThis is the owner’s continuation." in diagnostic
        assert consumer_passage in diagnostic
        return _consumer_text()

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake)
    generate_wave(root, 2)
    assert len(prompts) == 2
    saved = parse_behavior_contract((root / CONSUMER).read_text(), CONSUMER)
    assert saved.cases[0].quote == EXPECTED
    assert enforce_design_consistency(root, load_project_config(root), complete=True).cross_document_cases == 1


def test_unresolved_anchor_still_stops_the_check(tmp_path):
    root = _project(tmp_path)
    _write(root, OWNER, _owner_text())
    _write(root, CONSUMER, _document(
        '<a id="b-u1"></a>We disagree about the boundary.\nHold the release.',
        _behavior(unresolved=[{"documents": [OWNER, CONSUMER], "id": "b-u1"}]),
    ))
    with pytest.raises(DesignConsistencyError, match=rf"{CONSUMER}:5: unresolved disagreement") as raised:
        enforce_design_consistency(root, load_project_config(root), complete=True)
    assert raised.value.disagreements[0].quote == "We disagree about the boundary.\nHold the release."


def test_scoped_rewrite_saves_anchors_and_removes_resolved_dispute(tmp_path, monkeypatch):
    from tests.test_design_consistency import ALIGNED, DISPUTE, PEER, UNBOUNDED, _upstream_disagreement_project

    root = _upstream_disagreement_project(tmp_path)
    issue = {"documents": [OWNER, PEER], "id": "b-u1"}
    _write(root, PEER, _document(
        '<a id="b-input-validation"></a>' + UNBOUNDED, _behavior(owns=["input-validation"]),
    ))
    responses = []

    def fake(_command, prompt):
        if f"Reconcile the Markdown document at {PEER}." in prompt:
            responses.append("rewrite")
            assert DISPUTE + "\nHold the release." in prompt
            return _document('<a id="b-input-validation"></a>' + ALIGNED, _behavior(owns=["input-validation"]))
        responses.append("reporter")
        if ALIGNED not in prompt:
            return _document('<a id="b-u1"></a>' + DISPUTE + "\nHold the release.", _behavior(unresolved=[issue]))
        return _document("The test agrees with the earlier decision.", _behavior())

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake)
    generate_wave(root, 4)
    assert responses == ["reporter", "rewrite", "reporter"]
    saved = parse_behavior_contract((root / PEER).read_text(), PEER)
    assert list(saved.owns) == ["input-validation"]
    assert not parse_behavior_contract((root / CONSUMER).read_text(), CONSUMER).unresolved


@pytest.mark.parametrize("ending", ["", "\r\n"])
def test_annotation_preserves_original_bytes(tmp_path, monkeypatch, ending):
    root = _project(tmp_path)
    original = f"# Import\r\n\n## Overview\r\n\r\n{ALLOW}\n| AC-1 | {ALLOW} |{ending}"
    file = _write(root, OWNER, original)
    reply = _behavior(_owned_case(), owns=[SPEC]) + f"anchors: {{b-{SPEC}: 5, b-c1: [6, 2]}}"
    monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: reply)
    reconcile_design_artifact(root, "design:import")
    result = file.read_bytes().decode()
    assert strip_behavior_anchors(without_behavior_contract(result)).encode() == original.encode()
    assert '<a id="b-c1"></a>' + ALLOW in result
    assert parse_behavior_contract(result, OWNER).cases[0].location.startswith(f"{OWNER}:")


def test_body_readers_ignore_invisible_anchors(tmp_path):
    plain = (
        "---\ncodd:\n  type: design\n---\n"
        "# Design\n\n## /items\n\n- Actions: Submit\n"
        "Read https://example.test/path\nVisit /items/submit\n\n"
        "## Acceptance\n\n| ID | Acceptance | Trace |\n| --- | --- | --- |\n"
        "| AC-01 | Submit once | VB-01 operation_flow.submit |\n"
        "| VB-01 | Submit once | No duplicate |\n\n"
        "```yaml\noperation_flow:\n  operations: [{id: submit}]\n```\n"
    )
    anchored = plain.replace("Submit", '<a id="b-c1"></a>Submit', 1).replace(
        "Submit once", '<a id="b-c2"></a>Submit once',
    ).replace("Read ", '<a id="b-u1"></a>Read ').replace("/items/submit", '<a id="b-r1"></a>/items/submit')
    first = _write(tmp_path, "docs/design/plain.md", plain)
    second = _write(tmp_path, "docs/design/anchored.md", anchored)
    extractor = ScenarioExtractor(tmp_path)
    assert extractor._parse_screen_flow(first) == extractor._parse_screen_flow(second)
    assert extractor._parse_requirements(first) == extractor._parse_requirements(second)
    assert parse_screen_flow_routes(first) == parse_screen_flow_routes(second)
    assert extract_design_doc_metadata(first) == extract_design_doc_metadata(second)
    assert DesignMdExtractor().extract(first) == DesignMdExtractor().extract(second)
    assert design_prompt_excerpt(plain, 150) == design_prompt_excerpt(anchored, 150)
    assert design_reader_text(plain) == design_reader_text(anchored)
    summaries = _node_summaries(
        [Node("plain", "design_doc", str(first)), Node("anchored", "design_doc", str(second))], tmp_path,
    )
    assert summaries == {"plain": "- Actions: Submit", "anchored": "- Actions: Submit"}
    for parse in (parse_vb_table, parse_vb_references, _extract_sources,
                  DocumentUrlLinker().extract_urls, _parse_screen_flow_routes_from_text,
                  _extract_markdown_sections, _prose_evidence_blocks):
        assert parse(plain) == parse(anchored), parse.__name__
    for parse in (parse_acceptance_criteria, parse_requirement_units):
        assert parse(plain, "example") == parse(anchored, "example")
    assert _parse_markdown_token_row("| token-name | fallback |") == _parse_markdown_token_row(
        '| token-name | <a id="b-c1"></a>fallback |',
    )
    assert design_operation_flow(parse_frontmatter(plain), strict=True)[0] == design_operation_flow(
        parse_frontmatter(anchored), strict=True,
    )[0]
    for text in (plain, anchored):
        _validate_generated_body("Design", text, output_path=OWNER)


def test_anchored_evidence_reports_file_lines_with_a_body_only_flow():
    header = "---\ncodd:\n  type: design\n---\n"
    flow = "\n```yaml\noperation_flow:\n  operations: [{id: import}]\n```\n"
    text = header + _owner_text() + flow
    assert len(design_reader_text(text).splitlines()) > len(text.splitlines())
    expected_line = next(i for i, line in enumerate(text.splitlines(), 1) if '<a id="b-c1">' in line)
    contract = parse_behavior_contract(text, OWNER)
    assert contract.cases[0].location == f"{OWNER}:{expected_line}"


def test_plan_task_outputs_ignore_anchors(tmp_path):
    path = "docs/plan/tasks.md"
    original = "## P1 First task\nOutputs:\n  - result.txt\n"
    expected = DAG()
    _write(tmp_path, path, original)
    _add_plan_tasks(expected, tmp_path, {"plan_task_file": path})
    assert expected.nodes
    anchored = DAG()
    _write(tmp_path, path, original.replace("result.txt", '<a id="b-c1"></a>result.txt'))
    _add_plan_tasks(anchored, tmp_path, {"plan_task_file": path})
    assert expected.nodes == anchored.nodes
    assert expected.edges == anchored.edges


def test_record_origin_uses_visible_design_text(tmp_path):
    root = _project(tmp_path)
    text = _document("One sentence. A second sentence.")
    _write(root, OWNER, text)
    _write(root, CONSUMER, EXPECTED)
    before = design_documents(root)
    _write(root, OWNER, text.replace("A second", '<a id="b-c1"></a>A second'))
    assert before == design_documents(root)
