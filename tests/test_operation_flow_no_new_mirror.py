from pathlib import Path
from types import SimpleNamespace

from click.testing import CliRunner
import pytest
import yaml

from codd import propagator
from codd.cli import main
from codd.design_consistency import validate_document_role
from codd.drift import run_drift
from codd.e2e_extractor import ScenarioExtractor
from codd.extractor import DocumentUrlLinker
from codd.fix.design_updater import DesignUpdateError, apply_update, update_design_doc
from codd.fix.phenomenon_parser import PhenomenonAnalysis
from codd.frontmatter import design_operation_flow, design_reader_text, parse_frontmatter
from codd.generator import WaveArtifact, _DesignRewrite, _render_document, generate_wave
from codd.greenfield.pipeline import GreenfieldPipeline
from codd.implementer import ImplementSpec, _select_screen_flow_routes_for_spec
from codd.llm.criteria_expander import _operations_from_frontmatter
from codd.restore import restore_wave
from codd.screen_flow_validator import parse_screen_flow_routes


ARTIFACT = WaveArtifact(1, "design:printing", "docs/design/printing.md", "Printing", [], [])
PROSE = "# Printing\n\n## Overview\n\nPrint the sheet.\n\n"
ROLE = "```codd-behavior\nowns: {}\ncases: []\n```\n\n"
FLOW = {"operations": [{"id": "print", "route": "/paper"}]}


def _fence(flow):
    return "```yaml\n" + yaml.safe_dump({"operation_flow": flow}, sort_keys=False) + "```\n"


def _write(path, text):
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project(root, artifact=ARTIFACT, **settings):
    return _write(root / "codd/codd.yaml", yaml.safe_dump({
        "ai_command": "mock",
        "scan": {"doc_dirs": ["docs"], "source_dirs": ["src"]},
        "wave_config": {1: [{"node_id": artifact.node_id, "output": artifact.output, "title": artifact.title}]},
        **settings,
    }))


def _fix(path, proposed):
    return update_design_doc(
        path, phenomenon_text="Revise the document", analysis=PhenomenonAnalysis(),
        ai_invoke=lambda _: proposed,
    )


@pytest.mark.parametrize(("run", "module", "status"), [
    (generate_wave, "generator", "generated"),
    (restore_wave, "restore", "restored"),
])
def test_force_preserves_a_legacy_mirror_through_symlink(tmp_path, monkeypatch, run, module, status):
    _project(tmp_path)
    meta = "---\ncodd:\n  node_id: extracted:facts\n  source: extracted\n---\n\n"
    _write(tmp_path / "codd/extracted/facts.md", meta + PROSE)
    backing = _write(
        tmp_path / "archive" / "printing.backup",
        _render_document(ARTIFACT, [], [], PROSE + _fence(FLOW), keep_operation_flow_mirror=True),
    )
    output = tmp_path / ARTIFACT.output
    output.parent.mkdir(parents=True)
    output.symlink_to(backing)
    revised = {"operations": [{"id": "print_revised"}]}
    monkeypatch.setattr(f"codd.{module}._invoke_ai_command", lambda *_: PROSE + _fence(revised))

    assert [item.status for item in run(tmp_path, 1, force=True)] == [status]
    assert output.is_symlink()
    assert parse_frontmatter(backing.read_text()).mapping["codd"]["operation_flow"] == revised


def test_criteria_uses_its_legacy_metadata_before_body_fallback():
    text = (
        "---\ncodd:\n  type: design\n  operation_flow: {operations: [{id: legacy}]}\n"
        "note: value --- example\nexample_date: 2026-02-30\n---\n\n"
        + PROSE + _fence(FLOW)
    )
    assert _operations_from_frontmatter(text) == [{"id": "legacy"}]
    assert design_reader_text(text) == text


def test_propagation_rejects_final_text_that_loses_frontmatter(tmp_path):
    body = PROSE + _fence(FLOW)
    original = "\ufeff" + _render_document(ARTIFACT, [], [], body)
    path = _write(tmp_path / ARTIFACT.output, original)

    with pytest.raises(ValueError, match="rewrite must retain"):
        propagator._write_updated_doc(path, original, body.replace("sheet", "document"))

    assert path.read_text() == original
    assert design_operation_flow(path.read_text())[0] == FLOW


