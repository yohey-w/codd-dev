"""Exercise the repair-facing evidence with real test runs and fake writers."""

import json
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from codd.dag import DAG, Node
from codd.greenfield.test_rederivation import STATUS_GREEN, run_test_rederivation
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
        {"request": 1000 + index, "address": hex(0xABCDEF + index),
         "reason": SECOND_REASON if 16 <= index < 32 else FIRST_REASON}
        for index in range(48)
    ]


@pytest.fixture
def owner_evidence(project_factory, measurements):  # noqa: F811
    pipeline, root, trace, _ = project_factory(initial={"case": {TEST_FILE: BODY}}, fixes={})
    (root / TEST_FILE).with_name("measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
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


def test_file_verify_failure_reaches_repair_within_window(tmp_path, verification_project):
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
    assert len(excerpt.split("\n[Full failure evidence:", 1)[0]) <= WINDOW_WITH_MARKER
    assert FIRST_REASON in excerpt
    assert SECOND_REASON in excerpt
    assert excerpt.count(REPEAT_LINE) == 1
    assert "[Other lines with the same shape: 95]" in excerpt
    full = _assert_excerpt(tmp_path, ".codd/verify", excerpt)
    assert full.count(REPEAT_LINE) >= 96
    assert FIRST_REASON in full and SECOND_REASON in full


def test_legacy_suite_keeps_full_failure_evidence(tmp_path, verification_project):
    runner = VerifyRunner(tmp_path, {})
    executed, _, _, failure = runner._run_test_command({})
    assert executed and failure is not None
    excerpt = failure.details["output"]
    assert FIRST_REASON in excerpt and SECOND_REASON in excerpt
    full = _assert_excerpt(tmp_path, ".codd/verify", excerpt)
    assert "Full diff:" in full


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
