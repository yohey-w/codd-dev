"""Tests for codd implement direct design-node API."""

from __future__ import annotations

import hashlib
from pathlib import Path
import re
import subprocess
from types import SimpleNamespace

from click.testing import CliRunner
import pytest
import yaml

import codd.implementer as implementer_module
from codd.cli import main
from codd.implementer import (
    DesignContext,
    ImplementSpec,
    _build_implementation_prompt,
    _parse_file_payloads,
)
from codd.implementer import chunked_runner
from codd.llm.impl_step_deriver import ImplStep, ImplStepCacheRecord, impl_step_cache_path, write_impl_step_cache


def _write_doc(
    project: Path,
    relative_path: str,
    *,
    node_id: str,
    body: str,
    depends_on: list[dict] | None = None,
    conventions: list[dict] | None = None,
) -> None:
    codd = {"node_id": node_id, "type": "design"}
    if depends_on is not None:
        codd["depends_on"] = depends_on
    if conventions is not None:
        codd["conventions"] = conventions
    path = project / relative_path
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(
        "---\n"
        f"{yaml.safe_dump({'codd': codd}, sort_keys=False, allow_unicode=True)}"
        "---\n\n"
        f"{body.rstrip()}\n",
        encoding="utf-8",
    )


def _setup_project(
    tmp_path: Path,
    *,
    language: str = "typescript",
    include_coding_principles: bool = False,
) -> Path:
    project = tmp_path / "project"
    project.mkdir()
    (project / "codd").mkdir()
    config = {
        "project": {"name": "demo", "language": language, "frameworks": ["nextjs"]},
        "ai_command": "mock-ai --print",
        "scan": {
            "source_dirs": ["src/"],
            "test_dirs": ["tests/"],
            "doc_dirs": ["docs/design/"],
            "config_files": [],
            "exclude": [],
        },
        "conventions": [{"targets": ["db:rls_policies"], "reason": "Tenant isolation is mandatory."}],
        "implement": {"default_output_paths": {"docs/design/auth.md": ["src/auth"]}},
    }
    if include_coding_principles:
        config["coding_principles"] = "docs/governance/coding_principles.md"
        principles_path = project / "docs" / "governance" / "coding_principles.md"
        principles_path.parent.mkdir(parents=True)
        principles_path.write_text(
            "# Coding Principles\n\n- Prefer pure helper functions.\n- Make tenant checks explicit.\n",
            encoding="utf-8",
        )
    (project / "codd" / "codd.yaml").write_text(
        yaml.safe_dump(config, sort_keys=False, allow_unicode=True),
        encoding="utf-8",
    )
    _write_doc(
        project,
        "docs/design/shared.md",
        node_id="design:shared",
        body="# Shared Design\n\nUse shared request context.\n",
    )
    _write_doc(
        project,
        "docs/design/auth.md",
        node_id="design:auth",
        depends_on=[{"id": "design:shared", "relation": "depends_on"}],
        conventions=[{"targets": ["module:auth"], "reason": "Role checks are release-blocking."}],
        body="# Auth Design\n\nImplement auth service with tenant-aware checks.\n",
    )
    return project


def _mock_implement_ai(monkeypatch, *, stdout: str | None = None) -> list[dict[str, object]]:
    calls: list[dict[str, object]] = []

    def fake_run(command, *, input, capture_output, text, check, **kwargs):
        match = re.search(r"Output paths: (?P<output>[^\n,]+)", input)
        assert match is not None
        output_dir = match.group("output")
        calls.append({"command": command, "input": input, "output_dir": output_dir})
        body = stdout
        if body is None:
            body = (
                f"=== FILE: {output_dir}/index.ts ===\n"
                "```ts\n"
                "export type AuthContext = { ready: true };\n"
                "export function buildAuth(): AuthContext {\n"
                "  return { ready: true };\n"
                "}\n"
                "```\n"
            )
        return subprocess.CompletedProcess(args=command, returncode=0, stdout=body, stderr="")

    monkeypatch.setattr(implementer_module.generator_module.subprocess, "run", fake_run)
    return calls


def test_implement_command_generates_files_with_traceability_comments(tmp_path, monkeypatch):
    project = _setup_project(tmp_path, include_coding_principles=True)
    calls = _mock_implement_ai(monkeypatch)

    result = CliRunner().invoke(
        main,
        ["implement", "--path", str(project), "--design", "docs/design/auth.md", "--output", "src/auth"],
    )

    assert result.exit_code == 0, result.output
    generated_file = project / "src" / "auth" / "index.ts"
    assert generated_file.exists()
    content = generated_file.read_text(encoding="utf-8")
    assert content.startswith("// @generated-by: codd implement")
    assert "// @generated-from: docs/design/auth.md (design:auth)" in content
    assert "// @generated-from: docs/design/shared.md (design:shared)" in content
    assert "// @design-node: docs/design/auth.md" in content
    assert "1 files generated across 1 task(s)" in result.output

    prompt = calls[0]["input"]
    assert "Project coding principles" in prompt
    assert "Prefer pure helper functions." in prompt
    assert "Tenant isolation is mandatory." in prompt
    assert calls[0]["command"] == ["mock-ai", "--print"]


def test_implement_uses_configured_output_paths(tmp_path, monkeypatch):
    project = _setup_project(tmp_path)
    _mock_implement_ai(monkeypatch)

    result = CliRunner().invoke(main, ["implement", "--path", str(project), "--design", "docs/design/auth.md"])

    assert result.exit_code == 0, result.output
    assert (project / "src" / "auth" / "index.ts").is_file()


def test_implement_respects_python_project_language(tmp_path, monkeypatch):
    project = _setup_project(tmp_path, language="python")
    calls = _mock_implement_ai(
        monkeypatch,
        stdout=(
            "=== FILE: src/auth/service.py ===\n"
            "```python\n"
            "def build_service() -> bool:\n"
            "    return True\n"
            "```\n"
        ),
    )

    result = CliRunner().invoke(
        main,
        ["implement", "--path", str(project), "--design", "docs/design/auth.md", "--output", "src/auth"],
    )

    assert result.exit_code == 0, result.output
    generated_file = project / "src" / "auth" / "service.py"
    assert generated_file.exists()
    assert generated_file.read_text(encoding="utf-8").startswith("# @generated-by: codd implement")
    prompt = calls[0]["input"]
    assert "Primary language: python" in prompt
    assert "Generate concrete production-oriented Python source files." in prompt
    assert "=== FILE: src/auth/<filename>.py ===" in prompt
    assert "```python" in prompt


