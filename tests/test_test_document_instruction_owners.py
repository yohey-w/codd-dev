"""Keep verification rows and end-to-end test authoring instructions at their owners."""

import json
from pathlib import Path

from click.testing import CliRunner
import pytest
import yaml

from codd import fixer, generator, implementer, restore
from codd.assembler import assemble_project
from codd.cli import main
from codd.e2e_harness import resolve_e2e_harness
from codd.fix.design_updater import DesignUpdate
from codd.fix.impl_propagation import run_impl_propagation
from codd.project_types import ProjectCapabilities
from codd.repair.llm_repair_engine import LlmRepairEngine
from codd.repair.schema import RootCauseAnalysis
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


@pytest.mark.parametrize(
    ("mode", "decomposition", "mapping_suffix"),
    [
        ("http", "Split E2E tests into non-overlapping behavioral domains. Each file owns exactly one domain.",
         " under `tests/e2e/`, using pytest-convention Python filenames `test_<domain>.py` (NOT `.spec.ts`)."),
        ("browser", "Split E2E tests into non-overlapping behavioral domains. Each file owns exactly one domain.",
         " under `tests/e2e/`."),
        ("cli", "Split end-to-end CLI tests into non-overlapping behavioral domains "
         "(one command or coherent command-group per domain file).", "."),
        ("device", "Split on-device E2E tests into non-overlapping behavioral domains. Each file owns exactly one domain.", "."),
        ("none", "", ""),
    ],
    ids=["http", "browser", "cli", "device", "none"],
)
def test_e2e_file_mapping_belongs_to_test_strategy(mode, decomposition, mapping_suffix, monkeypatch):
    capabilities = ProjectCapabilities(e2e_modality="browser" if mode == "http" else mode)
    if mode == "http":
        harness = resolve_e2e_harness(
            project_language="python", capabilities=capabilities,
            constraints={"http_contract_sufficient": True},
        )
        monkeypatch.setattr(generator, "resolve_e2e_harness", lambda **_kwargs: harness)

    prefixes = ("- MECE domain decomposition:", "- Output file mapping:", "- Output file naming:")
    expected = []
    if decomposition:
        expected.extend([
            f"- MECE domain decomposition: {decomposition}",
            f"- Output file mapping: Specify a table mapping each domain to its output file path{mapping_suffix}",
        ])

    strategy = generator._build_generation_prompt(STRATEGY, [], [], capabilities=capabilities)
    acceptance = generator._build_generation_prompt(ACCEPTANCE, [], [], capabilities=capabilities)
    assert [line for line in strategy.splitlines() if line.startswith(prefixes)] == expected
    assert not any(line.startswith(prefixes) for line in acceptance.splitlines())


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
            "MUST be split into two distinct levels: API integration tests and browser tests",
            "login-redirect-render flow", "the server MUST run in the background and pass its health check",
            "through the post-login URL and its visible content", "Browser tests use real browser automation",
            "headed or headless browser", "separate browser context for each scenario",
            "how browser trust is scoped to that certificate and the loopback origin",
            "Specify `tests/e2e/helpers/` as the shared E2E helper location",
        ]
    elif mode == "http":
        shared += [
            "readback on a subsequent request",
            "MUST use Python with `pytest` and drive the application over HTTP",
            "Do NOT use Playwright/Cypress, write TypeScript/JavaScript, or emit `.spec.ts`/`.ts` files",
            "No background server process may survive the test session",
            "Specify `tests/e2e/helpers/` or the E2E `conftest.py`",
            "client verifies the run-local certificate",
        ]
    elif mode == "cli":
        shared += [
            "positive runs, usage errors, idempotency/re-runs, and boundary inputs",
            "exit codes, stdout, stderr, and produced files or artifacts for subprocess scenarios",
            "Usage errors require non-zero exit codes",
            "input -> processing -> emitted result chain",
            "CLI entry point, arguments, and controlled working directory",
        ]
    elif mode == "device":
        shared += [
            "on-device UI, state, sensor or peripheral effects, and emitted events",
            "emulator/simulator or real hardware-in-the-loop",
            "device-farm configuration and any build/install step",
            "Specify the shared E2E helpers directory for on-device scenarios",
        ]
    for fragment in shared:
        for prompt in (strategy, acceptance):
            assert fragment in prompt
        assert fragment not in writing

    writing_only = [
        "explicit cleanup/idempotent teardown", "idempotently reset those",
        "mutable shared seed state", generator.TEST_CERTIFICATE_RULE,
        "Run the whole selected suite, collect every failure, and only then start repair.",
        "Do not configure the run to stop at the first failure.",
        "in one dedicated location specified by the project",
        "If a shared resource cannot be started again while running, have one helper manage startup "
        "and shutdown across test files, isolate each test's state and release the resource even on failure.",
        "Callers must borrow the running instance or wait for it to stop before requesting another.",
    ]
    web_only = [
        "Every test that makes an HTTP request MUST assert each response status is < 500",
        "designed content or data contract",
        "make the collected test fail visibly",
        "Assert both URL and visible content after navigation, including when opening a page directly",
    ]
    if modality == "browser":
        writing_only += web_only
    else:
        assert all(fragment not in writing for fragment in web_only)
    if mode == "cli":
        writing_only += [
            "must invoke the built/installed command as a subprocess",
            "pass explicit arguments and control the working directory",
        ]
    if mode == "device":
        writing_only += [
            "use the platform's UI automation and element locators",
            "required labels and text are visible and forbidden actions and text are absent",
        ]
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


