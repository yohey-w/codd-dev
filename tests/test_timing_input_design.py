"""A run can reach a clock-driven trigger at any moment, through the design that owns the launch."""

import pytest
import yaml

from codd import generator
from codd.project_types import load_capabilities


OPERATION = "docs/design/collection.md"
LAUNCH = "docs/design/launch.md"
STRATEGY = "docs/test/test_strategy.md"
REQUIREMENT = "Collect the meter readings of the previous day automatically every night."
INPUT = "take that timing as input"
ANY_MOMENT = "runnable on any date and at any time"


def _project(root, *, managed=True):
    entries = [
        ("design:collection", OPERATION, "Collection", ["collection"], True, ["req:meters"]),
        ("design:launch", LAUNCH, "Launch", ["launch"], False, ["design:collection"]),
        ("test:test-strategy", STRATEGY, "Test strategy", [], False, ["design:collection", "design:launch"]),
    ]
    waves = {
        number: [{
            "node_id": node, "output": output, "title": title, "depends_on": depends,
            **({"behavior_owners": owners, "owns_operation_flow": flow} if managed else {}),
        }]
        for number, (node, output, title, owners, flow, depends) in enumerate(entries, 1)
    }
    config = {
        "project": {"name": "meters", "type": "generic"}, "wave_config": waves,
        "generate": {"design_consistency": managed}, "ai_command": "fake",
    }
    (root / "codd").mkdir()
    (root / "codd/codd.yaml").write_text(yaml.safe_dump(config))
    source = root / "docs/requirements/meters.md"
    source.parent.mkdir(parents=True)
    source.write_text(f"---\ncodd:\n  node_id: req:meters\n  type: requirement\n---\n\n{REQUIREMENT}\n")


def _design(title, name, text, *, flow=False):
    operation = "```yaml\noperation_flow:\n  operations: [{id: collect}]\n```\n\n" if flow else ""
    return (
        f'# {title}\n\n## Overview\n\n<a id="b-{name}"></a>{text}\n\n{operation}'
        f'```codd-behavior\nowns: [{name}]\ncases: []\nunresolved: []\n```\n'
    )


def _strategy(text, *, conflict=False):
    reports = [{"id": "b-gap", "documents": [OPERATION, LAUNCH]}] if conflict else []
    anchor = '<a id="b-gap"></a>' if conflict else ""
    return (
        f"# Test strategy\n\n## Overview\n\n{anchor}{text}\n\n## 2. Acceptance Criteria\n\n"
        "| ID | Behavior | Scenario |\n| --- | --- | --- |\n| VB-RUN | Collect | Triggered run |\n\n"
        "```codd-test-environment\nversion: 1\npackages: []\nassets: []\n```\n\n"
        "```codd-behavior\nowns: []\ncases: []\n" + yaml.safe_dump({"unresolved": reports}) + "```\n"
    )


def _collect(root, monkeypatch, *, launch="Accept the start time and use midnight by default.", conflict=False):
    prompts = {}

    def respond(command, prompt):
        assert command == "fake"
        if prompt.startswith(f"Reconcile the Markdown document at {LAUNCH}."):
            prompts["reconcile"] = prompt
            return _design("Launch", "launch", "Accept the start time and use midnight by default.")
        if "Node ID: design:collection" in prompt:
            prompts["operation"] = prompt
            return _design("Collection", "collection", "Select the day before the trigger.", flow=True)
        if "Node ID: design:launch" in prompt:
            prompts["launch"] = prompt
            return _design("Launch", "launch", launch)
        assert "Node ID: test:test-strategy" in prompt
        prompts["strategy"] = prompt
        gap = conflict and launch in prompt
        return _strategy("The launch cannot reach the trigger." if gap else "Observe a triggered run.", conflict=gap)

    monkeypatch.setattr(generator, "_invoke_ai_command", respond)
    for wave in (1, 2, 3):
        generator.generate_wave(root, wave)
    return {name: " ".join(prompt.split()) for name, prompt in prompts.items()}


def test_owners_take_the_timing_as_input_and_the_strategy_uses_it(tmp_path, monkeypatch):
    _project(tmp_path)
    prompts = _collect(tmp_path, monkeypatch)
    for owner in ("operation", "launch"):
        text = prompts[owner]
        assert text.count(INPUT) == 1 and ANY_MOMENT not in text
        # The operating time, the connected path and the limits on new behavior stay in the same request.
        for phrase in ("keep its specified time as the default", "same decision, launch, arguments and completion",
                       "the automatic trigger you provide", "name the rule that does so and let it take that moment as input",
                       "are not added features", "Omit them only where an explicit constraint forbids them",
                       "Keep specified environments, external triggers, inputs, load and timing",
                       "Decide details left to this owner without adding requirements"):
            assert phrase in text
    text = prompts["strategy"]
    assert text.count(ANY_MOMENT) == 1 and INPUT not in text
    for phrase in ("through the timing input its design provides", "chosen moments to the product's own rule, as its design names it",
                   "confirm in the triggered run that the launch uses that rule",
                   "only when a requirement demands that observation", "An operating schedule alone does not",
                   "observe the actual trigger and its effects together",
                   "Never substitute a manual call or simulation, change live schedules or count unavailable evidence"):
        assert phrase in text


def test_reconciled_owner_can_add_the_missing_timing_input(tmp_path, monkeypatch):
    _project(tmp_path)
    prompts = _collect(tmp_path, monkeypatch, launch="The launch waits for midnight.", conflict=True)
    assert INPUT in prompts["reconcile"] and ANY_MOMENT not in prompts["reconcile"]
    assert "Keep missing support in unresolved only when an explicit requirement needs it" in prompts["reconcile"]
    assert "Accept the start time" in (tmp_path / LAUNCH).read_text()
    assert "cannot reach" not in (tmp_path / STRATEGY).read_text()


def test_documents_without_assigned_operations_keep_their_requests(tmp_path, monkeypatch):
    _project(tmp_path, managed=False)
    for text in _collect(tmp_path, monkeypatch).values():
        assert INPUT not in text and ANY_MOMENT not in text


@pytest.mark.parametrize("path,node", [("docs/test/load_plan.md", "test:load-plan"), (STRATEGY, "test:test-strategy")])
def test_only_the_managed_strategy_plans_when_checks_run(path, node):
    capabilities = load_capabilities("generic")
    for managed in (True, False):
        lines = generator._build_test_doc_block(
            capabilities, node_id=node, output_path=path, within_requirements=managed,
        )
        assert any(ANY_MOMENT in line for line in lines) == (managed and path == STRATEGY)
