"""Regression tests for planning a single source of screen transition rules."""

import pytest
import yaml

from codd.coverage_auditor import CoverageAuditor
from codd.validator import validate_project
from tests.test_plan_required_artifacts import (
    REGISTRY,
    _catalog_row,
    _cli,
    _entry,
    _project,
    _replies,
    _saved_plan,
    _select,
)


TRANSITIONS = "design:screen_transitions"
TRANSITION_NODE = "design:screen-transitions"
TRANSITION_PATH = "docs/detailed_design/screen_transitions.md"
OWNER = "design:workflow"
FLOW = "design:screen_flow_design"
FLOW_NODE = "design:screen-flow"
STRATEGY = "test:test-strategy"
FOLLOWUP = "design:rollout"
EDGES = "design:edge_listing"
OMIT = "omit_when_operation_flow_owned"


def _plan(
    root, monkeypatch, *, owner=True, registry=True, explicit=False, saved=True,
    legacy=False, other_omittable=False, flag_transitions=True, reassign_owner=False,
):
    catalog = [
        _catalog_row(FLOW, "Screen inventory."),
        _catalog_row(OWNER, "Rules for state changes."),
        _catalog_row(TRANSITIONS, "Concrete navigation edges.") | {"always_required": explicit},
    ]
    if flag_transitions and not legacy:
        catalog[-1][OMIT] = True
    if other_omittable:
        catalog.append(_catalog_row(EDGES, "Edge listings.") | {OMIT: True})
    if registry:
        catalog += [_catalog_row(REGISTRY, "Verification."), _catalog_row(FOLLOWUP, "Rollout.")]
    config_path = _project(root, catalog)
    config = yaml.safe_load(config_path.read_bytes())
    config["scan"]["doc_dirs"] = ["docs/"]
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    if saved:
        _select(root, monkeypatch, catalog, {row["id"] for row in catalog})
    if legacy:
        for row in config["required_artifacts"]["default_artifacts"]:
            if row["id"] == TRANSITIONS:
                row[OMIT] = True
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    flow = _entry(FLOW, FLOW_NODE, "docs/design/screen_flow_design.md")
    workflow = _entry(OWNER, OWNER, "docs/design/workflow.md") | {"owns_operation_flow": owner}
    transition = _entry(TRANSITIONS, TRANSITION_NODE, TRANSITION_PATH, FLOW_NODE) | {
        "conventions": [{"targets": [TRANSITION_NODE], "reason": "Blocked actions retain the current screen."}],
        "modules": ["navigation"],
    }
    waves = {"1": [flow], "2": [transition], "5": [workflow]}
    consumer_dependency = TRANSITION_NODE
    if other_omittable:
        # Saved plans can identify a candidate even when both names differ.
        edge_node = "design:dependency-edges" if saved else "design:edge-listing"
        waves["3"] = [_entry(EDGES, edge_node, "docs/design/dependency-edges.md", TRANSITION_NODE)]
        consumer_dependency = edge_node
    if registry:
        strategy_wave = "4" if other_omittable else "3"
        waves[strategy_wave] = [_entry(REGISTRY, STRATEGY, "docs/test/test_strategy.md", consumer_dependency, FLOW_NODE)]
        followup_wave = "6" if other_omittable else "4"
        waves[followup_wave] = [_entry(FOLLOWUP, FOLLOWUP, "docs/design/rollout.md", STRATEGY)]
    reasons = {"owns_actor_facing": "The imported records have no screen-specific copy."}
    if not owner:
        reasons["owns_operation_flow"] = "Navigation has no operational state changes."
    response = _saved_plan(waves, reasons) if saved else waves
    if reassign_owner:
        invalid = _saved_plan({
            **waves,
            "2": [transition | {"owns_operation_flow": True}],
            "5": [workflow | {"owns_operation_flow": False}],
        }, reasons)
        prompts = _replies(monkeypatch, invalid, response)
    else:
        prompts = _replies(monkeypatch, response)
    result = _cli(root, "--init", *(["--use-required-artifacts"] if saved else []))
    assert result.exit_code == 0, result.output
    if reassign_owner:
        assert len(prompts) == 2
        assert f"Move the design responsibilities of {TRANSITION_PATH}" in prompts[1]
    else:
        assert len(prompts) == 1
    config = yaml.safe_load(config_path.read_bytes())
    entries = {
        entry["node_id"]: (int(wave), entry)
        for wave, group in config["wave_config"].items() for entry in group
    }
    return config_path, entries, result.output


