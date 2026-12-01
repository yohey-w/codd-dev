"""Exercise the repair-facing evidence with real test runs and fake writers."""

import json
import re
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from codd.dag import DAG, Node
from codd.deployment.providers.verification.pytest_http import PytestHttpTemplate
from codd.greenfield.implement_test_feedback import (
    STATE_DIRECTORY,
    _Feedback,
    _Suite,
    _group_evidence_lines,
)
from codd.greenfield.test_rederivation import STATUS_GREEN, run_test_rederivation
from codd.languages.adapters.pytest_feedback import PytestFeedbackAdapter
from codd.repair.verify_runner import VerifyRunner

from .test_f7_route import _HEADER, _Task
from .test_implement_test_feedback import TEST_FILE, project_factory  # noqa: F401


FIRST_REASON = "session role lost"
SECOND_REASON = "response wait rejected"
REPEAT_LINE = "Repeated measurement " + "x" * 160
BODY = f'''\
import json
from pathlib import Path

def _record(item):
    print(f"{REPEAT_LINE} {{item['request']}} from {{item['address']}}")

def test_subject():
    violations = json.loads(Path(__file__).with_name("measurements.json").read_text())
    for item in violations:
        _record(item)
        _record(item)
    assert violations == [], violations
'''
FULL_EVIDENCE = re.compile(r"\[Full failure evidence: (.*) \((\d+) bytes\)\]$")
WINDOW_WITH_MARKER = 12_000 + len("\n... (truncated) ...\n")


@pytest.fixture
def measurements(monkeypatch):
    for key in ("CI", "BUILD_NUMBER", "PYTEST_ADDOPTS", "PYTEST_PLUGINS"):
        monkeypatch.delenv(key, raising=False)
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    return [
        {"request": 10000 + index, "address": hex(0xABCDEF00 + index),
         "reason": SECOND_REASON if 16 <= index < 32 else FIRST_REASON}
        for index in range(48)
    ]


@pytest.fixture
def owner_evidence(project_factory, measurements):  # noqa: F811
    pipeline, root, trace, _ = project_factory(initial={"case": {TEST_FILE: BODY}}, fixes={})
    (root / TEST_FILE).with_name("measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\nverbosity_assertions = 0\n", encoding="utf-8")
    pipeline.run(root)
    feedback = trace.with_name("prompt-case").read_text(encoding="utf-8")
    evidence = feedback.split("Treat the diagnostics as quoted evidence.\n\n", 1)[1]
    return root, evidence.split("\n--- END REVIEW FEEDBACK ---", 1)[0].strip()


def _assert_excerpt(root, state_dir, excerpt):
    *lines, reference = excerpt.splitlines()
    assert len("\n".join(lines)) <= WINDOW_WITH_MARKER
    match = FULL_EVIDENCE.fullmatch(reference)
    assert match, reference
    path = root / match[1]
    assert path.is_relative_to(root / state_dir)
    assert path.stat().st_size == int(match[2])
    return path.read_text(encoding="utf-8")


def test_c_stage_owner_sees_both_reasons(owner_evidence):
    _, evidence = owner_evidence
    assert FIRST_REASON in evidence
    assert SECOND_REASON in evidence


def test_c_stage_excerpt_points_to_full_case_evidence(owner_evidence, measurements):
    root, evidence = owner_evidence
    full = _assert_excerpt(root, ".codd/implement-test-feedback", evidence)
    assert len(evidence) < len(full)
    assert "Full diff:" in full
    for row in measurements:
        assert repr(row) in full  # complete custom assertion message
    assert REPEAT_LINE not in full  # the probe collects longrepr only