def test_implement_fallback_uses_rust_extension(tmp_path, monkeypatch):
    project = _setup_project(tmp_path, language="rust")
    calls = _mock_implement_ai(
        monkeypatch,
        stdout=(
            "```rust\n"
            "pub fn build_authentication() -> bool {\n"
            "    true\n"
            "}\n"
            "```\n"
        ),
    )

    result = CliRunner().invoke(
        main,
        ["implement", "--path", str(project), "--design", "docs/design/auth.md", "--output", "src/auth"],
    )

    assert result.exit_code == 0, result.output
    generated_file = project / "src" / "auth" / "index.rs"
    assert generated_file.exists()
    assert generated_file.read_text(encoding="utf-8").startswith("// @generated-by: codd implement")
    assert "Primary language: rust" in calls[0]["input"]
    assert "=== FILE: src/auth/<filename>.rs ===" in calls[0]["input"]


def test_parse_file_payloads_unheadered_unfenced_output_raises():
    """No '=== FILE: ... ===' header AND no complete code fence must raise.

    Regression for the 2026-06-30 java_v2 greenfield dogfood: this exact
    content shape (a duplicated pom.xml tail fragment sliced mid-token,
    starting "in>" instead of "<plugin>") had zero FILE-header matches and no
    fence, yet the old fallback silently accepted it as one implicit file and
    wrote it to disk as a bogus "index.java" with a full traceability header —
    indistinguishable from genuine generated output. It must raise instead, so
    the caller's existing ValueError -> NoUsableGeneratedFiles retry applies.
    """
    garbled = (
        "in>\n                <groupId>org.jacoco</groupId>\n            </plugin>\n"
        "        </plugins>\n    </build>\n</project>\n"
    )

    try:
        _parse_file_payloads(garbled, ["."], "java")
    except ValueError as exc:
        assert "no complete code fence" in str(exc)
    else:
        raise AssertionError("expected ValueError for unheadered, unfenced output")


def test_parse_file_payloads_unheadered_but_fenced_output_still_falls_back():
    """A single COMPLETE code fence with no FILE header is still accepted.

    Distinguishes the fix from an over-broad one: the fallback that
    `test_implement_fallback_uses_rust_extension` relies on (an AI that
    skipped the FILE header but did wrap its one file in a real fence) must
    keep working.
    """
    fenced = "```python\nvalue = 1\n```\n"

    payloads = _parse_file_payloads(fenced, ["src/auth"], "python")

    assert payloads == [("src/auth/index.py", "value = 1\n")]


def test_parse_file_payloads_unheadered_fenced_truncated_fragment_raises():
    """A single COMPLETE fence wrapping an unbalanced/truncated body must raise.

    Regression for the 2026-07-02 javascript Top-6 greenfield dogfood:
    tests/index.js was a truncated tail fragment of tests/e2e/tokenize.e2e.test.js
    (missing its opening imports/test-block, starting mid-statement with a stray
    orphaned `});`) that still happened to be wrapped start-to-end in one real
    fence, so the existing "is this a complete fence" guard let it through and it
    was written to disk as a bogus tests/index.js with a full traceability header
    — a `node --check` SyntaxError that then poisoned an unrelated, later task's
    coherence-oracle check. A complete fence is necessary but not sufficient: its
    body must also look like a whole file, not a mid-file fragment.
    """
    fenced = (
        "```javascript\n"
        "assert.strictEqual(json.input, '2 + 3 * 4');\n"
        "});\n"
        "\n"
        "test('does something else', () => {\n"
        "  assert.ok(true);\n"
        "});\n"
        "```\n"
    )

    try:
        _parse_file_payloads(fenced, ["tests"], "javascript")
    except ValueError as exc:
        assert "unbalanced" in str(exc)
    else:
        raise AssertionError("expected ValueError for a truncated fragment wrapped in one fence")


def test_parse_file_payloads_bare_basename_reroot_accepts_complete_file():
    """A bare-basename FILE header with genuinely complete content still reroots.

    Proves the new brace-balance guard on `_reroot_bare_basename` output is not
    over-broad: the documented codex use case (a bare `task_model.py`-style name
    rerooted under the single configured output prefix) must keep working when
    the content is a real, balanced, complete file.
    """
    headered = "=== FILE: index.py ===\n```python\ndef build():\n    return {'ok': True}\n```\n"

    payloads = _parse_file_payloads(headered, ["src/auth"], "python")

    assert payloads == [("src/auth/index.py", "def build():\n    return {'ok': True}\n")]


def test_parse_file_payloads_bare_basename_reroot_rejects_truncated_fragment():
    """A bare-basename FILE header with unbalanced/truncated content is skipped.

    Regression for the 2026-06-30/2026-07-03 cpp_v2 Top-6 greenfield dogfood:
    a mangled retry left a truncated tail fragment of a parser test (starting
    mid-token, missing #includes, unbalanced braces) under a bare `index.cpp`
    FILE header with a single configured output prefix (`.`); `_reroot_bare_basename`
    rerooted it to a real repo-root `index.cpp` with no content validation. The
    same fragment shape here must be skipped instead of written.
    """
    headered = (
        "=== FILE: index.cpp ===\n"
        "```cpp\n"
        "    const auto* left = dynamic_cast<const UnaryExpr*>(&root->left());\n"
        "    ASSERT_NE(left, nullptr);\n"
        "}\n"
        "```\n"
    )

    try:
        _parse_file_payloads(headered, ["."], "cpp")
    except ValueError as exc:
        assert "unbalanced" in str(exc)
    else:
        raise AssertionError("expected ValueError for a truncated fragment under a bare-basename header")


def test_implement_clean_removes_existing_output_path(tmp_path, monkeypatch):
    project = _setup_project(tmp_path)
    stale_dir = project / "src" / "auth"
    stale_dir.mkdir(parents=True)
    stale_file = stale_dir / "stale.ts"
    stale_file.write_text("// stale", encoding="utf-8")
    _mock_implement_ai(monkeypatch)

    result = CliRunner().invoke(
        main,
        ["implement", "--path", str(project), "--design", "docs/design/auth.md", "--output", "src/auth", "--clean"],
    )

    assert result.exit_code == 0, result.output
    assert "Cleaning requested output paths" in result.output
    assert not stale_file.exists()
    assert (project / "src" / "auth" / "index.ts").is_file()


