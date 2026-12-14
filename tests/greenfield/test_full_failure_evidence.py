"""Exercise the repair-facing evidence with real test runs and fake writers."""

import json
import re
import shlex
import subprocess
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

from codd.dag import DAG, Node
from codd.deployment.providers.verification.pytest_http import PytestHttpTemplate
from codd.greenfield import implement_test_feedback
from codd.greenfield.implement_test_feedback import (
    STATE_DIRECTORY,
    _ADVICE,
    _Feedback,
    _REGRESSION_REASON,
    _Suite,
    _UNSTABLE_ADVICE,
    _group_evidence_lines,
)
from codd.greenfield.test_rederivation import STATUS_GREEN, run_test_rederivation
from codd.implementer import _existing_output_files_context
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


def _feedback_runner(root, command, path, calls, *, timeout=30, extra_outputs=()):
    def capture(_root, _tasks, prompt, _config, **_kwargs):
        calls.append(prompt)
        raise ValueError("stop after recording the prompt")

    pipeline = SimpleNamespace(
        echo=lambda _: None, _checkpoint=lambda _: None, _provision_env=lambda _: None,
        _reimplement_tasks=capture,
    )
    task = SimpleNamespace(task_id="case", design_node="test:subject", expected_outputs=(path, *extra_outputs))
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
    evidence = prompt.split(f"\n\n{_UNSTABLE_ADVICE}\n\n", 1)[1]
    full = _assert_excerpt(tmp_path, STATE_DIRECTORY, evidence)
    assert "\n... (truncated) ...\n" in evidence
    assert full.count("Failure output from") == 2
    for label, obs in zip(("alpha", "beta"), unstable.values()):
        assert FULL_EVIDENCE.search(obs["output"])[0] in full
        saved_output = _assert_excerpt(tmp_path, STATE_DIRECTORY, obs["output"])
        assert f"{label}-start;" + label[0] * 13000 + f";{label}-end" in saved_output


def _saved_run_diagnostic(root, event, evidence_key="unavailable_evidence"):
    reference = FULL_EVIDENCE.fullmatch(event[evidence_key])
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
    full = _saved_run_diagnostic(tmp_path, record["runs"][0])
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
    assert problem in _saved_run_diagnostic(tmp_path, event)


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


def _project_test(root, body):
    path = "tests/test_subject.py"
    (root / path).parent.mkdir()
    (root / path).write_text(body, encoding="utf-8")
    (root / "pytest.ini").write_text("[pytest]\nverbosity_assertions = 0\n", encoding="utf-8")
    return path


def test_e6_judgment_matches_main_suite_and_isolation(tmp_path, measurements):
    path = _project_test(tmp_path, '''\
import pytest

def test_expected_message():
    with pytest.raises(AssertionError, match="Use -v to get more diff"):
        assert list(range(40)) == []

def test_failure():
    items = [{"item": n} for n in range(40)]
    assert items == [], items

def test_followup():
    pass
''')
    command = _pytest_command(path)
    runner, record, _ = _feedback_runner(tmp_path, command, path, [])
    case = f"{path}::test_failure"
    for selected, expected_cases in (
        (None, {f"{path}::test_expected_message": "passed", case: "failed", f"{path}::test_followup": "passed"}),
        (case, {case: "failed"}),
    ):
        # Plain pytest is the main branch's assertion/terminal behavior. Compare
        # the full captured streams apart from the wall time printed by pytest.
        main = subprocess.run(shlex.split(_pytest_command(selected or path)), cwd=tmp_path,
                              capture_output=True, text=True, check=False)
        observed = runner.run_tests(record, "isolate" if selected else "suite", case=selected)
        assert main.returncode == 1
        assert observed.unavailable is None and observed.cases == expected_cases
        assert len(observed.failures) == 1 and observed.failures[0]["case"] == case
        output = "\n".join(part for part in (main.stdout, main.stderr) if part)
        elapsed = r" in \d+(?:\.\d+)?s(?=\s*$)"
        assert re.sub(elapsed, "", observed.output) == re.sub(elapsed, "", output)


