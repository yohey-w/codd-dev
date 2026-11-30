"""Run the greenfield timing paths with scripted inputs and verification."""

import json
import os
import subprocess
import sys
from datetime import datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from codd import coverage_execution_coherence as coherence, repair, timing
from codd.dag import DAG, Node
from codd.deployment.providers import ai_command
from codd.greenfield import implement_test_feedback as feedback, pipeline
from codd.languages.adapters import _pytest_feedback_probe as probe
from codd.languages.adapters.pytest_feedback import PytestFeedbackAdapter
from codd.project_types import CampaignReportSpec, VerifyCampaignSpec, VerifyCampaignStep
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
            assert "case_timings" not in json.loads(report.read_text())
            captured.append(json.loads(report.with_suffix(".timings").read_text()))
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

    [timings] = captured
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
    assert timing.RunTimer(deadline_clock=lambda: 10.0).fields(2.5) == {}


@pytest.fixture
def scripted_feedback(tmp_path, monkeypatch):
    case = "test_case.py::test_one"
    script = SimpleNamespace(timings=[], communicate=Mock(return_value=("", "")))
    adapter = SimpleNamespace(
        environment=lambda *_: {},
        instrument_command=lambda command, _: command,
        read=lambda *_: ({case: "passed"}, [], None, {}, script.timings),
    )
    harness = SimpleNamespace(_provision_env=Mock(), _checkpoint=Mock(), echo=Mock())
    state = {"ignored": [".codd/**"], "environment_paths": []}
    engine = feedback._Feedback(harness, tmp_path, [], state, {}, {}, adapter, (), [], ())
    monkeypatch.setattr(feedback.VerifyRunner, "feedback_test_command",
                        lambda *_: (["fake-suite"], tmp_path, {}, 1.0))
    record = {"number": 1, "runs": [], "isolated_seconds": 0.0}
    assert engine.prepare(record) is None

    class Process:
        returncode = 0

        def __init__(self, command, **kwargs):
            assert command == ["fake-suite"]

        def __enter__(self):
            return self

        def __exit__(self, *args):
            pass

        def communicate(self, *, timeout):
            return script.communicate(timeout=timeout)

    monkeypatch.setattr(feedback, "subprocess", SimpleNamespace(
        Popen=Process, PIPE=subprocess.PIPE, TimeoutExpired=subprocess.TimeoutExpired,
    ))
    return engine, record, case, script


def test_timing_g1_wall_clock_precedes_timeout_origin(scripted_feedback, monkeypatch):
    engine, record, case, script = scripted_feedback
    reads = []
    now = 0.0

    def monotonic():
        reads.append("monotonic")
        return now

    def wall_clock(_timezone):
        nonlocal now
        reads.append("wall")
        now += 0.01
        return datetime.fromisoformat("2026-12-01T00:00:00+00:00")

    def communicate(*, timeout):
        nonlocal now
        assert reads == ["wall", "monotonic", "monotonic"]
        assert timeout == pytest.approx(1.0)
        now += 0.995
        return "", ""

    clock = SimpleNamespace(monotonic=monotonic)
    monkeypatch.setattr(feedback, "time", clock)
    monkeypatch.setattr(timing, "time", clock)
    monkeypatch.setattr(timing, "datetime", SimpleNamespace(now=wall_clock))
    script.communicate.side_effect = communicate
    result = engine.run_tests(record, "isolate", case)
    assert result.unavailable is None
    assert record["runs"][0]["seconds"] == record["isolated_seconds"] == pytest.approx(0.995)


@pytest.mark.parametrize("file", [Path("checks/test_case.py"), ("checks", "test_case.py")])
def test_timing_g2_adapter_values_round_trip(scripted_feedback, file):
    engine, record, _, script = scripted_feedback
    case = ("test_case.py", "test_one")
    script.timings = [
        (case, {"file": file, "phases": {Path("call"): "0.25", "setup": "invalid", "teardown": float("inf")}}),
        (None, {"file": file, "phases": {"call": 1}}),
    ]
    assert engine.run_tests(record, "suite").unavailable is None
    assert record["runs"][0]["case_timings"] == {
        "files": {str(file): {"cases": 1, "seconds": 0.25}},
        "phases": {"call": 0.25},
        "slowest": [{"case": str(case), "phases": {"call": 0.25}, "seconds": 0.25}],
    }
    assert json.loads(json.dumps(record, allow_nan=False)) == record
    session = {"stages": {"implement": {"test_feedback": {"rounds": [record]}}}}
    pipeline.save_session(engine.root, session)
    assert pipeline.load_session(engine.root) == session


def test_timing_g3_long_verify_command_is_truncated_only_in_record(tmp_path, monkeypatch):
    command = "fake-check " + "検" * 8192
    node_id = "verification:" + "x" * 250

    class Template:
        def generate_test_command(self, state, kind):
            return command

        def execute(self, actual, *, cwd):
            assert actual == command
            return SimpleNamespace(passed=True, output="")

    monkeypatch.setitem(verify_runner.VERIFICATION_TEMPLATES, "fake-check", Template)
    dag = DAG()
    dag.add_node(Node(node_id, "verification_test", attributes={"template_ref": "fake-check"}))
    runner = verify_runner.VerifyRunner(tmp_path, {})
    with verify_runner.capture_verification_commands() as commands:
        [result] = runner._run_verification_tests(dag, {})
    assert result["passed"] and result["command"] == command
    [record] = commands
    assert record["passed"] and record["node_id"] == node_id
    assert record["command"] == command[:200]


