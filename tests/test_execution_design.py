"""Keep required operations and their preparation with the designers who can supply them."""

import json

import pytest
import yaml

from codd import generator
from codd.design_consistency import enforce_design_consistency
from codd.elicit.decisions import resolve_provisional_decisions
from codd.elicit.finding import Finding


MODEL = "docs/design/access.md"
INTERFACE = "docs/design/selection.md"
STRATEGY = "docs/test/test_strategy.md"


def _project(root, requirement, *, interface=False):
    waves = {
        1: [{"node_id": "design:access", "output": MODEL, "title": "Access", "behavior_owners": ["access"],
             "owns_operation_flow": True, "depends_on": ["req:archive"]}],
        3: [{"node_id": "test:test-strategy", "output": STRATEGY, "title": "Test strategy",
             "owns_operation_flow": False, "behavior_owners": [], "depends_on": ["design:access"]}],
    }
    if interface:
        waves[2] = [{
            "node_id": "design:selection", "output": INTERFACE, "title": "Selection",
            "behavior_owners": ["selection"], "owns_operation_flow": False, "depends_on": ["design:access"],
        }]
        waves[3][0]["depends_on"].append("design:selection")
    config = {
        "project": {"name": "archive", "type": "web" if interface else "generic"},
        "wave_config": waves, "generate": {"design_consistency": True}, "ai_command": "fake",
    }
    (root / "codd").mkdir()
    (root / "codd/codd.yaml").write_text(yaml.safe_dump(config))
    source = root / "docs/requirements/archive.md"
    source.parent.mkdir(parents=True)
    source.write_text("---\ncodd:\n  node_id: req:archive\n  type: requirement\n---\n\n" + requirement + "\n")
    return config


def _model(rule):
    return (
        f'# Access\n\n## Overview\n\n<a id="b-access"></a>{rule}\n\n'
        '```yaml\noperation_flow:\n  operations: [{id: read}]\n```\n\n'
        '```codd-behavior\nowns: [access]\ncases: []\nunresolved: []\n```\n'
    )


def _strategy(evidence, *, conflict=False):
    reports = [{"id": "b-gap", "documents": [MODEL, INTERFACE]}] if conflict else []
    anchor = '<a id="b-gap"></a>' if conflict else ""
    return (
        f"# Test strategy\n\n## Overview\n\n{anchor}{evidence}\n\n## 2. Acceptance Criteria\n\n"
        "| ID | Behavior | Scenario |\n| --- | --- | --- |\n| VB-READ | Read the archive | Read |\n\n"
        "```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n\n"
        "```codd-behavior\nowns: []\ncases: []\n" + yaml.safe_dump({"unresolved": reports}) + "```\n"
    )


