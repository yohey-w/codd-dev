"""Run the greenfield timing paths with scripted inputs and verification."""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from codd import repair, timing
from codd.dag import DAG, Node
from codd.deployment.providers import ai_command
from codd.greenfield import implement_test_feedback as feedback, pipeline
from codd.languages.adapters.pytest_feedback import PytestFeedbackAdapter
from codd.repair import verify_runner

from .conftest import make_stub_project
from .test_implement_test_feedback import DESIGN, FIXED, TEST_FILE, TESTS
from .test_pipeline import _fake_runners
from .test_verify_confirmation import _passing_verify, _runtime_failure


def assert_timing(event):
    assert datetime.fromisoformat(event["started_at"].replace("Z", "+00:00")).utcoffset() == timedelta(0)
    assert isinstance(event["seconds"], (int, float)) and event["seconds"] >= 0


@pytest.fixture
def fake_timing_pipeline(tmp_path, monkeypatch):
    root = make_stub_project(tmp_path, "unused-fake-ai")
    source = root / TEST_FILE
    source.parent.mkdir()
    source.write_text(TESTS)
    task = pipeline.ImplementTaskRef("example", DESIGN, expected_outputs=(TEST_FILE,))
    case_id = f"{TEST_FILE}::test_subject"
    echo = []

    def read(scratch, returncode, output):
        cases = {case_id: "failed" if returncode else "passed"}
        failures = [{"case": case_id, "file": TEST_FILE, "origin": TEST_FILE,
                     "paths": [], "phase": "call", "detail": "scripted failure"}] if returncode else []
        return cases, failures, None, {}

    adapter = SimpleNamespace(environment=lambda *args: {}, instrument_command=lambda cmd, _: cmd,
                              read=read, test_metrics=lambda *args, **kwargs: (2, 2, 0))
    profile = SimpleNamespace(tests=SimpleNamespace(feedback_adapter="fake-feedback",
                                                   feedback_runtime_paths=(), feedback_environment_paths=(),
                                                   assertion_hints={}))
    monkeypatch.setattr(feedback, "resolve_language_profile", lambda _: profile)
    monkeypatch.setattr(feedback, "ensure_builtin_adapters_registered", lambda: None)
    def get_adapter(kind, name):
        assert (kind, name) == ("test_feedback", "fake-feedback")
        return adapter

    monkeypatch.setattr(feedback, "default_adapter_registry", SimpleNamespace(get=get_adapter))
    monkeypatch.setattr(feedback.VerifyRunner, "feedback_test_command",
                        lambda *_: (["fake-tests"], root, {}, 30))

    class Process:
        def __init__(self, command, **kwargs):
            assert command == ["fake-tests"]
            self.returncode = int(source.read_text() == TESTS)

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, *, timeout):
            return "", ""

    monkeypatch.setattr(feedback, "subprocess", SimpleNamespace(Popen=Process, PIPE=subprocess.PIPE,
                                                                 TimeoutExpired=subprocess.TimeoutExpired))
    monkeypatch.setattr(pipeline, "_enforce_stage_coverage_gate", Mock())
    runners = _fake_runners([])
    del runners["verify_runner"]
    autopilot = pipeline.GreenfieldPipeline(echo=echo.append, **runners)
    monkeypatch.setattr(autopilot, "_layout_inputs", lambda _: ({}, "fake-language", [], ["checks"]))
    monkeypatch.setattr(autopilot, "_resolve_layout_profile", lambda _: None)
    for gate in ("_ensure_test_runner", "_enforce_import_coherence", "_ensure_lock_freshness",
                 "_provision_env", "_enforce_implement_oracle_gate"):
        monkeypatch.setattr(autopilot, gate, Mock())

    def implement(project, record, options):
        feedback.run_implement_test_feedback(autopilot, project, [task], record, {**options, "coverage_gate": True})

    def reimplement(project, selected, prompt, config, **kwargs):
        assert selected == [task]
        assert "scripted failure" in prompt
        source.write_text(FIXED)

    monkeypatch.setattr(autopilot, "_stage_implement", implement)
    monkeypatch.setattr(autopilot, "_reimplement_tasks", reimplement)
    red = verify_runner.VerificationResult(False, failures=[_runtime_failure()])
    verify = Mock(side_effect=[red, _passing_verify()])
    confirm = Mock(return_value=True)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", verify)
    monkeypatch.setattr(verify_runner, "rerun_verification_tests", confirm)
    result = autopilot.run(root)
    assert result.status == "success", result.error
    verify.assert_has_calls([call(root), call(root)])
    confirm.assert_called_once_with(root, red.failures)
    return pipeline.load_session(root)["stages"], echo