def test_fix_rejects_final_text_whose_mirror_hides_body(tmp_path):
    original = _render_document(ARTIFACT, [], [], PROSE + _fence(FLOW))
    path = _write(tmp_path / ARTIFACT.output, original)
    proposed = original.replace("---\ncodd:", "---\noperation_flow: {operations: []}\ncodd:", 1)

    with pytest.raises(DesignUpdateError, match="rewrite must retain"):
        _fix(path, proposed)

    assert path.read_text() == original


@pytest.mark.parametrize("writer", ["propagate", "fix", "reconcile"])
def test_rewrites_can_remove_the_last_operation(tmp_path, monkeypatch, writer):
    original = _render_document(ARTIFACT, [], [], PROSE + ROLE + _fence(FLOW))
    body = PROSE + ROLE + _fence({"operations": []})
    path = _write(tmp_path / ARTIFACT.output, original)
    if writer == "propagate":
        propagator._write_updated_doc(path, original, body)
    elif writer == "fix":
        apply_update(_fix(path, _render_document(ARTIFACT, [], [], body)))
    else:
        first = len((PROSE + ROLE).splitlines()) + 1
        allowed = set(range(first - 1, len(parse_frontmatter(original).body.splitlines()) + 1))
        monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: body)
        rewrite = _DesignRewrite(original, "Remove the operation", (allowed, allowed))
        path.write_text(rewrite.draft(ARTIFACT, [], "mock", None, tmp_path))

    saved = path.read_text()
    assert design_operation_flow(saved)[0] == {"operations": []}
    assert validate_document_role(ARTIFACT, saved, required=True).operations == {}


@pytest.mark.parametrize(("replacement", "message"), [
    ("", "rewrite must retain"),
    (_fence({"operations": [{"route": "/paper"}]}), "require a stable id"),
    (_fence({"operations": [{"id": "print"}, {"id": "print"}]}), "duplicate operation_flow id"),
    (_fence(FLOW) * 2, "Only one operation_flow body declaration"),
])
def test_rewrites_use_the_gate_to_reject_invalid_declarations(tmp_path, replacement, message):
    original = _render_document(ARTIFACT, [], [], PROSE + _fence(FLOW))
    path = _write(tmp_path / ARTIFACT.output, original)

    with pytest.raises(DesignUpdateError, match=message):
        _fix(path, _render_document(ARTIFACT, [], [], PROSE + replacement))

    assert path.read_text() == original


@pytest.mark.parametrize("mode", ["update", "verify", "greenfield"])
@pytest.mark.parametrize("unusable", ["empty-response", "lost-flow"])
def test_propagation_stops_on_unusable_response(tmp_path, monkeypatch, mode, unusable):
    _project(tmp_path)
    original = _render_document(ARTIFACT, [], [], PROSE + _fence(FLOW))
    docs = [
        propagator.AffectedDoc(
            f"design:{name}", f"docs/design/{name}.md", "Printing", [name], [name], [f"src/{name}/main.py"],
        )
        for name in ("one", "two", "three")
    ]
    paths = [_write(tmp_path / doc.path, original) for doc in docs]
    monkeypatch.setattr(propagator, "_get_changed_files", lambda *_: ["src/one/main.py"])
    monkeypatch.setattr(propagator, "_find_design_docs_by_modules", lambda *_: docs)
    monkeypatch.setattr(propagator, "_get_code_diff", lambda *_: "source diff")
    monkeypatch.setattr(propagator, "_resolve_ai_command", lambda *_, **__: "mock")
    monkeypatch.setattr(propagator, "_classify_docs_by_band", lambda *_: [
        propagator.VerifiedDoc(doc, "green", 1.0, 5) for doc in docs
    ])
    valid = PROSE.replace("sheet", "document") + _fence(FLOW)
    calls = []

    def fake_response(*args):
        calls.append(args)
        return (valid, "" if unusable == "empty-response" else PROSE, valid)[len(calls) - 1]

    def unexpected_commit(*args, **kwargs):
        pytest.fail("Propagate tried to commit an unsuccessful batch")

    monkeypatch.setattr(propagator, "_invoke_ai_command", fake_response)
    monkeypatch.setattr(propagator, "run_commit", unexpected_commit)
    message = "empty output" if unusable == "empty-response" else "rewrite must retain"
    if mode == "greenfield":
        pipeline = SimpleNamespace(propagate_runner=None, ai_command="mock")
        stage = {}
        GreenfieldPipeline._stage_propagate(pipeline, tmp_path, stage, {})
        assert stage["status"] == "warning"
        assert message in stage["detail"]
    else:
        result = CliRunner().invoke(main, ["propagate", "--path", str(tmp_path), "--" + mode])
        assert result.exit_code == 1
        assert message in result.output
    assert len(calls) == 2
    assert [path.read_text() != original for path in paths] == [True, False, False]


