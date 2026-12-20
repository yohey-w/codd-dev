"""Generation guidance follows the assigned work, including returned failures."""

from pathlib import Path

import pytest

from codd import implementer
from codd.greenfield.implement_test_feedback import DeclaredOutputs
from codd.greenfield.pipeline import GreenfieldPipeline, ImplementTaskRef
from codd.project_types import ProjectCapabilities


DESIGN = "docs/report.md"
SOURCE = "lib/report.py"
HELPER = "lib/checks/support.py"
CONFIG = {
    "project": {"type": "web", "language": "python"},
    "scan": {"source_dirs": ["./lib/"], "test_dirs": ["lib/checks", "./lib/quality/"]},
    "ai_commands": {"implement": "standard", "implement_one_shot": "one-shot"},
}
CLIENT = "When a browser client handles a finite, non-streaming response itself"
OBSERVER = "In browser tests and helpers"
SHARED = "A test runner may register the same setup separately for each importing file"


@pytest.mark.parametrize("command", [None, "standard"], ids=["one-shot", "disk"])
@pytest.mark.parametrize("recipient", [None, "body", "test"], ids=["mixed-draft", "body-repair", "test-repair"])
def test_instructions_reach_the_assigned_author(tmp_path, monkeypatch, command, recipient):
    (tmp_path / "docs").mkdir()
    (tmp_path / DESIGN).write_text("Report errors and keep the previous selection.")
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: CONFIG)
    # The application repair has a test-shaped name. A test repair can have a mixed scope.
    outputs = ("lib/test_catalog.py",) if recipient == "body" else (HELPER, SOURCE)
    calls = []

    def capture(selected, prompt, **kwargs):
        calls.append((selected, prompt))
        changed = outputs[:1] if recipient else outputs
        return "".join(f"=== FILE: {path} ===\nvalue = 1\n" for path in changed)

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", capture)
    if recipient:
        task = ImplementTaskRef("report", DESIGN, expected_outputs=outputs, title="Report")
        scope = DeclaredOutputs(tmp_path, outputs)
        scope.recipient = recipient
        GreenfieldPipeline(ai_command=command)._reimplement_tasks(
            tmp_path, [task], "Quoted evidence: Repair the application code. Write a single JSON object.",
            CONFIG, feedback_output_paths=scope,
        )
    else:
        implementer.implement_tasks(
            tmp_path, design=DESIGN, output_paths=["lib", "lib/checks"], expected_outputs=outputs,
            task_title="Report", ai_command=command,
        )

    [(selected, prompt)] = calls
    assert selected == (command or "one-shot")
    assert ("Write the output files to disk" in prompt) == bool(command)
    assert ("author BOTH" in prompt) == (recipient is None)
    assert ("permitted repair scope" in prompt) == bool(recipient)
    assert ("do not resubmit unchanged files" in prompt) == bool(recipient)
    assert ("Quoted evidence:" in prompt) == bool(recipient)
    instructions = prompt.split("Design document content:", 1)[0]
    assert instructions.count(CLIENT) == int(recipient != "test")
    assert instructions.count(OBSERVER) == instructions.count(SHARED) == int(recipient != "body")
    assert ("If you cannot write the report to disk" in instructions) == (recipient == "test")
    if recipient != "test":
        for phrase in (
            "read any body to completion exactly once", "before leaving any branch", "even on errors", "discarding",
            "empty and absent bodies", "intentional cancellation", "handoff to callers",
            "specified values, timing, visible errors and state", "without test-only behavior",
        ):
            assert phrase in instructions
    if recipient != "body":
        for phrase in (
            "read the same operation's finite response body in full",
            "Enforce the original deadline through that read, even after headers arrive",
            "fail with the cause if the read is incomplete", "Keep status and body assertions",
            "without substituting another request", "on the application's behalf",
            "only one live instance", "register and start it once for all callers",
            "complete teardown before restarting, even after failure",
            "Reconcile EVERY declared VB", "check the expected status and inspect the response body",
            "borrow the running instance or wait for it to stop", "observer readiness",
            "waits, timeouts and failures for late or missing completion", "only invariant parts",
            "cases stay isolated", "alone and in the full suite", "clean up, even on failure", "observe it afresh",
        ):
            assert phrase in instructions


def draft(outputs, modality="browser", *, title="Test browser responses", rederivation=None):
    return implementer._build_implementation_prompt(
        config=CONFIG,
        design_context=implementer.DesignContext(DESIGN, Path(DESIGN), "Browser tests and client code."),
        spec=implementer.ImplementSpec(DESIGN, [SOURCE, HELPER], expected_outputs=outputs, task_title=title),
        dependency_documents=[], conventions=[], coding_principles=None,
        capabilities=ProjectCapabilities(e2e_modality=modality),
        feedback="Repair the application code. Write a single JSON object.",
        rederivation=rederivation,
    )


@pytest.mark.parametrize("modality", ["browser", "cli", "device", "none"])
@pytest.mark.parametrize("outputs,source,tests", [
    pytest.param(["lib/spec/contest.py", "lib/checks/"], True, False, id="source-and-test-directory"),
    pytest.param(["lib/checks-extra/latest.py"], True, False, id="similar-root"),
    pytest.param([HELPER], False, True, id="helper"),
    pytest.param(["lib/test_report.py"], False, True, id="colocated-test"),
    pytest.param(["./lib/quality/*.py", SOURCE], True, True, id="mixed-glob"),
    pytest.param(["lib/", "lib/checks/", "lib/notes.md", "lib/checks/guide.md"], False, False, id="scaffold"),
    pytest.param(["library/client.py", "module:report.show"], False, False, id="unknown-kind"),
    pytest.param([], False, False, id="routing-only"),
])
def test_declared_kinds_and_modality_survive_ordinary_feedback(modality, outputs, source, tests):
    prompt = draft(outputs, modality)
    assert prompt.count(CLIENT) == int(source and modality == "browser")
    assert prompt.count(OBSERVER) == int(tests and modality == "browser")
    assert prompt.count(SHARED) == prompt.count("observer readiness") == int(tests)


def test_manual_and_verification_prompts_keep_their_own_scope(tmp_path):
    outputs = [SOURCE, HELPER]
    manual = draft(outputs, title="")
    scope = implementer._RederivationScope.build(tmp_path, CONFIG, [HELPER])
    verification = draft(outputs, rederivation=scope)
    assert "NOT part of this invocation" in verification
    for prompt in (manual, verification):
        assert "Reconcile EVERY declared VB" in prompt
        assert all(rule not in prompt for rule in (CLIENT, OBSERVER, SHARED))


def test_browser_response_reads_respect_intentional_cancellation_and_measurement_boundaries():
    prompt = draft([HELPER], title="Measure time to headers, then deliberately cancel the response.")
    instructions = prompt.split("Design document content:", 1)[0]
    [rule] = [line for line in instructions.splitlines() if line.startswith(f"- {OBSERVER}")]
    assert "only when observing a browser response" in rule
    assert (
        "If a non-streaming response should deliver a complete body, "
        "read the same operation's finite response body in full." in rule
    )
    assert (
        "Enforce the original deadline through that read, even after headers arrive, "
        "and fail with the cause if the read is incomplete." in rule
    )
    assert (
        "Verify bodyless responses, streams, intentional cancellation and handoff as designed, "
        "without failing on an expected interruption" in rule
    )
    assert "Keep status and body assertions and the specified measurement boundaries" in rule
    assert "a response whose completion is known and one that is cut short" in instructions
    assert (
        "For each HTTP request made in an end-to-end test, including redirects and browser requests, "
        "check the expected status and inspect the response body" in instructions
    )