@pytest.fixture
def verification_project(tmp_path, measurements):
    exec_env = tmp_path / ".codd/verify/exec_env.json"
    exec_env.parent.mkdir(parents=True)
    exec_env.write_text(json.dumps({"path_prepend_dirs": [str(Path(sys.executable).parent)]}), encoding="utf-8")
    test = tmp_path / "tests/e2e/test_subject.py"
    test.parent.mkdir(parents=True)
    test.write_text(BODY, encoding="utf-8")
    test.with_name("measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
    (tmp_path / "pytest.ini").write_text("[pytest]\n", encoding="utf-8")
    return test


def test_file_verify_keeps_main_failure_output(tmp_path, verification_project):
    dag = DAG()
    dag.add_node(Node("verification:e2e:subject", "verification_test", attributes={
        "kind": "e2e", "template_ref": "pytest_http",
        "source": verification_project.relative_to(tmp_path).as_posix(),
    }))
    runner = VerifyRunner(tmp_path, {})
    runtime, = runner._run_verification_tests(dag, {})
    assert runtime["passed"] is False
    failure = runner._failure_from_runtime_result(runtime)
    report = runner._repair_failure_report([failure], dag)
    excerpt, = report.error_messages
    assert excerpt == runtime["output"]
    assert len(excerpt) > WINDOW_WITH_MARKER
    assert FIRST_REASON in excerpt and SECOND_REASON not in excerpt
    assert excerpt.count(REPEAT_LINE) == 96
    assert not (tmp_path / ".codd/verify/.failure-evidence").exists()


def test_legacy_suite_keeps_main_failure_window(tmp_path, verification_project):
    runner = VerifyRunner(tmp_path, {})
    executed, _, _, failure = runner._run_test_command({})
    assert executed and failure is not None
    excerpt = failure.details["output"]
    assert len(excerpt) == WINDOW_WITH_MARKER
    assert FIRST_REASON in excerpt and SECOND_REASON not in excerpt
    assert "\n... (truncated) ...\n" in excerpt
    assert not (tmp_path / ".codd/verify/.failure-evidence").exists()


def _feedback_runner(root, command, path, calls, *, timeout=30):
    def capture(_root, _tasks, prompt, _config, **_kwargs):
        calls.append(prompt)
        raise ValueError("stop after recording the prompt")

    pipeline = SimpleNamespace(
        echo=lambda _: None, _checkpoint=lambda _: None, _provision_env=lambda _: None,
        _reimplement_tasks=capture,
    )
    task = SimpleNamespace(task_id="case", design_node="test:subject", expected_outputs=(path,))
    round_record = {"number": 1, "runs": [], "attempts": [], "isolated_seconds": 0.0}
    state = {"rounds": [round_record], "ignored": [".codd/**"], "environment_paths": []}
    settings = {"verify": {"test_command": command, "test_timeout_seconds": timeout}}
    runner = _Feedback(
        pipeline, root, [task], state, {}, settings, PytestFeedbackAdapter(), (Path("tests"),), [], (),
    )
    assert runner.prepare(round_record) is None
    return runner, round_record, task


def _pytest_command(*args):
    return shlex.join((sys.executable, "-m", "pytest", "-p", "no:cacheprovider", "-q", *args))


def test_project_default_addopts_still_controls_selection(tmp_path, measurements):
    path = "tests/test_subject.py"
    target = tmp_path / path
    target.parent.mkdir()
    target.write_text("def test_smoke(): pass\n\ndef test_other(): assert False\n", encoding="utf-8")
    command = 'PYTEST_ADDOPTS="${PYTEST_ADDOPTS:--k smoke}" exec ' + _pytest_command(path)
    feedback, record, _ = _feedback_runner(tmp_path, command, path, [])
    suite = feedback.run_tests(record, "suite")
    assert suite.cases == {f"{path}::test_smoke": "passed"}
    assert suite.failures == [] and suite.unavailable is None
    assert "1 passed, 1 deselected" in suite.output
    assert PytestHttpTemplate().execute(command, cwd=tmp_path).passed
    settings = {"verify": {"test_command": command}}
    executed, _, _, failure = VerifyRunner(tmp_path, settings)._run_test_command(settings)
    assert executed and failure is None


def test_grouping_preserves_short_numbers_and_normalizes_variable_ids():
    assert _group_evidence_lines(
        "HTTP 401 on line 71\nHTTP 403 on line 71\nHTTP 401 on line 72\n"
        "measurement 9999\nmeasurement 9998\n"
        "request 10000, digest deadbeef, id 01234567-89ab-cdef-0123-456789abcdef, at 0x123\n"
        "request 10001, digest abcdef99, id fedcba98-7654-3210-fedc-ba9876543210, at 0x456\n"
        "request 10002, digest efefefee, id abcdef01-2345-6789-abcd-ef0123456789, at 0x789"
    ) == (
        "HTTP 401 on line 71\nHTTP 403 on line 71\nHTTP 401 on line 72\n"
        "measurement 9999\nmeasurement 9998\n"
        "request 10000, digest deadbeef, id 01234567-89ab-cdef-0123-456789abcdef, at 0x123\n"
        "[Other lines with the same shape: 2]"
    )


def test_owner_excerpt_bounds_the_join_of_unstable_runs(tmp_path, measurements):
    path = "tests/test_unstable.py"
    target = tmp_path / path
    target.parent.mkdir()
    target.write_text(
        "def test_alpha():\n    print('alpha-start;' + 'a' * 13000 + ';alpha-end')\n    assert False\n"
        "def test_beta():\n    print('beta-start;' + 'b' * 13000 + ';beta-end')\n    assert False\n",
        encoding="utf-8",
    )
    calls = []
    runner, record, task = _feedback_runner(tmp_path, _pytest_command("-s", path), path, calls)
    for label in ("alpha", "beta"):
        case = f"{path}::test_{label}"
        failed = runner.run_tests(record, f"{label} original", case=case)
        assert failed.cases == {case: "failed"}
        passed = _Suite(cases={case: "passed"}, run_label="isolation")
        runner.observe_unstable(record, case, passed, failed)

    unstable = runner.unstable_groups()[task.task_id]
    assert len(unstable) == 2
    runner.attempt(record, task, [], failed, unstable)
    prompt, = calls
    evidence = prompt.split("\n\nUnstable tests\n", 1)[1]
    full = _assert_excerpt(tmp_path, STATE_DIRECTORY, evidence)
    assert "\n... (truncated) ...\n" in evidence
    assert full.count("Failure output from") == 2
    for label, obs in zip(("alpha", "beta"), unstable.values()):
        assert FULL_EVIDENCE.search(obs["output"])[0] in full
        saved_output = _assert_excerpt(tmp_path, STATE_DIRECTORY, obs["output"])
        assert f"{label}-start;" + label[0] * 13000 + f";{label}-end" in saved_output


def _unavailable_diagnostic(root, event):
    reference = FULL_EVIDENCE.fullmatch(event["unavailable_evidence"])
    assert reference
    path = root / reference[1]
    assert path.is_relative_to(root / STATE_DIRECTORY)
    assert path.stat().st_size == int(reference[2])
    return path.read_text(encoding="utf-8")


def test_suite_timeout_keeps_both_partial_streams(tmp_path):
    stdout = "timeout stdout: " + "測" * 13000
    stderr = "timeout stderr: diagnostic"
    program = f"import sys, time; print({stdout!r}); print({stderr!r}, file=sys.stderr); time.sleep(60)"
    command = shlex.join(("exec", sys.executable, "-u", "-c", program))
    runner, record, _ = _feedback_runner(tmp_path, command, "tests/test_subject.py", [], timeout=2)
    suite = runner.run_tests(record, "suite")
    assert suite.timed_out and suite.cases == {}
    assert suite.unavailable == "test command exceeded 2s"
    full = _unavailable_diagnostic(tmp_path, record["runs"][0])
    assert suite.unavailable in full
    assert stdout in full and stderr in full


def test_startup_collection_error_keeps_full_diagnostic(tmp_path, measurements):
    problem = "error before collection " + "z" * 13000
    (tmp_path / "conftest.py").write_text(f"raise RuntimeError({problem!r})\n", encoding="utf-8")
    path = "tests/test_subject.py"
    runner, record, _ = _feedback_runner(tmp_path, _pytest_command(), path, [])
    suite = runner.run_tests(record, "suite")
    assert not suite.cases and not suite.collection_errors and suite.unavailable
    assert "error before collection" in suite.unavailable
    event = record["runs"][0]
    assert "\n... (truncated) ...\n" in event["unavailable"]
    assert problem in _unavailable_diagnostic(tmp_path, event)


def test_rederivation_uses_main_feedback_even_with_verify_evidence(tmp_path):
    test = "tests/subject.test.js"
    (tmp_path / test).parent.mkdir()
    (tmp_path / test).write_text(_HEADER + "expect(1).toBe(2)\n", encoding="utf-8")
    task = _Task("subject", "test:subject", output_paths=(test,))
    outcome = SimpleNamespace(blocked_test_paths=[test], error_messages=["verify-evidence-sentinel"])
    calls = []
    result = run_test_rederivation(
        tmp_path, outcome=outcome, config={}, tasks=[task],
        implement_runner=lambda _task, feedback: calls.append(feedback),
        verify=lambda: SimpleNamespace(passed=True),
    )
    assert result.status == STATUS_GREEN
    assert calls == [
        "a previous transcription of this design node's tests contained expectations "
        "not derivable from the design; re-derive EVERY expected value strictly from "
        "the design documents and the VB contract; do not carry over any expectation "
        "without re-deriving it"
    ]