@pytest.mark.parametrize(("saved", "registry"), [(True, True), (True, False), (False, True)])
def test_y1_omits_transition_and_preserves_prerequisites(tmp_path, monkeypatch, saved, registry):
    _, entries, output = _plan(tmp_path, monkeypatch, saved=saved, registry=registry)

    assert TRANSITION_NODE not in entries
    assert all(
        dep["id"] != TRANSITION_NODE for _, entry in entries.values() for dep in entry.get("depends_on", [])
    )
    owner_wave, owner = entries[OWNER]
    assert owner["owns_operation_flow"] is True
    assert owner["conventions"] == [{"targets": [OWNER], "reason": "Blocked actions retain the current screen."}]
    assert owner["modules"] == ["navigation"]
    strategy_wave, strategy = entries[STRATEGY]
    dependencies = [dep["id"] for dep in strategy["depends_on"]]
    assert dependencies.count(FLOW_NODE) == dependencies.count(OWNER) == 1
    assert strategy_wave > owner_wave
    if registry:
        assert entries[FOLLOWUP][0] > strategy_wave
    omission, = [line for line in output.splitlines() if "Omitted " in line]
    assert TRANSITIONS in omission and owner["output"] in omission


@pytest.mark.parametrize(("owner", "explicit"), [(False, False), (True, True)])
def test_y2_keeps_transition_when_required(tmp_path, monkeypatch, owner, explicit):
    _, entries, output = _plan(tmp_path, monkeypatch, owner=owner, explicit=explicit)

    assert entries[TRANSITION_NODE][0] == 2
    assert TRANSITION_NODE in [dep["id"] for dep in entries[STRATEGY][1]["depends_on"]]
    assert "Omitted " not in output
    gaps = CoverageAuditor(tmp_path).audit_required_artifacts([{"id": TRANSITIONS}], tmp_path)
    assert [gap.artifact_id for gap in gaps] == [TRANSITIONS]


@pytest.mark.parametrize("saved", [True, False])
def test_y3_audit_exempts_only_omitted_transition(tmp_path, monkeypatch, saved):
    _plan(tmp_path, monkeypatch, saved=saved)
    artifacts = [{"id": TRANSITIONS}, {"id": OWNER}]

    gaps = CoverageAuditor(tmp_path).audit_required_artifacts(artifacts, tmp_path)

    assert [gap.artifact_id for gap in gaps] == [OWNER]


def test_y3_validate_accepts_completed_plan_without_transition(tmp_path, monkeypatch):
    config_path, entries, _ = _plan(tmp_path, monkeypatch)
    for node, (_, entry) in entries.items():
        if node == TRANSITION_NODE:
            continue
        path = tmp_path / entry["output"]
        path.parent.mkdir(parents=True, exist_ok=True)
        metadata = {
            "node_id": node,
            "type": "test" if node == STRATEGY else "design",
            "depends_on": entry.get("depends_on", []),
        }
        path.write_text("---\n" + yaml.safe_dump({"codd": metadata}) + "---\n\n# Design\n", encoding="utf-8")

    validation = validate_project(tmp_path, config_path.parent)

    assert not [issue for issue in validation.issues if issue.level in {"ERROR", "BLOCKED"}]


def test_y3_rejects_omitting_the_operation_flow_owner(tmp_path, monkeypatch):
    _, entries, _ = _plan(tmp_path, monkeypatch, reassign_owner=True)

    assert TRANSITION_NODE not in entries
    assert entries[OWNER][1]["owns_operation_flow"] is True


def test_y3_does_not_exempt_missing_artifacts_in_another_plan(tmp_path, monkeypatch):
    config_path, _, _ = _plan(tmp_path, monkeypatch)
    config = yaml.safe_load(config_path.read_bytes())
    config["wave_config"]["1"][0]["title"] = "Replacement plan"
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")

    gaps = CoverageAuditor(tmp_path).audit_required_artifacts([{"id": TRANSITIONS}], tmp_path)
    assert [gap.artifact_id for gap in gaps] == [TRANSITIONS]


