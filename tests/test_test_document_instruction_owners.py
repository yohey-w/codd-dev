"""Keep verification rows and end-to-end test authoring instructions at their owners."""

from pathlib import Path

import pytest
import yaml

from codd import generator, implementer, restore
from codd.e2e_harness import resolve_e2e_harness
from codd.project_types import ProjectCapabilities
from codd.test_environment import read_test_environment


STRATEGY = generator.WaveArtifact(
    wave=1,
    node_id="test:test-strategy",
    output="docs/test/test_strategy.md",
    title="Test Strategy",
    depends_on=[],
    conventions=[],
)
ACCEPTANCE = generator.WaveArtifact(
    wave=1,
    node_id="test:acceptance-criteria",
    output="docs/test/acceptance_criteria.md",
    title="Acceptance Criteria",
    depends_on=[],
    conventions=[],
)
OLD_SECTION = "E2E Test Generation Meta-Prompt"


def test_generate_acceptance_document_accepts_three_sections(tmp_path, monkeypatch):
    config_dir = tmp_path / "codd"
    config_dir.mkdir()
    config = {
        "ai_command": "fake-ai",
        "project": {"language": "python"},
        "wave_config": {"1": [{
            "node_id": ACCEPTANCE.node_id, "output": ACCEPTANCE.output, "title": ACCEPTANCE.title,
        }]},
    }
    (config_dir / "codd.yaml").write_text(yaml.safe_dump(config))
    body = (
        "# Acceptance Criteria\n\n## 1. Overview\n\nVerify the application.\n\n"
        "## 2. Acceptance Criteria\n\nCheck the outcome associated with VB-01.\n\n"
        "## 3. Failure Criteria\n\nA missing outcome fails.\n"
    )
    requests = []

    def fake_invoke(command, prompt):
        assert command == "fake-ai"
        requests.append(prompt)
        return body

    monkeypatch.setattr(generator, "_invoke_ai_command", fake_invoke)
    [result] = generator.generate_wave(tmp_path, 1)
    assert result.status == "generated"
    [prompt] = requests
    assert OLD_SECTION not in prompt
    assert "section rules" not in prompt
    assert "```codd-test-environment" not in prompt
    assert result.path.read_text().endswith(body)