def _assert_browser_authoring(prompt):
    for rule in (
        "Every test that makes an HTTP request MUST assert each response status is < 500 "
        "BEFORE any business-logic assertions.",
        "Assert both URL and visible content after navigation, including when opening a page directly.",
        "Immediately after opening a page or submitting a form, check that the response "
        "status is < 500 before asserting page content.",
        "identifiers unique to the run for those records",
        "explicit cleanup/idempotent teardown",
        "idempotently reset those preconditions",
        "Run the whole selected suite, collect every failure, and only then start repair.",
    ):
        assert prompt.count(rule) == 1


@pytest.fixture
def authoring_project(tmp_path):
    config = {"ai_command": "fake-ai", "project": {"language": "python"}, "scan": {"doc_dirs": ["docs"]}}
    (tmp_path / "codd").mkdir()
    (tmp_path / "codd/codd.yaml").write_text(yaml.safe_dump(config))
    design = tmp_path / "docs/design/app.md"
    design.parent.mkdir(parents=True)
    design.write_text("---\ncodd:\n  type: design\n  node_id: design:app\n---\n# App\n")
    return tmp_path, config


@pytest.mark.parametrize("output", [".", "unclassified", "tests/e2e/test_app.py", "src/app.py"])
def test_implement_sends_writing_rules_to_outputs_that_can_include_tests(authoring_project, monkeypatch, output):
    project, _ = authoring_project
    requests = []
    dest = output if output.endswith(".py") else f"{output}/test_app.py"

    def invoke(_command, prompt, **_kwargs):
        requests.append(prompt)
        return f"=== FILE: {dest} ===\nvalue = 42\n"

    monkeypatch.setattr(generator, "_invoke_ai_command", invoke)
    result = CliRunner().invoke(main, [
        "implement", "--path", str(project), "--design", "docs/design/app.md", "--output", output,
        "--use-derived-steps", "false", "--no-coverage-gate", "--no-contract-gate",
    ])
    assert result.exit_code == 0, result.output
    [prompt] = requests
    assert (project / dest).is_file()
    if output == "src/app.py":
        assert "Suite execution:" not in prompt
    else:
        _assert_browser_authoring(prompt)


def test_fix_local_sends_rules_when_a_test_can_be_repaired(authoring_project, monkeypatch):
    project, _ = authoring_project
    requests = []
    failure = fixer.FailureInfo("local", "test", "Broken test import", "ImportError", ["tests/e2e/test_app.py"])
    runs = iter([[failure], []])

    def invoke(_command, prompt, _root):
        requests.append(prompt)
        return ""

    monkeypatch.setattr(fixer, "_run_local_tests", lambda *_args: next(runs))
    monkeypatch.setattr(fixer, "_invoke_fix_ai", invoke)
    result = CliRunner().invoke(main, ["fix", "--path", str(project), "--local", "--no-push"])
    assert result.exit_code == 0, result.output
    [prompt] = requests
    _assert_browser_authoring(prompt)
    assert generator.TEST_CERTIFICATE_RULE in prompt