def test_y3_rejects_omitting_a_pinned_verifiable_behavior_registry(tmp_path, monkeypatch):
    catalog = [_catalog_row(OWNER, "Workflow rules."), _catalog_row(EDGES, "Behavior registry.") | {OMIT: True}]
    config_path = _project(tmp_path, catalog)
    config = yaml.safe_load(config_path.read_bytes())
    registry_path = "docs/test/custom_registry.md"
    config["test_coverage"] = {"docs": [registry_path]}
    config["plan"]["init_retry"]["max_retries"] = 0
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    _select(tmp_path, monkeypatch, catalog, {OWNER, EDGES})
    waves = {
        "1": [_entry(OWNER, OWNER, "docs/design/workflow.md") | {"owns_operation_flow": True}],
        "2": [_entry(EDGES, EDGES, registry_path, OWNER)],
    }
    _replies(monkeypatch, _saved_plan(waves, {"owns_actor_facing": "No actor-facing copy."}))

    result = _cli(tmp_path, "--init", "--use-required-artifacts")

    assert result.exit_code != 0
    assert "a verifiable-behavior registry cannot be omitted" in result.output
    assert "wave_config" not in yaml.safe_load(config_path.read_bytes())


@pytest.mark.parametrize("saved", [True, False])
def test_y5_uses_attribute_instead_of_artifact_name(tmp_path, monkeypatch, saved):
    _, entries, output = _plan(
        tmp_path, monkeypatch, saved=saved, other_omittable=True, flag_transitions=False,
    )

    assert TRANSITION_NODE in entries
    assert "design:dependency-edges" not in entries
    assert "design:edge-listing" not in entries
    assert [dep["id"] for dep in entries[STRATEGY][1]["depends_on"]] == [FLOW_NODE, TRANSITION_NODE, OWNER]
    omission, = [line for line in output.splitlines() if "Omitted " in line]
    assert f"[{EDGES}]" in omission and f"[{TRANSITIONS}]" not in omission
    gaps = CoverageAuditor(tmp_path).audit_required_artifacts([{"id": EDGES}, {"id": TRANSITIONS}], tmp_path)
    assert [gap.artifact_id for gap in gaps] == [TRANSITIONS]


def test_y5_rewires_chains_of_omitted_candidates(tmp_path, monkeypatch):
    _, entries, output = _plan(tmp_path, monkeypatch, other_omittable=True)

    assert TRANSITION_NODE not in entries and "design:dependency-edges" not in entries
    assert [dep["id"] for dep in entries[STRATEGY][1]["depends_on"]] == [FLOW_NODE, OWNER]
    assert entries[OWNER][0] < entries[STRATEGY][0] < entries[FOLLOWUP][0]
    assert len([line for line in output.splitlines() if "Omitted " in line]) == 2


def test_y5_does_not_borrow_omission_from_current_catalog(tmp_path, monkeypatch):
    _, entries, output = _plan(tmp_path, monkeypatch, legacy=True)

    assert TRANSITION_NODE in entries
    assert "Omitted " not in output
    gaps = CoverageAuditor(tmp_path).audit_required_artifacts([{"id": TRANSITIONS}], tmp_path)
    assert [gap.artifact_id for gap in gaps] == [TRANSITIONS]


@pytest.mark.parametrize("saved", [False, True])
def test_y5_rejects_non_boolean_candidate_attribute(tmp_path, monkeypatch, saved):
    catalog = [_catalog_row(EDGES, "Edge listings.") | {OMIT: True if saved else "true"}]
    _project(tmp_path, catalog)
    if saved:
        _select(tmp_path, monkeypatch, catalog, {EDGES})
        lexicon_path = tmp_path / "project_lexicon.yaml"
        lexicon = yaml.safe_load(lexicon_path.read_bytes())
        lexicon["required_artifact_snapshot"]["candidates"][EDGES][OMIT] = "true"
        lexicon_path.write_text(yaml.safe_dump(lexicon), encoding="utf-8")
    prompts = _replies(monkeypatch, _saved_plan({}) if saved else {"1": [_entry()]})

    result = _cli(tmp_path, "--init", *(["--use-required-artifacts"] if saved else []))

    assert result.exit_code != 0
    assert f"{OMIT} must be a boolean" in result.output
    assert not prompts