def test_timing_y1_all_feedback_commands(fake_timing_pipeline):
    stages, _ = fake_timing_pipeline
    [round_record] = stages["implement"]["test_feedback"]["rounds"]
    runs = round_record["runs"]
    assert {run["purpose"] for run in runs} >= {"round 1 suite", "isolate", "candidate suite"}
    assert round_record["attempts"][0]["decision"] == "accepted"
    for run in runs:
        assert_timing(run)
        assert "case_timings" not in run
    assert round_record["isolated_seconds"] == sum(run["seconds"] for run in runs if run["purpose"] == "isolate")


def test_timing_y3_verification_passes_are_persisted(fake_timing_pipeline):
    stages, _ = fake_timing_pipeline
    runs = stages["verify"]["verification_runs"]
    assert [(run["kind"], run["passed"], run["failure_count"]) for run in runs] == [
        ("initial", False, 1), ("flake_confirmation", True, 0), ("restart", True, 0),
    ]
    for run in runs:
        assert_timing(run)


def test_timing_verify_commands_and_post_repair_runs(tmp_path, monkeypatch):
    root = make_stub_project(tmp_path, "unused-fake-ai")
    settings = {"verify": {"test_command": "check suite"}}
    dag = DAG()
    for name in ("check-first", "check-second"):
        dag.add_node(Node(name, "verification_test", attributes={"template_ref": "fake-check"}))
    verdicts = iter([False, False, False, True, True, True, True, True])

    class Template:
        def generate_test_command(self, state, kind):
            return state.identifier

        def execute(self, command, *, cwd):
            return SimpleNamespace(passed=next(verdicts), output="scripted result")

    def standalone(project):
        runner = verify_runner.VerifyRunner(project, settings)
        nodes = runner._run_verification_tests(dag, settings)
        failures = [runner._failure_from_runtime_result(node) for node in nodes if not node["passed"]]
        executed, command, _, failure = runner._run_test_command(settings)
        assert not failure
        return verify_runner.VerificationResult(not failures, failures, runtime_results=nodes,
                                               tests_executed=executed, test_command=command)

    def repair_run(*args, verify_callable, **kwargs):
        assert verify_callable().passed
        return SimpleNamespace(status="REPAIR_SUCCESS", attempts=[object()])

    monkeypatch.setitem(verify_runner.VERIFICATION_TEMPLATES, "fake-check", Template)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", standalone)
    monkeypatch.setattr(verify_runner.VerifyRunner, "_run_evidence_subprocess",
                        lambda self, command, **kwargs: subprocess.CompletedProcess(command, 0, "ok", ""))
    monkeypatch.setattr(repair, "RepairLoop", lambda *_: SimpleNamespace(run=repair_run))
    monkeypatch.setattr(ai_command, "SubprocessAiCommand", Mock())
    runs = []
    pipeline._default_verify_runner(root, ai_command=None, max_repair_attempts=1, echo=Mock(), runs=runs)

    assert [(run["kind"], run["passed"], run["failure_count"]) for run in runs] == [
        ("initial", False, 2), ("flake_confirmation", False, 1),
        ("repair_reverify", True, 0), ("post_repair", True, 0),
    ]
    for run in runs:
        expected = ["check-first", "check-second"]
        if run["kind"] != "flake_confirmation":
            expected.append("check suite")
        assert [cmd["command"] for cmd in run["commands"]] == expected
        for command in run["commands"]:
            assert_timing(command)


