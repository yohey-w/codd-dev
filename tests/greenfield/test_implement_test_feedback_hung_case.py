"""A test that never finishes returns to its owner like a failing test."""

import time

import pytest

from .test_full_failure_evidence import _feedback_runner, _pytest_command, measurements  # noqa: F401


HUNG = "tests/test_subject.py"
SUBJECT = '''\
import time

import pytest

def test_before():
    pass

def test_failing():
    assert 1 == 2

@pytest.fixture
def stuck():
    time.sleep(10**6)

def test_stuck_setup(stuck):
    pass

def test_hangs():
    time.sleep(10**6)

def test_after():
    pass
'''


@pytest.fixture
def project(tmp_path, measurements, monkeypatch):  # noqa: F811
    (tmp_path / "tests").mkdir()
    (tmp_path / HUNG).write_text(SUBJECT, encoding="utf-8")
    monkeypatch.setenv("CODD_VERIFICATION_TIMEOUT_PER_NODE_SECONDS", "2")
    return tmp_path


def test_hung_cases_are_failed_and_the_suite_continues(project):
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    assert runner.case_timeout == 2
    started = time.monotonic()
    suite = runner.run_tests(record, "suite")
    assert time.monotonic() - started < 60
    assert suite.unavailable is None and not suite.timed_out
    assert suite.cases == {
        f"{HUNG}::test_before": "passed",
        f"{HUNG}::test_failing": "failed",
        f"{HUNG}::test_stuck_setup": "failed",
        f"{HUNG}::test_hangs": "failed",
        f"{HUNG}::test_after": "passed",
    }
    stopped = {f["case"]: f for f in suite.failures if "did not finish within 2s" in f["detail"]}
    assert stopped.keys() == {f"{HUNG}::test_stuck_setup", f"{HUNG}::test_hangs"}
    assert stopped[f"{HUNG}::test_stuck_setup"]["phase"] == "setup"
    assert stopped[f"{HUNG}::test_hangs"]["phase"] == "call"
    assert all(f["origin"] == f["file"] == HUNG for f in stopped.values())
    assert record["runs"][0]["stopped_cases"] == suite.stopped == list(stopped)
    assert record["runs"][0]["failures_and_errors"] == 3


def test_hung_case_reproduces_in_isolation_for_its_owner(project):
    runner, record, task = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    record.update(screened={}, isolated=0)
    suite = runner.run_tests(record, "suite")
    hung = [f for f in suite.failures if f["case"] == f"{HUNG}::test_hangs"]
    assert runner.owner(hung[0]) == task.task_id
    reproduced, problem = runner.screen(record, task.task_id, suite, hung, set())
    assert problem is None
    assert [(f["case"], f["phase"]) for f in reproduced] == [(f"{HUNG}::test_hangs", "call")]
    assert record["isolated_seconds"] < 30


def test_without_a_case_limit_the_timeout_names_the_running_case(project, monkeypatch):
    monkeypatch.delenv("CODD_VERIFICATION_TIMEOUT_PER_NODE_SECONDS")
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=4)
    assert runner.case_timeout is None
    suite = runner.run_tests(record, "suite")
    assert suite.timed_out
    assert suite.unavailable == f"test command exceeded 4s while running {HUNG}::test_stuck_setup"
    assert not suite.cases.get(f"{HUNG}::test_stuck_setup")
