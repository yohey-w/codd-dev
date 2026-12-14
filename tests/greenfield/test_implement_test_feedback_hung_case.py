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
    (project / HUNG).write_text("import time\n\ndef test_hangs():\n    time.sleep(10**6)\n", encoding="utf-8")
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=10)
    assert runner.case_timeout is None
    suite = runner.run_tests(record, "suite")
    assert suite.timed_out
    assert suite.unavailable == f"test command exceeded 10s while running {HUNG}::test_hangs"
    assert not suite.cases


def test_compound_command_reaches_the_cases_after_a_hung_case(project):
    later = "tests/test_later.py"
    # The hung case is the last of the first launch, which then has nothing left to run.
    (project / HUNG).write_text("import time\n\ndef test_before():\n    pass\n\n"
                                "def test_hangs():\n    time.sleep(10**6)\n", encoding="utf-8")
    (project / later).write_text("def test_later_passes():\n    pass\n\ndef test_later_fails():\n    assert 0\n",
                                 encoding="utf-8")
    command = f"{_pytest_command(HUNG)} && {_pytest_command(later)}"
    runner, record, _ = _feedback_runner(project, command, HUNG, [], timeout=120)
    suite = runner.run_tests(record, "suite")
    assert suite.unavailable is None
    assert suite.cases[f"{later}::test_later_passes"] == "passed"
    assert suite.cases[f"{later}::test_later_fails"] == "failed"
    assert suite.cases[f"{HUNG}::test_before"] == "passed"
    assert suite.stopped == [f"{HUNG}::test_hangs"]
    assert {f["case"] for f in suite.failures} == {f"{HUNG}::test_hangs", f"{later}::test_later_fails"}


def test_next_launch_starts_from_the_run_artifacts(project):
    # Teardown never runs for a stopped launch. Its leftovers must not fail the next one.
    (project / "tests" / "conftest.py").write_text(
        "import shutil\nfrom pathlib import Path\n\nimport pytest\n\n"
        "@pytest.fixture(scope='session', autouse=True)\ndef work():\n"
        "    path = Path(__file__).parent.parent / 'work'\n    path.mkdir()\n"
        "    yield path\n    shutil.rmtree(path)\n",
        encoding="utf-8",
    )
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    suite = runner.run_tests(record, "suite")
    assert suite.unavailable is None
    assert suite.cases[f"{HUNG}::test_after"] == "passed"
    assert {f["case"] for f in suite.failures} == {
        f"{HUNG}::test_failing", f"{HUNG}::test_stuck_setup", f"{HUNG}::test_hangs",
    }
    assert not (project / "work").exists()


def test_slow_shared_setup_is_a_suite_problem(project):
    # The test's own fixture requests the slow session fixture: the innermost
    # fixture being built when the case is stopped is the shared one.
    (project / "tests" / "conftest.py").write_text(
        "import time\n\nimport pytest\n\n"
        "@pytest.fixture(scope='session')\ndef slow():\n    time.sleep(5)\n\n"
        "@pytest.fixture(autouse=True)\ndef per_test(slow):\n    pass\n",
        encoding="utf-8",
    )
    (project / HUNG).write_text("def test_one():\n    pass\n\ndef test_two():\n    pass\n\n"
                                "def test_three():\n    pass\n", encoding="utf-8")
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    started = time.monotonic()
    suite = runner.run_tests(record, "suite")
    assert time.monotonic() - started < 30
    assert suite.unavailable == (
        "shared test setup did not finish within the per-case limit of 2s "
        f"(stopped during setup of {HUNG}::test_one, then of {HUNG}::test_two)"
    )
    # Neither case hung on its own: none is reported, and none passed.
    assert suite.cases == {} and suite.failures == [] and suite.stopped == []


def test_hung_function_fixture_shared_by_cases_fails_each_case(project):
    (project / "tests" / "conftest.py").write_text(
        "import time\n\nimport pytest\n\n"
        "@pytest.fixture(scope='session')\ndef base():\n    return 1\n\n"
        "@pytest.fixture\ndef stuck(base):\n    time.sleep(10**6)\n",
        encoding="utf-8",
    )
    (project / HUNG).write_text(
        "def test_0():\n    pass\n\ndef test_a(stuck):\n    pass\n\ndef test_b(stuck):\n    pass\n\n"
        "def test_c():\n    pass\n\ndef test_d():\n    assert 0\n",
        encoding="utf-8",
    )
    runner, record, _ = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    suite = runner.run_tests(record, "suite")
    assert suite.unavailable is None
    assert suite.cases == {
        f"{HUNG}::test_0": "passed", f"{HUNG}::test_a": "failed", f"{HUNG}::test_b": "failed",
        f"{HUNG}::test_c": "passed", f"{HUNG}::test_d": "failed",
    }
    assert suite.stopped == [f"{HUNG}::test_a", f"{HUNG}::test_b"]
    assert [(f["case"], f["phase"]) for f in suite.failures if "did not finish" in f["detail"]] == [
        (f"{HUNG}::test_a", "setup"), (f"{HUNG}::test_b", "setup"),
    ]


def test_own_hung_fixture_on_the_first_case_still_returns_to_its_owner(project):
    (project / HUNG).write_text(
        "import time\n\nimport pytest\n\n@pytest.fixture\ndef stuck():\n    time.sleep(10**6)\n\n"
        "def test_stuck_setup(stuck):\n    pass\n\ndef test_after():\n    pass\n",
        encoding="utf-8",
    )
    runner, record, task = _feedback_runner(project, _pytest_command(), HUNG, [], timeout=120)
    suite = runner.run_tests(record, "suite")
    assert suite.unavailable is None
    assert suite.cases == {f"{HUNG}::test_stuck_setup": "failed", f"{HUNG}::test_after": "passed"}
    [failure] = suite.failures
    assert failure["phase"] == "setup" and runner.owner(failure) == task.task_id