def test_timing_y5_echo_matches_main(fake_timing_pipeline):
    _, echo = fake_timing_pipeline
    # Captured from the same scripted run on 744a2ac.
    assert echo == [
        "[greenfield] stack contract intake: no `stack:` block (framework layer opt-out)",
        "[greenfield] stage init: skipped CoDD config dir already exists: codd/",
        "[greenfield] stage elicit: done findings=0",
        "[greenfield] stage plan: done 2 wave(s)",
        "[greenfield] generate wave 1: 1 generated, 0 skipped",
        "[greenfield] generate wave 2: 1 generated, 0 skipped",
        "[greenfield] stage generate: done 2 wave(s) generated",
        "[implement test feedback] round 1 suite: fake-tests",
        "[implement test feedback] round 1 suite: 1 failure(s)/error(s)",
        "[implement test feedback] isolate: fake-tests [checks/test_subject.py::test_subject]",
        "[implement test feedback] isolate: 1 failure(s)/error(s)",
        "[implement test feedback] returning 1 reproducible failure(s)/error(s) to example",
        "[implement test feedback] candidate suite: fake-tests",
        "[implement test feedback] candidate suite: 0 failure(s)/error(s)",
        "[implement test feedback] candidate isolate: fake-tests [checks/test_subject.py::test_subject]",
        "[implement test feedback] candidate isolate: 0 failure(s)/error(s)",
        "[implement test feedback] example: accepted · failures decreased · owner 1 → 0 · suite 1 → 0",
        "[implement test feedback] round 1: 0 failure(s)/error(s) remain · 0 passed in isolation",
        "[greenfield] stage implement: done",
        "[greenfield] flaky verification: verification:file:example failed initially but passed on rerun; "
        "restarting full verification",
        "[greenfield] stage verify: done verification passed (tests executed: check suite)",
        "[greenfield] stage ci_scaffold: skipped skipped — CI workflow already present (.github/workflows/ci.yml)",
        "[greenfield] stage propagate: done committed=0",
        "[greenfield] stage check: done health check passed",
    ]


def test_timing_y2_probe_and_feedback_summary(tmp_path, monkeypatch):
    (tmp_path / "test_one.py").write_text(
        "import time\nimport pytest\n"
        "@pytest.fixture\ndef slow_setup():\n    time.sleep(0.2)\n"
        "def test_slow(slow_setup):\n    pass\n"
        "def test_fast():\n    pass\n"
    )
    (tmp_path / "test_two.py").write_text("def test_other():\n    pass\n")
    captured = []

    class Adapter(PytestFeedbackAdapter):
        def read(self, scratch, returncode, output):
            [report] = scratch.glob("report-*.json")
            captured.append(json.loads(report.read_text()))
            return super().read(scratch, returncode, output)

    env = {key: value for key, value in os.environ.items() if not key.startswith("PYTEST_")}
    env["PYTEST_DISABLE_PLUGIN_AUTOLOAD"] = "1"
    command = [sys.executable, "-m", "pytest", "-q", "-p", "no:cacheprovider"]
    monkeypatch.setattr(feedback.VerifyRunner, "feedback_test_command", lambda *_: (command, tmp_path, env, 30))
    fake_pipeline = SimpleNamespace(_provision_env=Mock(), _checkpoint=Mock(), echo=Mock())
    engine = feedback._Feedback(fake_pipeline, tmp_path, [], {"ignored": [".codd/**"], "environment_paths": []},
                                {}, {}, Adapter(), (), [], ())
    round_record = {"number": 1, "runs": []}
    assert engine.prepare(round_record) is None
    suite = engine.run_tests(round_record, "suite")
    assert len(suite.cases) == 3 and not suite.unavailable

    [report] = captured
    timings = report["case_timings"]
    phases = {"setup", "call", "teardown"}
    assert timings.keys() == suite.cases.keys()
    assert all(set(item["phases"]) == phases for item in timings.values())
    slow = "test_one.py::test_slow"
    assert timings[slow]["phases"]["setup"] >= 0.2

    [run] = round_record["runs"]
    summary = run["case_timings"]
    assert summary["phases"] == pytest.approx({
        phase: sum(item["phases"][phase] for item in timings.values()) for phase in phases
    })
    for file, count in (("test_one.py", 2), ("test_two.py", 1)):
        assert summary["files"][file] == {
            "cases": count,
            "seconds": pytest.approx(sum(sum(item["phases"].values()) for item in timings.values()
                                         if item["file"] == file)),
        }
    assert summary["slowest"][0]["case"] == slow
    assert summary["slowest"][0]["phases"] == timings[slow]["phases"]


def test_timing_limits_retained_cases():
    samples = [(f"case {i}", {"file": "checks/file", "phases": {"call": i}}) for i in range(24)]
    summary = feedback._summarize_case_timings(samples)
    assert summary["files"] == {"checks/file": {"seconds": sum(range(24)), "cases": 24}}
    assert [item["seconds"] for item in summary["slowest"]] == list(range(23, 3, -1))


def test_timing_uses_monotonic_and_tolerates_timestamp_failure(monkeypatch):
    monkeypatch.setattr(timing, "time", SimpleNamespace(monotonic=Mock(side_effect=[10.0, 12.5])))
    timer = timing.RunTimer()
    assert timer.fields()["seconds"] == 2.5
    monkeypatch.setattr(timing, "datetime", SimpleNamespace(now=Mock(side_effect=OSError)))
    assert timing.RunTimer(started=10.0).fields(2.5) == {}