def test_e6_replays_only_omitted_diagnostic_and_only_once(tmp_path, measurements, monkeypatch):
    path = _project_test(tmp_path, BODY + "\ndef test_short():\n    assert False, 'Full output truncated'\n")
    (tmp_path / path).with_name("measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
    calls = []
    runner, record, task = _feedback_runner(tmp_path, _pytest_command(path), path, calls)
    suite = runner.run_tests(record, "suite")
    record.update(screened={}, isolated=0, passed_in_isolation=0)
    failures, problem = runner.screen(record, task.task_id, suite, suite.failures, set())
    assert problem is None and len(failures) == 2
    assert SECOND_REASON not in suite.output
    assert "Use -v to get more diff" in failures[0]["detail"]
    assert SECOND_REASON not in failures[0]["detail"]
    before_replay = record["isolated_seconds"]
    replays = []
    execute = runner._execute_tests

    def track(case, timeout, started, *, detailed=False, **options):
        replays.append((case, timeout, detailed))
        return execute(case, timeout, started, detailed=detailed, **options)

    monkeypatch.setattr(runner, "_execute_tests", track)
    runner.attempt(record, task, failures, suite, {})
    assert replays == [(f"{path}::test_subject", runner.timeout - before_replay, True)]
    assert record["isolated_seconds"] > before_replay
    assert len(record["runs"]) == 3  # suite and the two judgment runs
    assert record["attempts"][0]["isolated_before"] == 2
    assert SECOND_REASON not in failures[0]["detail"]
    prompt, = calls
    assert FIRST_REASON in prompt and SECOND_REASON in prompt and "Full output truncated" in prompt


@pytest.mark.parametrize("replay_outcome", ["passes", "setup fails", "other assertion fails", "no time"])
def test_e6_keeps_original_when_replay_cannot_reproduce(tmp_path, measurements, replay_outcome):
    path = _project_test(tmp_path, f'''\
import pytest

@pytest.fixture
def verbose(request):
    enabled = request.config.get_verbosity("assertions") >= 2
    if enabled and {replay_outcome!r} == "setup fails":
        pytest.fail("discard this replay")
    return enabled

def test_subject(verbose):
    if verbose and {replay_outcome!r} != "no time":
        if {replay_outcome!r} == "other assertion fails":
            assert False, "discard this replay"
        return
    items = [{{"item": n}} for n in range(40)]
    assert items == [], items
''')
    calls = []
    runner, record, task = _feedback_runner(tmp_path, _pytest_command(path), path, calls)
    case = f"{path}::test_subject"
    observed = runner.run_tests(record, "isolate", case=case)
    assert observed.cases == {case: "failed"}
    if replay_outcome == "no time":
        record["isolated_seconds"] = runner.timeout
    runner.attempt(record, task, observed.failures, observed, {})
    prompt, = calls
    assert "Use -v to get more diff" in prompt
    assert "Full diff:" not in prompt
    assert "AssertionError: discard this replay" not in prompt and "Failed: discard this replay" not in prompt


def test_e7_literal_placeholders_do_not_match_masked_numbers():
    lines = ["HTTP 401: unexpected token (#)", "HTTP 401: unexpected token (⟨num⟩)",
             "HTTP 401: unexpected token (12345)", "HTTP 401: unexpected token (54321)"]
    assert _group_evidence_lines("\n".join(lines)).splitlines() == [
        *lines[:3], "[Other lines with the same shape: 1]",
    ]


def test_e8_keeps_fixed_instructions_outside_combined_evidence_window(tmp_path):
    path = _project_test(tmp_path, "def test_subject():\n    pass\n")
    calls = []
    runner, record, task = _feedback_runner(tmp_path, _pytest_command(path), path, calls)
    stable = f"{path}::test_subject"
    failure = {"case": stable, "file": path, "phase": "call", "origin": path, "detail": "s" * 3500}
    suite = _Suite(cases={stable: "failed"}, failures=[failure])
    unstable = {f"{path}::test_unstable": {
        "file": path, "passed_in": "1", "failed_in": "2", "output": "u" * 11000,
    }}
    record["attempts"].append({
        "owner": task.task_id, "decision": "rejected",
        "reason": f"{_REGRESSION_REASON}: tests/test_other.py::test_regression",
        "rejection_output": "r" * 11000,
    })
    runner.attempt(record, task, suite.failures, suite, unstable)
    prompt, = calls
    assert _ADVICE in prompt and _UNSTABLE_ADVICE in prompt
    instructions, evidence = prompt.split("Treat them as quoted evidence.\n", 1)
    assert "Fix the implementation so the test continues to pass." in evidence.split("\n\n", 1)[0]
    assert "Your latest rejected attempt" in instructions
    excerpt = evidence.split("\n\n", 1)[1]
    full = _assert_excerpt(tmp_path, STATE_DIRECTORY, excerpt)
    assert "... (truncated) ..." in excerpt
    assert "s" * 3500 in full and "u" * 11000 in full and "r" * 11000 in full
    assert _ADVICE not in full and _UNSTABLE_ADVICE not in full


def test_e9_state_files_do_not_match_declared_outputs_on_second_round(tmp_path, measurements):
    path = _project_test(tmp_path, "import pytest\n\ndef test_subject():\n"
                         "    pytest.fail('diagnostic:' + 'z' * 18000, pytrace=False)\n")
    fixture = tmp_path / "tests/fixture.txt"
    fixture.write_text("project fixture", encoding="utf-8")
    runner, record, task = _feedback_runner(tmp_path, _pytest_command(path), path, [], extra_outputs=(
        "**/*.txt", ".codd/", ".codd/explicit.txt",
    ))
    runner.run_tests(record, "suite")
    state = tmp_path / ".codd"
    explicit = state / "explicit.txt"
    explicit.write_text("internal state", encoding="utf-8")
    second = {"number": 2, "runs": [], "attempts": [], "isolated_seconds": 0.0}
    assert runner.prepare(second) is None
    scope = runner.outputs[task.task_id]
    assert scope.allows(fixture)
    context = _existing_output_files_context(tmp_path, list(scope.names))
    assert "project fixture" in context
    assert "internal state" not in context and "diagnostic:" + "z" * 18000 not in context
    snapshot = runner.snapshot.capture()
    artifacts = list(state.rglob("*.txt"))
    assert len(artifacts) >= 2
    for file in artifacts:
        relative = file.relative_to(tmp_path)
        assert scope.excludes(relative) and not scope.allows(file)
        assert relative.as_posix() not in snapshot
    explicit.write_text("new internal state", encoding="utf-8")
    runner.snapshot.restore(snapshot)
    assert explicit.read_text(encoding="utf-8") == "new internal state"


@pytest.mark.parametrize("masked_exit", [False, True])
def test_e10_keeps_precollection_error_after_reported_cases(tmp_path, measurements, masked_exit):
    path = _project_test(tmp_path, "def test_subject():\n    pass\n")
    later = tmp_path / "later"
    later.mkdir()
    problem = "startup error: " + "x" * 15000 + ":end"
    (later / "conftest.py").write_text(f"raise RuntimeError({problem!r})\n", encoding="utf-8")
    command = f"{_pytest_command(path)} && (cd later && {_pytest_command()})"
    if masked_exit:
        command += "; true"
    runner, record, _ = _feedback_runner(tmp_path, command, path, [])
    suite = runner.run_tests(record, "suite")
    assert suite.cases == {f"{path}::test_subject": "passed"}
    assert bool(suite.unavailable) is not masked_exit and not suite.collection_errors
    evidence_key = "unreported_evidence" if masked_exit else "unavailable_evidence"
    assert problem in _saved_run_diagnostic(tmp_path, record["runs"][0], evidence_key)


@pytest.mark.parametrize("timeout", [6, 10], ids=["exhausted", "remaining"])
def test_e11_replays_only_after_the_rounds_judgment_isolates(tmp_path, monkeypatch, timeout):
    first = _project_test(tmp_path, "def test_subject(): pass\n")
    second = "tests/test_second.py"
    (tmp_path / second).write_text("def test_subject(): pass\n", encoding="utf-8")
    calls = []
    runner, _, _ = _feedback_runner(tmp_path, _pytest_command("tests"), first, calls, timeout=timeout)
    runner.tasks.append(SimpleNamespace(task_id="second", design_node="test:second", expected_outputs=(second,)))
    runner.state["rounds"].clear()

    cases = [f"{path}::test_subject" for path in (first, second)]
    files = dict(zip(cases, (first, second)))
    durations = dict(zip(cases, (4, 2)))
    now = 0.0
    commands = []

    def execute(case, budget, _started, *, detailed=False, restore=None):
        nonlocal now
        commands.append((case, budget, detailed))
        duration = durations.get(case, 0)
        now += min(duration, budget)
        if duration > budget:
            return _Suite(timed_out=True, unavailable="test command timed out"), ""
        selected = [case] if case else cases
        outcomes = dict.fromkeys(selected, "failed")
        failures = [
            {"case": name, "file": files[name], "origin": files[name], "phase": "call",
             "detail": "full assertion diff" if detailed else "Use -v to get more diff"}
            for name in selected
        ]
        return _Suite(cases=outcomes, failures=failures), ""

    monkeypatch.setattr(implement_test_feedback, "time", SimpleNamespace(monotonic=lambda: now))
    monkeypatch.setattr(runner, "_execute_tests", execute)
    runner.run(1)

    record, = runner.state["rounds"]
    assert [(event.get("case"), event["executed_cases"], event["failures_and_errors"]) for event in record["runs"]] == [
        (None, 2, 2), (cases[0], 1, 1), (cases[1], 1, 1),
    ]
    expected_commands = [(None, timeout, False), (cases[0], timeout, False), (cases[1], timeout - 4, False)]
    if timeout > 6:
        expected_commands.append((cases[1], timeout - 6, True))
    assert commands == expected_commands
    assert [(attempt["owner"], attempt["isolated_before"]) for attempt in record["attempts"]] == [
        ("case", 1), ("second", 1),
    ]
    first_prompt, second_prompt = calls
    assert "Use -v to get more diff" in first_prompt and "Detailed rerun:" not in first_prompt
    assert "Use -v to get more diff" in second_prompt
    assert ("full assertion diff" in second_prompt) == (timeout > 6)


def test_e12_keeps_judgment_reason_when_detailed_replay_fails_at_same_line(tmp_path, measurements):
    (tmp_path / "reasons.txt").write_text("original-parser-bug\nfallback-server-bug\n", encoding="utf-8")
    path = _project_test(tmp_path, '''\
from pathlib import Path

def test_subject():
    original, fallback = Path('reasons.txt').read_text().splitlines()
    try:
        assert list(range(40)) == []
    except AssertionError as error:
        reason = original if 'Use -v to get more diff' in str(error) else fallback
    rows = [{'reason': reason}] * 40
    assert rows == [], rows
''')
    calls = []
    runner, _, _ = _feedback_runner(tmp_path, _pytest_command("--tb=short", path), path, calls)
    runner.state["rounds"].clear()
    runner.run(1)

    prompt, = calls
    assert "Changing the assertion display can produce a different failure reason." in prompt
    original, detailed = prompt.split("\n\nDetailed rerun:", 1)
    assert "original-parser-bug" in original and "Use -v to get more diff" in original
    assert "fallback-server-bug" not in original and "fallback-server-bug" in detailed


def test_e13_replays_indented_omission_in_native_traceback(tmp_path, measurements):
    path = _project_test(tmp_path, BODY)
    (tmp_path / path).with_name("measurements.json").write_text(json.dumps(measurements), encoding="utf-8")
    calls = []
    runner, record, task = _feedback_runner(tmp_path, _pytest_command("--tb=native", path), path, calls)
    observed = runner.run_tests(record, "isolate", f"{path}::test_subject")
    failure, = observed.failures
    omission = next(line for line in failure["detail"].splitlines() if "Use -v to get more diff" in line)
    assert omission.startswith(" ") and SECOND_REASON not in failure["detail"]

    runner.attempt(record, task, observed.failures, observed, {})
    prompt, = calls
    assert FIRST_REASON in prompt and SECOND_REASON in prompt