def test_get_valid_task_slugs(tmp_path):
    from codd.implementer import get_valid_task_slugs

    project = _setup_project(tmp_path)

    assert get_valid_task_slugs(project) == {"auth"}


def test_get_valid_task_slugs_no_mapping(tmp_path):
    from codd.implementer import get_valid_task_slugs

    project = tmp_path / "empty"
    project.mkdir()
    (project / "codd").mkdir()
    (project / "codd" / "codd.yaml").write_text("project:\n  name: demo\n  language: typescript\n", encoding="utf-8")

    assert get_valid_task_slugs(project) == set()


def test_prior_task_output_machinery_is_deleted():
    # The dead, JS/TS-hardcoded ``prior_task_outputs`` cross-task summary
    # machinery (regex export extractors + "Prior implementations" prompt
    # section) was subsumed by dependency-artifact CONTENT injection
    # (see tests/test_dependency_artifact_coherence.py) and deleted. Guard the
    # deletion: the parameter, the extractors, and the helpers must all be gone,
    # so the language-hardcoded regexes cannot re-enter shared core.
    import inspect

    import codd.implementer as implementer_module

    signature = inspect.signature(_build_implementation_prompt)
    assert "prior_task_outputs" not in signature.parameters

    for symbol in (
        "EXPORT_TYPE_RE",
        "EXPORT_CLASS_RE",
        "EXPORT_FUNCTION_RE",
        "EXPORT_VALUE_RE",
        "EXPORT_NAMED_BLOCK_RE",
        "_summarize_generated_task_output",
        "_extract_export_summary",
        "_format_prior_task_summary",
    ):
        assert not hasattr(implementer_module, symbol), symbol

    # And the deleted prompt section's wording must be gone from the source.
    source = inspect.getsource(_build_implementation_prompt)
    assert "Prior implementations:" not in source


# ═══════════════════════════════════════════════════════════
# Regression: 2026-07-03 ExprCalc TypeScript greenfield dogfood. The
# ``infra:build-setup`` task (output_paths ``src`` + ``tests``, matching the
# real task shape exactly) generated tests/e2e/*.ts using Node's built-in
# ``node:test`` module, reasoning from a "no third-party dependencies"
# project convention. But the TS profile's scaffolded ``commands.verify``
# always runs Vitest directly (``npx vitest run``), and Vitest does not
# collect ``node:test``-style files — they fail verification with
# "No test suite found in file ...". Nothing in the implement prompt stated
# the project's ACTUAL test runner, so the AI had no ground truth to weigh
# against its own dependency-minimizing inference. See
# codd/languages/profile.py's ``TestFrameworkSpec`` for the full incident.
# ═══════════════════════════════════════════════════════════