@pytest.mark.parametrize("output", [
    "tests/e2e/app.browser.spec.ts",
    "tests/e2e/app.spec.ts",
    "tests/integration/app.spec.ts",
])
def test_generate_sends_writing_rules_to_direct_test_code(authoring_project, monkeypatch, output):
    project, config = authoring_project
    config["wave_config"] = {"1": [{"node_id": "test:e2e", "output": output, "title": "App"}]}
    (project / "codd/codd.yaml").write_text(yaml.safe_dump(config))
    requests = []

    def invoke(_command, prompt, **_kwargs):
        requests.append(prompt)
        return "test('app', () => expect(true).toBe(true));\n"

    monkeypatch.setattr(generator, "_invoke_ai_command", invoke)
    [result] = generator.generate_wave(project, 1)
    assert result.status == "generated"
    [prompt] = requests
    _assert_browser_authoring(prompt)
    assert "Output ONLY executable test code" in prompt
    assert OLD_SECTION not in prompt
    assert "This project has no user-facing browser surface" not in prompt
    assert "after page.goto() or form submission, check response?.status() < 500" in prompt


def test_phenomenon_propagation_sends_rules_even_when_creating_a_new_test(authoring_project):
    project, config = authoring_project
    requests = []
    update = DesignUpdate(project / "docs/design/app.md", "old", "new", "-old\n+new", True)

    def invoke(prompt):
        requests.append(prompt)
        return "\n```python tests/e2e/test_app.py\ndef test_app():\n    assert True\n```\n"

    result = run_impl_propagation(
        project, phenomenon_text="Extend the application", applied=[("design:app", update)],
        ai_invoke=invoke, config=config, impl_paths=["src/app.py"], test_paths=[],
        check_runner=lambda _: [], test_runner=lambda _: [],
    )
    assert "tests/e2e/test_app.py" in result.written_paths
    [prompt] = requests
    _assert_browser_authoring(prompt)


@pytest.mark.parametrize("editable", [True, False])
def test_verify_proposals_send_rules_only_to_editable_tests(authoring_project, monkeypatch, editable):
    project, config = authoring_project
    test_path = "tests/e2e/test_app.py"
    target = test_path if editable else "src/app.py"
    evidence = {} if editable else {test_path: "test evidence"}
    requests = []
    engine = LlmRepairEngine(project_root=project, config=config)
    analysis = RootCauseAnalysis("Broken import", [target], "unified_diff", 1.0, "now")
    validation = iter(["Invalid diff", None])

    def invoke(kind, prompt, **_kwargs):
        assert kind == "repair_propose"
        requests.append(prompt)
        return json.dumps({"patches": [
            {"file_path": target, "patch_mode": "full_file_replacement", "content": "value = 42"},
        ]})

    monkeypatch.setattr(engine, "_invoke", invoke)
    monkeypatch.setattr(engine, "_proposal_validation_error", lambda _: next(validation))
    engine.propose_fix(analysis, {target: "broken import"}, evidence=evidence)
    assert len(requests) == 2
    for prompt in requests:
        if editable:
            _assert_browser_authoring(prompt)
        else:
            assert "IMMUTABLE" in prompt
            assert "Suite execution:" not in prompt


@pytest.mark.parametrize("fragment", ["app.py", "test_app.py"])
def test_assemble_sends_writing_rules_when_integrating_test_code(authoring_project, monkeypatch, fragment):
    project, _ = authoring_project
    generated = project / "src/generated"
    generated.mkdir(parents=True)
    (generated / fragment).write_text("value = 42\n")
    requests = []

    def invoke(_command, prompt, **_kwargs):
        requests.append(prompt)
        return f"=== FILE: src/{fragment} ===\nvalue = 42\n"

    monkeypatch.setattr(generator, "_invoke_ai_command", invoke)
    assert assemble_project(project).files_written == 1
    [prompt] = requests
    if fragment.startswith("test_"):
        _assert_browser_authoring(prompt)
    else:
        assert "Suite execution:" not in prompt


def test_workflow_plan_sends_rules_to_agent_repairing_e2e_tests(authoring_project):
    project, config = authoring_project
    config["operation_flow"] = {"operations": [{
        "id": "submit", "actor": "operator", "verb": "submit", "target": "request",
        "route": "/requests", "expected_outcomes": ["Request is displayed"],
    }]}
    (project / "codd/codd.yaml").write_text(yaml.safe_dump(config))

    result = CliRunner().invoke(main, ["e2e", "workflow-plan", "--path", str(project)])
    assert result.exit_code == 0, result.output
    plan = json.loads((project / "docs/e2e/agent-workflow-plan.json").read_text())
    [shard] = plan["shards"]
    _assert_browser_authoring(shard["recommended_prompt"])