@pytest.mark.parametrize("mode", ["http", "browser", "cli", "device"])
def test_e2e_strategy_and_authoring_prompts_have_distinct_guidance(mode, monkeypatch):
    modality = "browser" if mode == "http" else mode
    capabilities = ProjectCapabilities(e2e_modality=modality)
    language = "python" if mode == "http" else "typescript"
    if mode == "http":
        # The strategy builder has no structured constraints input. Exercise
        # its existing HTTP branch using the resolver's actual opt-in result.
        harness = resolve_e2e_harness(
            project_language=language,
            capabilities=capabilities,
            constraints={"http_contract_sufficient": True},
        )
        monkeypatch.setattr(generator, "resolve_e2e_harness", lambda **_kwargs: harness)
    strategy = generator._build_generation_prompt(
        STRATEGY, [], [], capabilities=capabilities, project_language=language,
        test_environment_guidance=generator._test_environment_guidance(True, language),
    )
    acceptance = generator._build_generation_prompt(
        ACCEPTANCE, [], [], capabilities=capabilities, project_language=language,
        test_environment_guidance=generator._test_environment_guidance(False, language),
    )
    writing = implementer._build_implementation_prompt(
        config={"project": {"language": language}},
        design_context=implementer.DesignContext(
            STRATEGY.node_id, Path(STRATEGY.output), "# Test Strategy\n",
        ),
        spec=implementer.ImplementSpec(STRATEGY.node_id, ["tests/e2e"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        capabilities=capabilities,
    )

    for prompt in (strategy, acceptance, writing):
        assert OLD_SECTION not in prompt
        assert "section rules" not in prompt
        assert "machine-readable instruction for `codd propagate`" not in prompt
    for artifact in (STRATEGY, ACCEPTANCE):
        restoration = restore._build_restoration_prompt(artifact, [], capabilities=capabilities)
        assert OLD_SECTION not in restoration
        assert "section rules" not in restoration
        assert "## 3. Failure Criteria" in restoration

    assert "fenced YAML block in the Acceptance Criteria section" in strategy
    assert strategy.count("```codd-test-environment\n") == 1
    assert "In the verification table, list each applicable end-to-end check as a row" in strategy
    assert "In the verification table" not in acceptance
    assert "Do not write a `codd-test-environment` block in this document." in acceptance
    assert "```codd-test-environment" not in acceptance
    assert "this document's criteria and reference the corresponding canonical VB ids" in acceptance

    shared = [
        "state the applicable E2E execution conditions briefly as design facts",
        "the project's concrete test data sources, scope of isolation, and resources to clean up",
    ]
    if mode in {"http", "browser", "device"}:
        shared += [
            "positive, negative, persistence/readback, permission-boundary, terminal-state, cross-actor-reflection",
            "derived-state/read-model chain", "below/at/above-boundary assertions",
            "producer -> durable state/event -> derived value/read model -> consumer surface chain",
            "required visible labels/copy", "forbidden actions/links/copy patterns are absent",
            "actor-specific wording matches the design",
        ]
    if modality == "browser":
        shared += [
            "build/import, start, wait for readiness", "stops, including on failure",
            "loopback port chosen at runtime", "server answering is the one this run started",
        ]
    if mode == "browser":
        shared += [
            "API integration tests or browser tests", "login-redirect-render flow",
            "through the post-login URL and its visible content", "Browser tests use real browser automation",
            "headed or headless browser", "separate browser context for each scenario",
            "how browser trust is scoped to that certificate and the loopback origin",
        ]
    elif mode == "http":
        shared += [
            "readback on a subsequent request",
            "Python with `pytest` and drive the application over HTTP",
            "client verifies the run-local certificate",
        ]
    elif mode == "cli":
        shared += [
            "positive runs, usage errors, idempotency/re-runs, and boundary inputs",
            "exit codes, stdout, stderr, and produced files or artifacts for subprocess scenarios",
            "input -> processing -> emitted result chain",
            "CLI entry point, arguments, and controlled working directory",
        ]
    elif mode == "device":
        shared += [
            "on-device UI, state, sensor or peripheral effects, and emitted events",
            "emulator/simulator or real hardware-in-the-loop",
            "device-farm configuration and any build/install step",
        ]
    for fragment in shared:
        for prompt in (strategy, acceptance):
            assert fragment in prompt
        assert fragment not in writing

    writing_only = ["explicit cleanup/idempotent teardown", "idempotently reset those",
                    "mutable shared seed state", generator.TEST_CERTIFICATE_RULE]
    web_only = ["response status is < 500", "designed content or data contract",
                "make the collected test fail visibly",
                "the resulting URL and at least one expected visible element"]
    if modality == "browser":
        writing_only += web_only
    else:
        assert all(fragment not in writing for fragment in web_only)
    if mode == "cli":
        writing_only.append("pass explicit arguments and control the working directory")
    for fragment in writing_only:
        assert writing.count(fragment) == 1
        assert fragment not in strategy
        assert fragment not in acceptance


@pytest.mark.parametrize("old_format", [False, True], ids=["acceptance-criteria", "legacy-section"])
def test_generate_strategy_accepts_current_and_legacy_environment_placement(tmp_path, monkeypatch, old_format):
    config_dir = tmp_path / "codd"
    config_dir.mkdir()
    config = {
        "ai_command": "fake-ai",
        "project": {"language": "python"},
        "wave_config": {"1": [{
            "node_id": STRATEGY.node_id, "output": STRATEGY.output, "title": STRATEGY.title,
        }]},
    }
    (config_dir / "codd.yaml").write_text(yaml.safe_dump(config))
    declaration = (
        "```codd-test-environment\nversion: 1\npackages: []\nassets: [playwright-chromium]\n```\n"
    )
    acceptance = "Check the public response."
    failure = "A missing outcome fails."
    body = "# Test Strategy\n\n## 1. Overview\n\nVerify the application.\n\n"
    body += f"## 2. Acceptance Criteria\n\n{acceptance}\n\n"
    if not old_format:
        body += declaration + "\n"
    body += f"## 3. Failure Criteria\n\n{failure}\n\n"
    if old_format:
        body += f"## 4. {OLD_SECTION}\n\n" + declaration
    requests = []

    def fake_invoke(command, prompt):
        assert command == "fake-ai"
        requests.append(prompt)
        return body

    monkeypatch.setattr(generator, "_invoke_ai_command", fake_invoke)
    [result] = generator.generate_wave(tmp_path, 1)
    assert result.status == "generated"
    [prompt] = requests
    assert OLD_SECTION not in prompt
    assert "fenced YAML block in the Acceptance Criteria section" in prompt
    written = result.path.read_text()
    assert (OLD_SECTION in written) == old_format
    assert written.count(declaration) == 1
    environment = read_test_environment(tmp_path, config)
    assert environment is not None
    assert environment.assets == ("playwright-chromium",)