def test_implementation_prompt_states_test_framework_for_typescript():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "typescript"}},
        design_context=DesignContext(
            node_id="infra:build-setup",
            path=Path("docs/infra/build_setup.md"),
            content="# Build & Tooling Setup\n",
        ),
        spec=ImplementSpec("infra:build-setup", ["src", "tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "Test framework (release-blocking" in prompt
    assert "Vitest" in prompt
    assert 'import { describe, it, expect } from "vitest"' in prompt
    assert "node:test" in prompt  # named explicitly as what NOT to use


def test_implementation_prompt_states_test_framework_for_python():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:test-strategy",
            path=Path("docs/test/test_strategy.md"),
            content="# Test Strategy\n",
        ),
        spec=ImplementSpec("test:test-strategy", ["tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "pytest" in prompt
    assert "import pytest" in prompt


MEASUREMENT_HEADING = "Elapsed-time measurements:"
MEASUREMENT_SENTENCE = (
    "When a test measures elapsed time, define for each measured target where it starts, completes and fails, "
    "correlate them on one monotonic clock, check the measuring path against a response whose completion is known "
    "and one that is cut short, and on failure record which events and times the verdict used."
)
MEASUREMENT_GUIDANCE = f"{MEASUREMENT_HEADING}\n- {MEASUREMENT_SENTENCE}\n\n"
MEASUREMENT_FRAGMENTS = (
    "Elapsed-time measurements",
    "When a test measures elapsed time",
    "define for each measured target",
    "where it starts, completes and fails",
    "one monotonic clock",
    "check the measuring path against a response",
    "one that is cut short",
    "which events and times the verdict used",
)
CERTIFICATE_HEADING = "Test-only certificates:"
CERTIFICATE_SENTENCE = (
    "A test-only TLS certificate that tests expect to be valid (for a local HTTPS or mail server the tests start) "
    "MUST become valid well before it is issued (for example, a day earlier) and stay valid beyond the run, "
    "so a system clock adjusted during the run cannot make it not yet valid; "
    "certificates whose validity a test deliberately limits or breaks (invalid, expired, short-lived or rotated) are exempt."
)
CERTIFICATE_GUIDANCE = f"{CERTIFICATE_HEADING}\n- {CERTIFICATE_SENTENCE}\n\n"
CERTIFICATE_FRAGMENTS = (
    "Test-only certificates",
    "A test-only TLS certificate",
    "become valid well before it is issued",
    "stay valid beyond the run",
    "a system clock adjusted during the run",
    "cannot make it not yet valid",
    "certificates a test deliberately makes invalid or expired are exempt",
    "certificates whose validity a test deliberately limits or breaks",
    "The readiness check connects with the same trust",
)


@pytest.mark.parametrize(
    ("language", "output_paths", "expected_outputs"),
    [
        pytest.param("python", ["tests/test_reporter.py"], [], id="python"),
        pytest.param("typescript", ["tests/reporter.spec.ts"], [], id="typescript"),
        pytest.param(None, ["tests/test_reporter.py"], [], id="unspecified-language"),
        pytest.param("python", ["src/test_reporter.py"], [], id="colocated-test"),
        pytest.param(
            "python", ["src", "checks"], ["src/reporter.py", "checks/reporting.py"],
            id="mixed-outputs-with-configured-test-root",
        ),
    ],
)
def test_test_writing_prompt_states_measurement_rule_once(language, output_paths, expected_outputs):
    prompt = _build_implementation_prompt(
        config={"project": {"language": language}, "scan": {"test_dirs": ["tests", "checks"]}},
        design_context=DesignContext(
            node_id="design:system",
            path=Path("docs/design/system_design.md"),
            content="# System Design\n",
        ),
        spec=ImplementSpec("design:system", output_paths, expected_outputs=expected_outputs),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert prompt.count(MEASUREMENT_GUIDANCE) == 1
    assert prompt.count(MEASUREMENT_HEADING) == 1
    assert prompt.count(MEASUREMENT_SENTENCE) == 1
    assert prompt.count(CERTIFICATE_GUIDANCE) == 1
    assert prompt.count(CERTIFICATE_HEADING) == 1
    assert prompt.count(CERTIFICATE_SENTENCE) == 1
    assert "The readiness check connects with the same trust" not in prompt


@pytest.mark.parametrize("condition", ["expired", "invalid"])
def test_test_writing_prompt_allows_rejecting_an_untrusted_certificate(condition):
    requirement = (
        "Wait for the server to report readiness over its startup channel. "
        f"The only HTTPS test server presents a deliberately {condition} certificate. "
        "Verify that the client rejects the certificate on its first TLS connection."
    )
    dependency = implementer_module.DependencyDocument(
        "req:tls", Path("docs/requirements/tls.md"), requirement,
    )
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:test-strategy",
            path=Path("docs/test/test_strategy.md"),
            content="# Test Strategy\n",
        ),
        spec=ImplementSpec("test:test-strategy", ["tests/test_tls.py"]),
        dependency_documents=[dependency],
        conventions=[],
        coding_principles=None,
    )

    assert requirement in prompt
    assert CERTIFICATE_GUIDANCE in prompt
    assert "(invalid, expired, short-lived or rotated) are exempt." in prompt
    assert "The readiness check connects with the same trust" not in prompt


@pytest.mark.parametrize(
    ("design_node", "design_path", "output_paths", "expected_outputs", "includes_guidance"),
    [
        pytest.param(
            "design:system", "docs/design/system_design.md", ["src/reporter.py"], [], False,
            id="source-only",
        ),
        pytest.param(
            "test:test-strategy", "docs/test/test_strategy.md", ["src/reporter.py"], [], True,
            id="source-from-test-strategy",
        ),
        pytest.param(
            "test:test-strategy", "docs/test/test_strategy.md",
            ["src/reporter.py", "tests/test_reporter.py"], ["src/reporter.py"], True,
            id="declared-source-with-broader-routing",
        ),
        pytest.param(
            "test:test-strategy", "docs/test/test_strategy.md", ["tests"], [], True,
            id="directory-only",
        ),
    ],
)
def test_test_writing_prompt_uses_shared_test_targeting(
    design_node, design_path, output_paths, expected_outputs, includes_guidance,
):
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id=design_node,
            path=Path(design_path),
            content="# Design\n",
        ),
        spec=ImplementSpec(design_node, output_paths, expected_outputs=expected_outputs),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    if includes_guidance:
        assert prompt.count(MEASUREMENT_GUIDANCE) == 1
        assert prompt.count(CERTIFICATE_GUIDANCE) == 1
    else:
        for fragment in (*MEASUREMENT_FRAGMENTS, *CERTIFICATE_FRAGMENTS):
            assert fragment not in prompt


@pytest.mark.parametrize(
    ("output_paths", "step_outputs", "main_digests"),
    [
        pytest.param(
            ["tests/test_latency.py"], [["tests/test_latency.py"]],
            ["a8c1c320282fbcf51178a531af67310266aeb8f05b250daeb8ca94ec6e9a2377"],
            id="declared-test",
        ),
        pytest.param(
            ["src", "checks"], [["checks/reporting.py", "checks/helpers.py"], ["src/auth.py"]],
            ["bdf5b898845fe8887cd3261fdb8c8a0cc7c10474f4129cf3c61f5431e5aa6535",
             "86dd8f71646f4d344a0e37cb983e2feb1251146cd8208807673fdad932b1cc98"],
            id="test-chunk-and-source-chunk",
        ),
        pytest.param(
            ["tests/test_latency.py", "src"], [["src/auth.py"]],
            ["3416c130dcd6a7e26a944585ce1f5fa19121535ce559079174b5485dff8650ed"],
            id="source-declaration-with-broader-routing",
        ),
        pytest.param(
            ["tests/"], [["tests/"]],
            ["cceef9f3fc59d734e097a591845cc7707c6cf6fea826058ff8bd0815fdffe4b9"],
            id="directory-only",
        ),
        pytest.param(
            ["tests/test_latency.py"], [[]],
            ["5bbb6009bd9aba4c345157853932822f6245d4252fbb30a773e1ab9ee7af3858"],
            id="configured-test-output",
        ),
        pytest.param(
            ["src"], [[]],
            ["3f78e3ee7eb97df01ace609e68379feed9714da560a16894087c6d36ca5df224"],
            id="test-hint-only",
        ),
    ],
)
def test_chunked_run_prompts_match_main(
    tmp_path, monkeypatch, output_paths, step_outputs, main_digests,
):
    project = _setup_project(tmp_path, language="python")
    task = "docs/design/auth.md"
    config_path = project / "codd/codd.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["scan"]["test_dirs"].append("checks/")
    config["implement"]["default_output_paths"][task] = output_paths
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    steps = [
        ImplStep.from_dict({
            "id": f"step_{index}",
            "kind": "edit",
            "rationale": "Build the declared files.",
            "source_design_section": "Auth Design",
            "expected_outputs": outputs,
            "target_path_hint": "tests/test_latency.py" if not outputs else None,
            "approved": True,
        })
        for index, outputs in enumerate(step_outputs)
    ]
    write_impl_step_cache(
        impl_step_cache_path(task, {"project_root": project}),
        ImplStepCacheRecord("fake", "key", task, "doc", "template", "now", [task], steps),
    )
    prompts = []

    def invoke(_self, command, prompt, _project_root):
        assert command == "mock-ai --print"
        prompts.append(prompt)
        return "Done.", 0

    monkeypatch.setattr(chunked_runner.ChunkedRunner, "_invoke", invoke)
    monkeypatch.setattr(chunked_runner, "time", SimpleNamespace(monotonic=lambda: 0.0))
    result = CliRunner().invoke(main, [
        "implement", "run", "--path", str(project), "--task", task, "--chunk-size", "1",
    ], catch_exceptions=False)

    assert result.exit_code == 0, result.output
    assert len(prompts) == len(main_digests)
    for prompt, main_digest in zip(prompts, main_digests, strict=True):
        for fragment in (*MEASUREMENT_FRAGMENTS, *CERTIFICATE_FRAGMENTS):
            assert fragment not in prompt
        # Full prompts captured on main 63adbee with the same inputs.
        assert hashlib.sha256(prompt.encode("utf-8")).hexdigest() == main_digest


def test_implementation_prompt_omits_test_framework_when_spec_is_not_test_related():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "typescript"}},
        design_context=DesignContext(
            node_id="design:system",
            path=Path("docs/design/system_design.md"),
            content="# System Design\n",
        ),
        spec=ImplementSpec("design:system", ["src"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "Test framework (release-blocking" not in prompt


# ═══════════════════════════════════════════════════════════
# Regression: 2026-07-02 ExprCalc Python greenfield dogfood, task
# ``add_doctest_worked_examples``. That task's declared expected_outputs are
# THREE ALREADY-EXISTING source files (its real job: add doctest examples to
# their docstrings — an EDIT, not a from-scratch generation) plus an unrelated
# test-wiring file it must also touch. On a retried/resumed invocation the
# three source files already carried correct doctest content from an earlier
# attempt, but this implement prompt never showed the model their current
# content (only design docs and terse prior-task summaries reach the prompt),
# so the model had no safe way to reproduce them complete-and-unchanged in a
# whole-file response and left them out — leaving
# ``_verify_task_contract`` to see produced={"test"} against a declared
# required={"source"} and hard-fail, even though the real deliverable was
# already complete on disk. The fix: thread the task's declared
# ``expected_outputs`` into the prompt and show the CURRENT content of any
# entry that already exists on disk.
# ═══════════════════════════════════════════════════════════

def test_build_implementation_prompt_includes_existing_output_file_content(tmp_path):
    existing = tmp_path / "src" / "auth" / "service.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("def build_service() -> bool:\n    return True\n", encoding="utf-8")

    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="design:test",
            path=Path("docs/design/test.md"),
            content="# Test design\n",
        ),
        spec=ImplementSpec(
            "docs/design/test.md",
            ["src/auth"],
            expected_outputs=["src/auth/service.py"],
        ),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        project_root=tmp_path,
    )

    assert "Existing content of this task's declared output files" in prompt
    assert "def build_service() -> bool:" in prompt
    assert "EDIT them, not recreate them from scratch" in prompt