@pytest.mark.parametrize("timing_state", ["missing", "corrupt", "partial_write"])
def test_timing_g3_probe_outcomes_survive_unreadable_timing(tmp_path, monkeypatch, timing_state):
    adapter = PytestFeedbackAdapter()
    for name, value in adapter.environment({}, tmp_path, tmp_path, [], None).items():
        monkeypatch.setenv(name, value)
    observer = probe._Probe()
    good, bad = "test_case.py::test_good", "test_case.py::test_bad"
    observer.phases[good] = dict.fromkeys(("setup", "call", "teardown"), "passed")
    observer.phases[bad] = {"setup": "passed", "call": "failed", "teardown": "passed"}
    observer.failures.append({"case": bad, "file": "test_case.py", "detail": "scripted failure"})
    observer.collection_errors["test_collect.py"] = "scripted collection error"
    # The outcome shape and the first four adapter values are those of main.
    expected = {
        "cases": {good: "passed", bad: "failed"},
        "failures": observer.failures,
        "environment": [],
        "collection_errors": observer.collection_errors,
        "exitstatus": 1,
    }
    if timing_state != "missing":
        observer.case_timings[good] = {"file": "test_case.py", "phases": {"call": 0.5}}
    if timing_state == "partial_write":
        dump = json.dump

        def interrupted_dump(data, stream):
            if Path(stream.name).suffix == ".timings":
                report = Path(stream.name).with_suffix(".json")
                assert json.loads(report.read_text()) == expected
                stream.write('{"test_case.py::test_good":')
                raise OSError("scripted timing write failure")
            dump(data, stream)

        monkeypatch.setattr(probe.json, "dump", interrupted_dump)
    observer.pytest_sessionfinish(SimpleNamespace(), 1)
    [report] = tmp_path.glob("report-*.json")
    assert json.loads(report.read_text()) == expected
    path = report.with_suffix(".timings")
    if timing_state == "missing":
        assert not path.exists()
    elif timing_state == "corrupt":
        path.write_bytes(b"\xff")
    else:
        assert path.read_text() == '{"test_case.py::test_good":'
    assert adapter.read(tmp_path, 1, "") == (
        expected["cases"], expected["failures"], None, expected["collection_errors"], [],
    )


@pytest.mark.parametrize("last_exit", [0, 1])
def test_timing_g4_typecheck_and_each_campaign_step_persist(tmp_path, monkeypatch, last_exit):
    root = make_stub_project(tmp_path, "unused-fake-ai")
    steps = tuple(
        VerifyCampaignStep(
            command_argv=(f"fake-{name}",),
            reports=(CampaignReportSpec(relpath=f".codd/{name}.json", format="fake-report"),),
        )
        for name in ("unit", "integration")
    )
    profile = SimpleNamespace(test_root="checks", verify_campaign=VerifyCampaignSpec(steps=steps))
    runners = _fake_runners([])
    del runners["verify_runner"]
    autopilot = pipeline.GreenfieldPipeline(echo=Mock(), **runners)
    monkeypatch.setattr(autopilot, "_resolve_layout_profile", lambda _: profile)
    monkeypatch.setattr(autopilot, "_layout_inputs", lambda _: ({}, "fake-language", [], ["checks"]))
    for gate in ("_stage_implement", "_ensure_test_runner", "_enforce_import_coherence",
                 "_ensure_lock_freshness", "_provision_env", "_enforce_implement_oracle_gate"):
        monkeypatch.setattr(autopilot, gate, Mock())

    calls = []

    def run_verify(project):
        runner = verify_runner.VerifyRunner(project, {})
        executed, failure = runner._run_typecheck_command({"verify": {"typecheck_command": "fake-typecheck"}})
        assert executed and failure is None
        return verify_runner.VerificationResult(True, typecheck_executed=executed)

    def run_typecheck(self, command, **kwargs):
        calls.append(command)
        return subprocess.CompletedProcess(command, 0, "", "")

    def run_campaign_step(argv, **kwargs):
        [command] = argv
        calls.append(command)
        name = command.removeprefix("fake-")
        (root / ".codd" / f"{name}.json").write_text("{}")
        return subprocess.CompletedProcess(argv, last_exit if name == "integration" else 0, "", "")

    execution = coherence.RunnerExecution(
        executed_passed_files=frozenset({"checks/test_case.py"}), total_cases=1, passed_cases=1,
    )
    adapter = SimpleNamespace(parse=lambda *a, **kw: execution)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", run_verify)
    monkeypatch.setattr(verify_runner.VerifyRunner, "_run_evidence_subprocess", run_typecheck)
    monkeypatch.setattr(coherence, "subprocess", SimpleNamespace(run=run_campaign_step))
    monkeypatch.setattr(coherence, "resolve_runner_report_adapter", lambda _: adapter)
    monkeypatch.setattr(coherence, "build_coherence_report",
                        lambda *a, **kw: coherence.CoherenceReport("fake", True, detail="scripted pass"))
    result = autopilot.run(root)
    assert result.status == ("failed" if last_exit else "success")
    assert calls == ["fake-typecheck", "fake-unit", "fake-integration"]
    [initial, unit, integration] = pipeline.load_session(root)["stages"]["verify"]["verification_runs"]
    [typecheck] = initial["commands"]
    assert [(entry["kind"], entry["command"], entry["passed"]) for entry in (typecheck, unit, integration)] == [
        ("typecheck_command", "fake-typecheck", True),
        ("verify_campaign", "fake-unit", True),
        ("verify_campaign", "fake-integration", last_exit == 0),
    ]
    for entry in (typecheck, unit, integration):
        assert_timing(entry)
