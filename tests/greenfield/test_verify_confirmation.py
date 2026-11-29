"""Greenfield verification confirmation with scripted verify and repair results."""

from __future__ import annotations

import json
from types import SimpleNamespace
from unittest.mock import Mock, call

import pytest

from codd import repair
from codd.dag import DAG, Node
from codd.deployment.providers import ai_command
from codd.greenfield import pipeline, test_rederivation
from codd.repair import verify_runner
from codd.repair.verify_runner import VerificationFailure, VerificationResult


_RUNTIME = "verification_test_runtime"
_NODE = "verification:file:example"


def _runtime_failure(node=_NODE, command="check example", **details):
    return VerificationFailure(
        _RUNTIME, _RUNTIME, "file check failed",
        {"node_id": node, "command": command, **details},
    )


def _suite_failure():
    return VerificationFailure("test_command", "test_command", "suite failed")


def _passing_verify(node=_NODE):
    return VerificationResult(
        True, tests_executed=True, test_command="check suite",
        runtime_results=[{"node_id": node, "command": "check example", "passed": True}] if node else [],
    )


@pytest.fixture
def project(tmp_path):
    codd_dir = tmp_path / "codd"
    codd_dir.mkdir()
    (codd_dir / "codd.yaml").write_text("project: {type: generic}\n", encoding="utf-8")
    return tmp_path


@pytest.fixture
def fakes(monkeypatch):
    verify = Mock()
    confirm = Mock(return_value=True)
    repair_run = Mock(return_value=SimpleNamespace(status="REPAIR_SUCCESS", attempts=[object()]))
    monkeypatch.setattr(verify_runner, "run_standalone_verify", verify)
    # The same behavior assertions run against main, where confirmation is absent.
    monkeypatch.setattr(verify_runner, "rerun_verification_tests", confirm, raising=False)
    monkeypatch.setattr(repair, "RepairLoop", Mock(return_value=SimpleNamespace(run=repair_run)))
    monkeypatch.setattr(ai_command, "SubprocessAiCommand", Mock())
    return SimpleNamespace(verify=verify, confirm=confirm, repair=repair_run, echo=Mock())


def _run_stage(project, fakes):
    return pipeline._default_verify_runner(
        project, ai_command=None, max_repair_attempts=3, echo=fakes.echo,
    )


def _repair_seeds(fakes):
    return [invocation.kwargs["initial_verify_result"] for invocation in fakes.repair.call_args_list]


def test_verify_y1_flaky_node_restarts_and_is_recorded(project, fakes, monkeypatch):
    red = VerificationResult(False, failures=[_runtime_failure()])
    fakes.verify.side_effect = [red, _passing_verify()]
    autopilot = pipeline.GreenfieldPipeline(echo=fakes.echo)
    for gate in ("_ensure_test_runner", "_enforce_import_coherence", "_ensure_lock_freshness", "_provision_env"):
        monkeypatch.setattr(autopilot, gate, Mock())
    record = {}

    autopilot._stage_verify(project, record, {"coverage_gate": False})

    fakes.repair.assert_not_called()
    fakes.confirm.assert_called_once_with(project, red.failures)
    assert fakes.verify.call_args_list == [call(project), call(project)]
    assert record["detail"].startswith("verification passed")
    message = f"flaky verification: {_NODE} failed initially but passed on rerun"
    assert red.passed is False
    assert red.warnings == record["verification_warnings"] == [message]
    fakes.echo.assert_any_call(f"[greenfield] {message}; restarting full verification")


@pytest.mark.parametrize("case", ["persistent", "mixed", "environment", "no-command"])
def test_verify_y2_ineligible_or_persistent_failure_goes_to_repair(project, fakes, case):
    failures = {
        "persistent": [_runtime_failure()],
        "mixed": [_runtime_failure(), _suite_failure()],
        "environment": [_runtime_failure(failure_class="environment_build_error")],
        "no-command": [_runtime_failure(command=None)],
    }[case]
    red = VerificationResult(False, failures=failures)
    fakes.verify.side_effect = [red, _passing_verify()]
    fakes.confirm.return_value = False

    assert _run_stage(project, fakes).startswith("verification passed after automatic repair")
    assert _repair_seeds(fakes) == [red]
    assert _repair_seeds(fakes)[0] is red
    assert red.warnings == []
    if case == "persistent":
        fakes.confirm.assert_called_once_with(project, failures)
    else:
        fakes.confirm.assert_not_called()


def test_verify_y3_restarts_twice_then_passes_last_failure_to_repair(project, fakes):
    failures = [VerificationResult(False, failures=[_runtime_failure(f"file:{i}")]) for i in range(3)]
    fakes.verify.side_effect = [*failures, _passing_verify()]

    assert _run_stage(project, fakes).startswith("verification passed after automatic repair")
    assert fakes.verify.call_args_list == [call(project)] * 4
    assert fakes.confirm.call_args_list == [call(project, result.failures) for result in failures[:2]]
    assert _repair_seeds(fakes) == [failures[2]]
    assert _repair_seeds(fakes)[0] is failures[2]
    assert not failures[2].warnings


def test_verify_y4_second_post_repair_failure_keeps_original_stage_error(project, fakes):
    initial = VerificationResult(False, failures=[_suite_failure()])
    after_first = VerificationResult(False, failures=[_runtime_failure("file:first")])
    after_second = VerificationResult(False, failures=[_runtime_failure("file:second")])
    fakes.verify.side_effect = [initial, after_first, after_second]
    fakes.confirm.return_value = False

    with pytest.raises(pipeline.StageError) as error:
        _run_stage(project, fakes)

    assert str(error.value) == "automatic repair reported success but a fresh verification failed (1 failure(s))"
    assert _repair_seeds(fakes) == [initial, after_first]
    assert _repair_seeds(fakes)[1] is after_first
    assert fakes.verify.call_args_list == [call(project)] * 3
    assert fakes.confirm.call_args_list == [call(project, result.failures) for result in (after_first, after_second)]