def test_build_implementation_prompt_omits_existing_content_without_project_root(tmp_path):
    """Backward compatibility: a caller that never passes ``project_root``
    (every call site that predates this fix) gets a prompt with no trace of
    the new section, even when ``expected_outputs`` names a real file."""
    existing = tmp_path / "src" / "auth" / "service.py"
    existing.parent.mkdir(parents=True)
    existing.write_text("def build_service() -> bool:\n    return True\n", encoding="utf-8")

    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="design:test",
            path=Path("docs/design/test.md"),
            content="# Test design\n",
        ),
        spec=ImplementSpec(
            "docs/design/test.md",
            ["src/auth"],
            expected_outputs=["src/auth/service.py"],
        ),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "Existing content of this task's declared output files" not in prompt
    assert "def build_service() -> bool:" not in prompt


def test_brownfield_prompt_does_not_state_greenfield_module_default_as_project_fact(tmp_path):
    """An authored toolchain config outranks the TypeScript greenfield default."""
    project = tmp_path / "project"
    project.mkdir()
    (project / "tsconfig.json").write_text(
        '{"compilerOptions":{"module":"esnext","moduleResolution":"bundler"}}\n',
        encoding="utf-8",
    )
    prompt = _build_implementation_prompt(
        config={
            "project": {"name": "demo", "language": "typescript"},
            "scan": {"source_dirs": ["src/", "infra/"], "test_dirs": ["tests/"]},
        },
        design_context=DesignContext(
            node_id="design:job",
            path=Path("docs/design/job.md"),
            content="# Job\n",
        ),
        spec=ImplementSpec(
            "design:job",
            ["infra/context-audit.ts"],
            expected_outputs=["infra/context-audit.ts"],
        ),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        project_root=project,
    )

    normalized_prompt = " ".join(prompt.split())
    assert "this project uses NodeNext/Node16 module resolution" not in normalized_prompt
    assert "existing project's authored module-resolution configuration" in normalized_prompt
    # The greenfield contract remains present, but only under its explicit condition.
    assert "explicit file extension naming the EMITTED file" in prompt