@pytest.mark.parametrize("initially_complete", [True, False])
def test_selection_stays_with_the_interface_when_strategy_reports_it(tmp_path, monkeypatch, initially_complete):
    promise = "A reader can view an individual document directly. Deny access to another reader's document."
    config = _project(tmp_path, promise, interface=True)
    list_only = "The only request is GET /library. It cannot select a document."
    selection = "GET /library?item={id} opens the selected document for its reader and denies other readers."
    report = "The access design requires individual retrieval but the selection design only permits the list."
    calls = []

    def interface(rule):
        return (
            f'# Selection\n\n## Overview\n\n<a id="b-selection"></a>{rule}\n\n'
            '```codd-behavior\nowns: [selection]\ncases: []\nunresolved: []\n```\n'
        )

    def generate(command, prompt):
        assert command == "fake"
        if prompt.startswith(f"Reconcile the Markdown document at {INTERFACE}."):
            calls.append("rewrite")
            assert all(value in prompt for value in (promise, report, list_only, MODEL, INTERFACE))
            assert "Decide details left to this owner without adding requirements" in prompt
            assert "Respect explicit constraints and deliberate omissions" in prompt
            assert "Keep missing support in unresolved only when an explicit requirement needs it" in prompt
            return interface(selection)
        if "Node ID: design:access" in prompt:
            calls.append("model")
            assert "exact bare public name" not in prompt
            return _model(promise)
        if "Node ID: design:selection" in prompt:
            calls.append("interface")
            assert "direct invocation, input or selection, authorization and denial, transitions and outputs" in prompt
            assert "Do not emit operation_flow here" in prompt
            assert "defer essential design choices to implementation or tests" in prompt
            return interface(selection if initially_complete else list_only)
        assert "Node ID: test:test-strategy" in prompt
        calls.append("strategy")
        assert "between those two design paths" in prompt and "An omission alone is no conflict" in prompt
        assert "never assign design edits to implementation or tests" in prompt
        assert "Browser tests use real browser automation" in prompt
        if selection not in prompt:
            assert list_only in prompt
            return _strategy(report, conflict=True)
        return _strategy("Exercise the selection design with the owner and a different reader in separate sessions.")

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    generator.generate_wave(tmp_path, 1)
    original = (tmp_path / MODEL).read_bytes()
    generator.generate_wave(tmp_path, 2)
    generator.generate_wave(tmp_path, 3)
    assert calls == ["model", "interface", "strategy"] + ([] if initially_complete else ["rewrite", "strategy"])
    assert (tmp_path / MODEL).read_bytes() == original
    assert (tmp_path / INTERFACE).read_text().count(selection) == 1
    assert selection not in (tmp_path / STRATEGY).read_text()
    assert report not in (tmp_path / STRATEGY).read_text()
    assert enforce_design_consistency(tmp_path, config, complete=True).owned_specifications == 2


@pytest.mark.parametrize("specified", [False, True])
def test_execution_conditions_reach_decision_owner_and_strategy(tmp_path, monkeypatch, specified):
    requirement = "Automatically read 5000 records nightly and finish within one minute."
    environment = "Use the external event from the designated staging service."
    if specified:
        requirement += " " + environment
    config = _project(tmp_path, requirement)
    choice = environment if specified else "Use an isolated local timer that actually starts the reader."
    finding = Finding("timing", "coverage_gap", "medium", question="Where is the run measured?",
                      related_requirement_ids=["req:archive"])
    prompts = []

    def decide(prompt):
        prompts.append(prompt)
        assert requirement in prompt
        assert "Preserve specified environments, external triggers, inputs, load and timing" in prompt
        assert "A time of day or operating procedure alone" in prompt
        assert "isolated environment this run can prepare" in prompt
        return json.dumps({"decisions": [{
            "id": "timing", "status": "decided", "decision": choice, "reason": "Measure the required run.",
        }]})

    result = resolve_provisional_decisions(tmp_path, [finding], requirements_context=requirement, invoke=decide)
    assert result.added_decisions == {"timing": choice}

    def generate(command, prompt):
        assert command == "fake"
        prompts.append(prompt)
        assert choice in prompt
        if "Node ID: design:access" in prompt:
            assert requirement in prompt
            assert "Keep specified environments, external triggers, inputs, load and timing" in prompt
            assert "prepare in isolation for real execution" in prompt
            assert "existing deployment, credentials, resident service or specific tool" in prompt
            return _model("Run the reader according to the recorded timing decision.")
        assert "Node ID: test:test-strategy" in prompt
        assert "by its specified name from this installation" in prompt
        assert "Observe real startup, processing, outputs and any required load and elapsed time" in prompt
        assert "observe the actual trigger and its effects together" in prompt
        assert "only where the choice is open" in prompt
        assert "manual call or simulation, change live schedules or count unavailable evidence as a pass" in prompt
        assert "a required environment" in prompt
        return _strategy("Observe the scheduled run and measure processing from launch to exit.")

    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    for wave in (1, 3):
        generator.generate_wave(tmp_path, wave)
    assert len(prompts) == 3
    assert enforce_design_consistency(tmp_path, config, complete=True).documents == 2
