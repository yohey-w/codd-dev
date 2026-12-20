"""Runtime values in examples owned by a design document."""

import pytest
import yaml

from codd import generator
from codd.design_consistency import DesignConsistencyError, enforce_design_consistency
from tests.test_design_consistency import _write


RULE = "When the literal form of a runtime-generated value is incidental"


def test_generation_guides_both_the_example_owner_and_the_format_owner(tmp_path, monkeypatch):
    config = {"wave_config": {
        "1": [{"node_id": "design:export", "output": "docs/design/export.md", "title": "Export",
               "behavior_owners": ["export"], "owns_operation_flow": True,
               "required_artifact_scope": {"project_scope": "Open an exported file."}}],
        "2": [{"node_id": "design:paths", "output": "docs/design/paths.md", "title": "Paths",
               "behavior_owners": ["paths"], "owns_operation_flow": False, "depends_on": ["design:export"]}],
    }}
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    prompts = []
    replies = iter([
        '## Export\n<a id="b-export"></a>Open the path returned by exporting the first page.\n'
        '<a id="b-empty"></a>Reject an empty path.\n'
        '```yaml\noperation_flow:\n  operations: [{id: open}]\n```\n'
        '```codd-behavior\nowns: [export]\ncases:\n'
        '  - {id: b-empty, spec: export, surface: Open, input: [""], conditions: {}, outcome: reject}\n```\n',
        '## Paths\n<a id="b-paths"></a>Export returns an absolute path.\n'
        '<a id="b-invalid"></a>An empty path is invalid.\n'
        '```codd-behavior\nowns: [paths]\ncases:\n'
        '  - {id: b-invalid, case_ref: "export#b-empty", outcome: reject}\n```\n',
    ])

    def generate(_command, prompt):
        prompts.append(prompt)
        return next(replies)

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    for wave in (1, 2):
        generator.generate_wave(tmp_path, wave, ai_command="fake-ai")

    first, second = prompts
    assert "Emit operation_flow for the operations assigned here" in first
    assert "Do not emit operation_flow here" in second
    assert "Open the path returned by exporting the first page." in second
    assert 'input: [""]' in second
    for prompt in (first, second):
        instructions = prompt.split("Dependency documents:", 1)[0]
        [rule] = [line for line in instructions.splitlines() if RULE in line]
        assert "name the step that produces it and reuse its actual result" in rule
        assert "prose and your own case `input` and `conditions`" in rule
        assert "without inventing a fixed input" in rule
        assert "formats and examples compatible with upstream specifications and valid examples" in rule
        assert "Keep specified values, formats, boundary cases and deliberately invalid inputs concrete" in rule
        assert "use a list for input" in instructions and "include every distinguishing condition" in instructions
        assert "copy only the exact case_ref" in instructions
        assert "Record every unresolved disagreement" in instructions
    assert enforce_design_consistency(tmp_path, config, complete=True).cross_document_cases == 1


@pytest.mark.parametrize(("output", "owners", "managed"), [
    ("docs/design/application.md", (), True),
    ("docs/design/unassigned.md", None, True),
    ("docs/design/legacy.md", ("export",), False),
    ("docs/operations/runbook.md", (), True),
    ("docs/plan/steps.md", (), True),
    ("docs/test/test_strategy.md", None, True),
    ("docs/test/acceptance.md", (), True),
])
def test_runtime_example_rule_stays_out_of_other_prompts(output, owners, managed):
    artifact = generator.WaveArtifact(1, "node", output, "Document", [], [], behavior_owners=owners)
    prompt = generator._build_generation_prompt(artifact, [], [], behavior_contract=managed)
    assert RULE not in prompt
    if managed:
        assert "copy only the exact case_ref" in prompt
        assert "Record every unresolved disagreement" in prompt


def test_reported_conflict_survives_revisions_to_the_last_owner(tmp_path, monkeypatch):
    designs = {
        "capture": '<a id="b-sample"></a>Capture a sample at the clock reading "noon".',
        "replay": "Replay the sample recorded at 'noon'.",
        "clock": "The clock returns integer seconds since midnight.",
        "storage": "Store the clock reading as an integer.",
    }
    sample = {"id": "b-sample", "spec": "capture", "surface": "Capture", "input": ["noon"],
              "conditions": {"source": "clock"}, "outcome": "accept"}
    waves = {}
    originals = {}
    for wave, (name, rule) in enumerate(designs.items(), 1):
        path = f"docs/design/{name}.md"
        waves[wave] = [{"node_id": name, "title": name, "output": path, "behavior_owners": [name]}]
        block = {"owns": [name], "cases": [sample] if name == "capture" else []}
        originals[path] = f'## Rule\n<a id="b-{name}"></a>{rule}\n```codd-behavior\n{yaml.safe_dump(block)}```\n'
        _write(tmp_path, path, originals[path])
    paths = list(originals)
    reporter = "docs/test/test_strategy.md"
    waves[5] = [{"node_id": "test:test-strategy", "title": "Review", "output": reporter,
                 "depends_on": list(designs)}]
    config = {"generate": {"design_consistency": True}, "wave_config": waves}
    _write(tmp_path, "codd/codd.yaml", yaml.safe_dump(config))
    conflict = "The clock cannot produce the literal 'noon' used by capture and replay."
    report = {"owns": {}, "cases": [], "unresolved": [{"id": "b-time", "documents": paths}]}
    revised = "Store the actual reading from the clock."
    calls = []

    def generate(_command, prompt):
        assert RULE not in prompt
        if prompt.startswith(f"Reconcile the Markdown document at {paths[-1]}."):
            calls.append("storage")
            return originals[paths[-1]].replace(designs["storage"], revised)
        assert "Node ID: test:test-strategy" in prompt
        assert all(designs[name] in prompt for name in ("capture", "replay", "clock"))
        assert (revised if calls else designs["storage"]) in prompt
        calls.append("report")
        return f'## Review\n<a id="b-time"></a>{conflict}\n```codd-behavior\n{yaml.safe_dump(report)}```\n'

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    with pytest.raises(DesignConsistencyError, match="failed after 2 attempts") as raised:
        generator.generate_wave(tmp_path, 5, ai_command="fake-ai")
    issue, = raised.value.disagreements
    assert (issue.reporter, issue.documents, issue.quote) == (reporter, tuple(paths), conflict)
    assert calls == ["report", "storage", "report", "storage", "report"]
    assert all((tmp_path / path).read_text() == text for path, text in originals.items())
    assert not (tmp_path / reporter).exists()