def test_brownfield_prompt_preserves_all_configured_source_roots(tmp_path):
    """A later configured source root must not be contradicted by a src-only rule."""
    project = tmp_path / "project"
    project.mkdir()
    prompt = _build_implementation_prompt(
        config={
            "project": {"name": "demo", "language": "typescript"},
            "scan": {"source_dirs": ["src/", "infra/"], "test_dirs": ["tests/"]},
        },
        design_context=DesignContext(
            node_id="design:job",
            path=Path("docs/design/job.md"),
            content="# Job\n",
        ),
        spec=ImplementSpec("design:job", ["infra/context-audit.ts"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        project_root=project,
    )

    assert "owns MORE than one source root" in prompt
    assert "`src/`" in prompt
    assert "`infra/`" in prompt
    assert "put EVERY source module you author UNDER `src/`" not in prompt


def test_existing_output_files_context_skips_non_files_and_traversal(tmp_path):
    from codd.implementer import _existing_output_files_context

    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "real.py").write_text("value = 1\n", encoding="utf-8")

    context = _existing_output_files_context(
        tmp_path,
        [
            "src/real.py",
            "src/does_not_exist.py",
            "module:Some.symbol",
            "../outside.py",
        ],
    )

    assert context is not None
    assert "value = 1" in context
    assert context.count("BEGIN EXISTING FILE") == 1


def test_existing_output_files_context_returns_none_when_nothing_exists(tmp_path):
    from codd.implementer import _existing_output_files_context

    assert _existing_output_files_context(tmp_path, ["src/brand_new.py"]) is None


def test_implement_tasks_shows_existing_content_for_edit_shaped_task(tmp_path, monkeypatch):
    """End-to-end version of the regression above: through the full
    ``implement_tasks`` public API (not the lower-level prompt-builder call),
    the AI command actually invoked must receive the pre-existing file's real
    content."""
    project = _setup_project(tmp_path, language="python")
    existing = project / "src" / "auth" / "service.py"
    existing.parent.mkdir(parents=True, exist_ok=True)
    existing.write_text(
        'def build_service() -> bool:\n'
        '    """Build it.\n\n'
        "    >>> build_service()\n"
        "    True\n"
        '    """\n'
        "    return True\n",
        encoding="utf-8",
    )
    calls = _mock_implement_ai(
        monkeypatch,
        stdout=(
            "=== FILE: src/auth/service.py ===\n"
            "```python\n"
            'def build_service() -> bool:\n'
            '    """Build it.\n\n'
            "    >>> build_service()\n"
            "    True\n"
            '    """\n'
            "    return True\n"
            "```\n"
        ),
    )

    results = implementer_module.implement_tasks(
        project,
        design="docs/design/auth.md",
        output_paths=["src/auth"],
        expected_outputs=["src/auth/service.py"],
    )

    assert not results[0].error
    prompt = calls[0]["input"]
    assert "Existing content of this task's declared output files" in prompt
    assert ">>> build_service()" in prompt


# ═══════════════════════════════════════════════════════════
# Regression: the SAME 2026-07-02 ExprCalc Python dogfood incident, second
# root cause. ``add_doctest_worked_examples``'s ``design_node`` (a derived
# task's ``source_design_doc``) is ``docs/infra/build_and_ci_setup.md`` — the
# SAME document backing a SIBLING task (``implement_zero_dependency_
# verification_script``). ``ImplementTaskRef`` carried no ``title``/
# ``description`` at all, so the implement prompt for EITHER task was
# byte-for-byte identical except for the (coarse, routing-only) output paths:
# the model had no way to tell which of the document's several described
# pieces of work was actually assigned to THIS invocation. Confirmed live: the
# model's response attempted to regenerate an UNRELATED sibling artifact
# (``scripts/verify_zero_dependencies.py`` — that sibling task's own output)
# while never touching this task's own declared source files. The fix adds a
# ``YOUR SPECIFIC TASK FOR THIS INVOCATION`` scope-boundary block from the
# DAG's own ``DerivedTask.title``/``description``, so the model is told
# in-band which piece of a possibly-multi-task document is its job right now.
# ═══════════════════════════════════════════════════════════

def test_build_implementation_prompt_includes_task_scope_boundary():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="infra:build-and-ci",
            path=Path("docs/infra/build_and_ci_setup.md"),
            content="# Build and CI\n\nCovers doctests AND the zero-dependency script.\n",
        ),
        spec=ImplementSpec(
            "docs/infra/build_and_ci_setup.md",
            ["src"],
            task_title="Add doctest worked examples to public functions",
            task_description=(
                "Add doctest examples to tokenize()'s docstring, parse()'s docstring, "
                "and evaluate()'s docstring. Wire tests/__init__.py's load_tests hook."
            ),
        ),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "YOUR SPECIFIC TASK FOR THIS INVOCATION" in prompt
    assert "Task: Add doctest worked examples to public functions" in prompt
    assert "Wire tests/__init__.py's load_tests hook" in prompt
    assert "a single design document commonly backs several separate tasks" in prompt
    # The scope boundary must appear BEFORE the raw design-doc dump, so the
    # model reads its actual assignment before the document's full text.
    assert prompt.index("YOUR SPECIFIC TASK FOR THIS INVOCATION") < prompt.index("Design document content:")


def test_build_implementation_prompt_omits_task_scope_boundary_when_untitled():
    """Backward compatibility: a task with no DAG-derived title/description
    (every call site that predates this fix, and configured
    ``implement_targets`` tasks that have no DerivedTask at all) gets a prompt
    with no trace of the new section."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="design:test",
            path=Path("docs/design/test.md"),
            content="# Test design\n",
        ),
        spec=ImplementSpec("docs/design/test.md", ["src/test"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "YOUR SPECIFIC TASK FOR THIS INVOCATION" not in prompt


def test_implement_tasks_forwards_task_title_and_description(tmp_path, monkeypatch):
    """End-to-end: ``implement_tasks``'s new ``task_title``/``task_description``
    kwargs reach the actual prompt sent to the AI command."""
    project = _setup_project(tmp_path, language="python")
    calls = _mock_implement_ai(monkeypatch)

    implementer_module.implement_tasks(
        project,
        design="docs/design/auth.md",
        output_paths=["src/auth"],
        task_title="Add doctest worked examples to public functions",
        task_description="Add doctest examples to tokenize()'s docstring.",
    )

    prompt = calls[0]["input"]
    assert "YOUR SPECIFIC TASK FOR THIS INVOCATION" in prompt
    assert "Add doctest worked examples to public functions" in prompt
    assert "Add doctest examples to tokenize()'s docstring." in prompt


def test_implementation_prompt_forbids_meta_copy_in_user_facing_ui():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "typescript", "frameworks": ["next.js"]}},
        design_context=DesignContext(
            node_id="design:login",
            path=Path("docs/design/login.md"),
            content="# Login design\n",
        ),
        spec=ImplementSpec("docs/design/login.md", ["src/app/login/page.tsx"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "production user copy only" in prompt
    assert "never surface design rationale" in prompt
    assert "implementation assumptions" in prompt
    assert "environment notes as visible text" in prompt


def test_test_generation_prompt_guides_scoped_content_assertions():
    """Test-targeting implement runs must steer the model to scope content
    assertions to the subject under test (anti false-RED on incidental markup),
    while keeping the verifiable-behavior coverage requirement intact."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python", "frameworks": ["flask"]}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    # The scoping principle is present and stated as precision, not weakening.
    assert "Scoped assertions" in prompt
    assert "subject under test" in prompt
    assert "not the whole response body" in prompt
    assert "entire response/document" in prompt
    # The existing coverage requirement must still be enforced (additive, not a
    # replacement): generated tests still assert every declared behavior.
    assert "codd: covers vb=<id>" in prompt
    assert "Still assert the constraint fully" in prompt
    # General principle only — no project/example literals leaked into the guidance.
    for literal in ("kakeibo", "viewport", "initial-scale", "summary"):
        assert literal not in prompt