@pytest.mark.parametrize(("route", "comment", "pattern"), [
    ('"/paper"', "", None),
    ('"/paper"', "", DocumentUrlLinker.DEFAULT_URL_PATTERN),
    ('"\\u002fpaper"', "", None),
    ("/paper", '    # Example: "/not-a-route"\n', None),
    ('"/paper"', "", r"^      route: (/[^\s]+)$"),
], ids=["quoted", "explicit-default", "escaped", "comment", "indentation"])
def test_drift_reads_generated_yaml_like_the_legacy_mirror(tmp_path, monkeypatch, route, comment, pattern):
    settings = {"enabled": True}
    if pattern is not None:
        settings["url_pattern"] = pattern
    config = _project(tmp_path, document_url_linking=settings)
    body = PROSE + f"```yaml\noperation_flow:\n  operations:\n  - id: print\n    route: {route}\n{comment}```\n"
    monkeypatch.setattr("codd.generator._invoke_ai_command", lambda *_: body)
    monkeypatch.setattr("codd.drift._publish_drift_events", lambda *_: None)
    generate_wave(tmp_path, 1)

    output = tmp_path / ARTIFACT.output
    saved = output.read_text()
    assert "operation_flow" not in parse_frontmatter(saved).mapping["codd"]
    result = run_drift(tmp_path, config.parent)
    assert result.exit_code == 1
    assert result.design_urls == ["/paper"]
    assert [(row.kind, row.url) for row in result.drift] == [("design-only", "/paper")]
    assert output.read_text() == saved


@pytest.mark.parametrize("variant", ["normal", "escaped", "before-cutoff"])
def test_screen_consumers_match_the_ordered_legacy_routes(tmp_path, variant):
    route = '"\\u002fpaper"' if variant == "escaped" else "/paper"
    prefix = " ".join(f"`/other{number}`" for number in range(20)) + "\n\n" if variant == "before-cutoff" else ""
    body = PROSE + prefix + f"```yaml\noperation_flow:\n  operations: [{{id: print, route: {route}}}]\n```\n"
    path = tmp_path / "docs/extracted/screen-flow.md"
    spec = ImplementSpec("design:widget", ["src/widget"])

    def observations(document):
        _write(path, document)
        return (
            ScenarioExtractor(tmp_path).extract().scenarios,
            parse_screen_flow_routes(path),
            _select_screen_flow_routes_for_spec(spec, "# Widget", document),
        )

    legacy = _render_document(ARTIFACT, [], [], body, keep_operation_flow_mirror=True)
    body_only = _render_document(ARTIFACT, [], [], body)
    scenarios, routes, hints = observations(body_only)
    assert (scenarios, routes, hints) == observations(legacy)
    assert len(scenarios) == (21 if variant == "before-cutoff" else 1)
    assert len(hints) == (20 if variant == "before-cutoff" else 1)
    assert hints[0] == "/paper"


def test_ui_route_matching_reads_the_design_as_well_as_screen_flow():
    screen_flow = "# Screen Flow\n\n`/other`, `/paper`\n"
    design = _render_document(ARTIFACT, [], [], PROSE + (
        '```yaml\noperation_flow: {operations: [{id: print, route: "\\u002fpaper"}]}\n```\n'
    ))
    spec = ImplementSpec("design:widget", ["src/widget"])
    assert _select_screen_flow_routes_for_spec(spec, design, screen_flow) == ["/paper"]


def test_text_reader_uses_the_generator_serializer_including_restoration_metadata():
    restoration = {"provenance": {"origin": "initial design"}, "open_questions": ["確認事項"]}
    body = PROSE + _fence(FLOW)
    normal = _render_document(ARTIFACT, [], [], body, restoration)
    legacy = _render_document(ARTIFACT, [], [], body, restoration, keep_operation_flow_mirror=True)
    assert design_reader_text(normal) == legacy
    assert design_reader_text(legacy) == legacy
    assert design_reader_text(_render_document(ARTIFACT, [], [], PROSE, restoration)) == (
        _render_document(ARTIFACT, [], [], PROSE, restoration)
    )