def test_verify_y5_confirmation_is_followed_by_full_verify_even_if_it_fails(project, fakes):
    first = VerificationResult(False, failures=[_runtime_failure()])
    restarted = VerificationResult(False, failures=[_suite_failure()])
    fakes.verify.side_effect = [first, restarted]
    fakes.repair.return_value = SimpleNamespace(status="REPAIR_FAILED", history_session_dir="fake-history")

    with pytest.raises(pipeline.StageError, match="automatic repair ended with REPAIR_FAILED"):
        _run_stage(project, fakes)

    fakes.confirm.assert_called_once_with(project, first.failures)
    assert fakes.verify.call_args_list == [call(project), call(project)]
    assert _repair_seeds(fakes) == [restarted]


@pytest.mark.parametrize("trigger", ["T1", "T2"])
def test_verify_rederivation_uses_remaining_stage_restarts(project, fakes, monkeypatch, trigger):
    first = VerificationResult(False, failures=[_runtime_failure("file:before-repair")])
    suite_red = VerificationResult(False, failures=[_suite_failure()])
    rederived = VerificationResult(False, failures=[_runtime_failure("file:rederived")])
    final = VerificationResult(False, failures=[_runtime_failure("file:final")])
    fakes.verify.side_effect = [first, suite_red, rederived, _passing_verify("file:rederived"), final]
    blocked = ["tests/test_example.py"]
    fakes.repair.return_value = SimpleNamespace(
        status="REPAIR_FAILED", history_session_dir="fake-history",
        blocked_test_paths=blocked if trigger == "T1" else [],
        test_defect_claim=[{"file": blocked[0]}] if trigger == "T2" else [],
    )
    monkeypatch.setattr(pipeline, "_default_task_lister", Mock(return_value=[]))

    def rederive(root, *, verify, **kwargs):
        assert root == project
        assert kwargs["trigger"] == trigger
        assert verify().passed
        return test_rederivation.RederivationOutcome(test_rederivation.STATUS_GREEN)

    monkeypatch.setattr(test_rederivation, "run_test_rederivation", rederive)

    with pytest.raises(pipeline.StageError, match="test re-derivation reported green but a fresh verification failed"):
        _run_stage(project, fakes)

    assert _repair_seeds(fakes) == [suite_red]
    assert fakes.verify.call_args_list == [call(project)] * 5
    assert fakes.confirm.call_args_list == [call(project, result.failures) for result in (first, rederived)]


def test_verify_confirmation_replays_each_command_with_same_spawn_settings(project, monkeypatch):
    first_ref, second_ref = "fake-first", "fake-second"
    (project / "codd" / "codd.yaml").write_text(
        "verify: {verification_timeout: {per_node_seconds: 9}}\n"
        f"verification: {{templates: {{{first_ref}: {{timeout: 20}}, {second_ref}: {{timeout: 2}}}}}}\n",
        encoding="utf-8",
    )
    bin_dir = project / "provisioned-bin"
    bin_dir.mkdir()
    state = project / verify_runner._EXEC_ENV_STATE_RELPATH
    state.parent.mkdir(parents=True, exist_ok=True)
    state.write_text(json.dumps({"path_prepend_dirs": [str(bin_dir)]}), encoding="utf-8")
    monkeypatch.setenv("CODD_VERIFICATION_TIMEOUT_PER_NODE_SECONDS", "4")
    monkeypatch.setenv("PATH", "/fake/ambient-bin")
    spawns = []

    class FakeTemplate:
        def __init__(self, config):
            self.config = config

        def generate_test_command(self, runtime_state, test_kind):
            return f"check {runtime_state.identifier}"

        def execute(self, command, *, cwd, env):
            spawns.append((command, cwd, env["PATH"], self.config["timeout"]))
            return SimpleNamespace(passed=len(spawns) == 4, output="check failed")

    dag = DAG()
    for template_ref in (first_ref, second_ref):
        monkeypatch.setitem(verify_runner.VERIFICATION_TEMPLATES, template_ref, FakeTemplate)
        dag.add_node(Node(template_ref, "verification_test", attributes={"template_ref": template_ref}))
    runner = verify_runner.VerifyRunner(project, None)
    initial = runner._run_verification_tests(dag, runner._load_settings())
    failures = [runner._failure_from_runtime_result(node) for node in initial]

    assert verify_runner.rerun_verification_tests(project, failures) is False
    assert spawns[:2] == spawns[2:] == [
        (f"check {first_ref}", project, f"{bin_dir}:/fake/ambient-bin", 4),
        (f"check {second_ref}", project, f"{bin_dir}:/fake/ambient-bin", 2),
    ]


@pytest.mark.parametrize("rerun", [[], [{"node_id": _NODE, "command": "check example", "passed": None, "skipped": True}]],
                         ids=["absent", "skipped"])
def test_restart_that_omits_the_flaky_check_goes_to_repair(project, fakes, rerun):
    red = VerificationResult(False, failures=[_runtime_failure()])
    omitted = VerificationResult(True, tests_executed=True, test_command="check suite", runtime_results=rerun)
    fakes.verify.side_effect = [red, omitted, _passing_verify()]

    assert _run_stage(project, fakes).startswith("verification passed after automatic repair")
    assert _repair_seeds(fakes) == [red]