def test_test_generation_prompt_binds_assertions_to_design_pinned_surface_forms():
    """Test-targeting implement runs must steer the model to bind an assertion to
    an exact surface form ONLY when the design pins it, and otherwise assert the
    semantic property the documents pin — the sibling rule to Scoped assertions
    that closes the over-tight-binding half (recurring hard RED when a test
    over-specifies an unpinned output wording that a correct impl renders
    differently), without weakening any genuinely pinned-format assertion."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python", "frameworks": ["flask"]}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    # Conditional binding: an exact surface form is asserted verbatim ONLY when the
    # design (or its dependency documents) pins that surface form.
    assert "surface form" in prompt
    assert "pin that surface form" in prompt
    # When only the outcome is pinned, assert the semantic property, not the wording.
    assert "semantic property" in prompt
    assert "implementation freedom" in prompt
    # Precision, not weakening — a broken designed behavior must still fail.
    assert "must still FAIL when the designed behavior is broken" in prompt
    # It ships inside the existing Scoped-assertions block, and coverage stays.
    assert "Scoped assertions" in prompt
    assert "codd: covers vb=<id>" in prompt
    # The rule is domain-generic: no instance-level language/error/value literals.
    for literal in ("ParseError", "kakeibo", "14.0"):
        assert literal not in prompt


def test_test_generation_prompt_gates_structural_tests_and_binds_shape_to_declared_surface():
    """Increment 2 (v3.22.0): the test-authoring contract must add two rules.

    (2a) Structural/governance tests are DESIGN-GATED: a generated test must not
    read, glob, or parse the project's own source tree, nor assert its internal
    module/layer/dependency structure, unless the design explicitly declares such
    a governance test — and when declared, the allowed-dependency data is taken
    VERBATIM from the design's declared dependencies (no hand-authored layer map).

    (2b) Shape assertions BIND TO DECLARED SHAPE: when a test asserts the shape of
    a produced value (property/field names, key presence, discriminator/tag
    strings) through means a typechecker cannot see, every such key string must be
    verbatim-traceable to the design's pinned surface or the injected producer
    files; where a typechecker exists, prefer typed access so the compiler proves
    the binding. Both rules ship in the test-authoring block ONLY.
    """
    test_prompt = _build_implementation_prompt(
        config={"project": {"language": "python", "frameworks": ["flask"]}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    # (2a) structural/governance tests are design-gated, data derived verbatim.
    assert "DESIGN-GATED" in test_prompt
    assert "parse the project's OWN source tree" in test_prompt
    assert "hand-author a layer map or an allowed-imports table" in test_prompt
    assert (
        "assert the system's designed BEHAVIOR, not the shape of its source tree"
        in test_prompt
    )

    # (2b) shape assertions bind to the design's pinned surface / producer files.
    assert "SHAPE of a produced value" in test_prompt
    assert "a typechecker cannot see" in test_prompt
    assert "verbatim-traceable to the design's pinned surface" in test_prompt
    assert "PREFER importing the producer's declared types" in test_prompt
    assert "typed access" in test_prompt
    # class-1's non-weakening clause is preserved (an unpinned shape is freedom,
    # but a broken designed behavior must still fail RED).
    assert "must still FAIL when the designed behavior is broken" in test_prompt

    # Both rules are gated to test-targeting runs: a plain source-implementation
    # prompt must carry NEITHER.
    source_prompt = _build_implementation_prompt(
        config={"project": {"language": "python", "frameworks": ["flask"]}},
        design_context=DesignContext(
            node_id="design:summary",
            path=Path("docs/design/summary.md"),
            content="# Summary design\n",
        ),
        spec=ImplementSpec("docs/design/summary.md", ["src/app"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )
    assert "DESIGN-GATED" not in source_prompt
    assert "SHAPE of a produced value" not in source_prompt
    assert "PREFER importing the producer's declared types" not in source_prompt

    # Domain-generic: no project/instance literals and no per-language/framework/
    # filename tokens leaked into the guidance (mirrors :787-788).
    for literal in (
        "kakeibo",
        "ParseError",
        "14.0",
        "toHaveProperty",
        "LAYER",
        ".test.ts",
    ):
        assert literal not in test_prompt


def test_non_test_generation_prompt_omits_scoped_assertion_block():
    """The scoped-assertion guidance is gated to test-targeting runs only, so a
    plain source-implementation prompt must not carry it."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python", "frameworks": ["flask"]}},
        design_context=DesignContext(
            node_id="design:summary",
            path=Path("docs/design/summary.md"),
            content="# Summary design\n",
        ),
        spec=ImplementSpec("docs/design/summary.md", ["src/app"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )

    assert "Scoped assertions" not in prompt
    assert "codd: covers vb=<id>" not in prompt


def test_test_generation_prompt_emits_e2e_no_runtime_import_rule_for_cli():
    """A test-targeting run on a CLI e2e modality (the default) must steer the
    model to keep the e2e layer subprocess-only and free of runtime imports — the
    e2e-no-runtime-import contract, with an AST-check preference."""
    from codd.project_types import ProjectCapabilities

    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        capabilities=ProjectCapabilities(e2e_modality="cli"),
    )

    assert "E2E no-runtime-import contract" in prompt
    assert "as a SUBPROCESS" in prompt
    # In-process runtime-importing helpers belong in the unit tree, not e2e.
    assert "UNIT/integration helper" in prompt
    # Prefer an AST-based import check over brittle literal-string scanning.
    assert "prefer an AST-based import check" in prompt
    # Stack-neutral: no project/example literals leaked into the guidance.
    for literal in ("todo_cli", "todo-cli", "Playwright", "tests/e2e"):
        assert literal not in prompt


def test_test_generation_prompt_e2e_rule_defaults_on_when_untyped():
    """An untyped run (no capabilities) defaults to the conservative cli baseline,
    so the e2e-no-runtime-import guidance is emitted (matches the gate default)."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )
    assert "E2E no-runtime-import contract" in prompt


def test_test_generation_prompt_omits_e2e_rule_for_browser_modality():
    """A browser e2e suite legitimately imports a client/runtime, so the
    no-runtime-import rule MUST be gated out (anti-false guidance)."""
    from codd.project_types import ProjectCapabilities

    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        capabilities=ProjectCapabilities(e2e_modality="browser"),
    )
    assert "E2E no-runtime-import contract" not in prompt
    # The shared test-helper symbol rule (ungated) is still present.
    assert "Test-helper import coherence" in prompt
    assert prompt.count("avoid a name that the standard library or a project dependency already uses") == 1
    assert prompt.count("do not import the module itself as a name of the package") == 1


def _test_authoring_prompt(feedback: str | None = None) -> str:
    return _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="test:acceptance",
            path=Path("docs/test/acceptance_criteria.md"),
            content="# Acceptance criteria\n",
        ),
        spec=ImplementSpec("docs/test/acceptance_criteria.md", ["src/tests"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
        feedback=feedback,
    )


def test_test_generation_prompt_forbids_a_test_that_waits_for_a_persons_record():
    """A test that passes only once a person has filled in a record can never go
    green in an unattended run. The rule must reach the first generation and the
    regeneration that carries returned test failures."""
    for prompt in (_test_authoring_prompt(), _test_authoring_prompt("1 failed: tests/test_x.py::test_review")):
        assert "Executed evidence only (a test must not wait for a person)" in prompt
        assert "You may prepare inputs and expected values." in prompt
        assert "Base the verdict only on results obtained by exercising the system in this run." in prompt
        assert "Fail the test if the specified conditions are not met or the test cannot observe the result in this run." in prompt
        assert "Use synthetic results only to unit-test the checker." in prompt
        assert "Do NOT write a test that reads a record a person fills in" in prompt
        assert "do not create such a record as an output file" in prompt
        assert "never make it a test or a prerequisite for passing" in prompt
        assert "never fill in a person's verdict yourself" in prompt
        assert "`codd: blocked vb=<id> reason=<short_reason>` marker rather than a test that waits" in prompt


def test_non_test_generation_prompt_omits_the_persons_record_rule():
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="design:summary", path=Path("docs/design/summary.md"), content="# Summary design\n",
        ),
        spec=ImplementSpec("docs/design/summary.md", ["src/app"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )
    assert "Executed evidence only" not in prompt


def test_non_test_generation_prompt_omits_e2e_no_runtime_import_rule():
    """The e2e-contract guidance is gated to test-targeting runs only."""
    prompt = _build_implementation_prompt(
        config={"project": {"language": "python"}},
        design_context=DesignContext(
            node_id="design:summary",
            path=Path("docs/design/summary.md"),
            content="# Summary design\n",
        ),
        spec=ImplementSpec("docs/design/summary.md", ["src/app"]),
        dependency_documents=[],
        conventions=[],
        coding_principles=None,
    )
    assert "E2E no-runtime-import contract" not in prompt


# ── Provenance banner placement (shebang-aware) ─────────────────────────

_BANNER = "@generated-by: codd implement\n@generated-from: docs/design/x.md (design:x)"


def test_prepend_banner_keeps_node_shebang_on_line_one():
    """A `#!/usr/bin/env node` bin entry keeps its shebang on line 1; the
    banner goes immediately after (else `tsc` raises TS18026)."""
    content = '#!/usr/bin/env node\nimport { run } from "./run";\nrun();\n'
    out = implementer_module._prepend_traceability_comment("src/cli.ts", _BANNER, content)
    lines = out.splitlines()
    assert lines[0] == "#!/usr/bin/env node"
    assert lines[1] == "// @generated-by: codd implement"
    assert "// @generated-from: docs/design/x.md (design:x)" in out
    assert 'import { run } from "./run";' in out


def test_prepend_banner_keeps_python_shebang_on_line_one():
    """Language-agnostic: a Python shebang also stays on line 1."""
    content = "#!/usr/bin/env python3\nimport sys\nsys.exit(0)\n"
    out = implementer_module._prepend_traceability_comment("src/tool.py", _BANNER, content)
    lines = out.splitlines()
    assert lines[0] == "#!/usr/bin/env python3"
    assert lines[1] == "# @generated-by: codd implement"
    assert "import sys" in out


def test_prepend_banner_non_shebang_unchanged():
    """Normal content (no shebang) → banner at the very top, as before."""
    content = 'import { run } from "./run";\nrun();\n'
    out = implementer_module._prepend_traceability_comment("src/cli.ts", _BANNER, content)
    lines = out.splitlines()
    assert lines[0] == "// @generated-by: codd implement"
    assert lines[1] == "// @generated-from: docs/design/x.md (design:x)"
    assert out.endswith('import { run } from "./run";\nrun();\n')


def test_prepend_banner_idempotent_for_shebang_file():
    """Applying the header twice to a shebang file must not duplicate the banner
    or push the shebang off line 1."""
    content = "#!/usr/bin/env node\nconsole.log(1);\n"
    once = implementer_module._prepend_traceability_comment("src/cli.ts", _BANNER, content)
    twice = implementer_module._prepend_traceability_comment("src/cli.ts", _BANNER, once)
    assert once == twice
    assert twice.splitlines()[0] == "#!/usr/bin/env node"
    assert twice.count("// @generated-by: codd implement") == 1


def test_prepend_banner_idempotent_for_non_shebang_file():
    """Idempotency for the ordinary top-of-file case is preserved."""
    content = "def f():\n    return 1\n"
    once = implementer_module._prepend_traceability_comment("src/m.py", _BANNER, content)
    twice = implementer_module._prepend_traceability_comment("src/m.py", _BANNER, once)
    assert once == twice
    assert once.count("# @generated-by: codd implement") == 1


def test_prepend_banner_shebang_ts_compiles_pattern():
    """A tiny TS bin file keeps the shebang on line 1, so `tsc` would accept it
    (no TS18026). Mirrors the codex2 dogfood regression."""
    content = "#!/usr/bin/env node\nconsole.log(1)\n"
    out = implementer_module._prepend_traceability_comment("src/cli.ts", _BANNER, content)
    assert out.startswith("#!/usr/bin/env node\n")
    # The shebang is the first line and nothing precedes it.
    assert out.index("#!/usr/bin/env node") == 0
    # Banner is still present (traceability preserved).
    assert "@generated-by: codd implement" in out
