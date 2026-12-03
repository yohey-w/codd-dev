"""Selected pytest outcomes and test-written files through greenfield feedback."""

import json
import os
import shlex
import subprocess
import sys
from dataclasses import replace

import pytest

from codd import ai_invoke
from codd.greenfield import implement_test_feedback as engine

from .test_full_failure_evidence import _feedback_runner, _pytest_command
from .test_implement_test_feedback import APP, FIXED, TEST_FILE, TESTS, feedback, project_factory


CASE = f"{TEST_FILE}::test_subject"
EVIDENCE = "artifacts/evidence.json"
NOTE = "session reported failure without a failing case; judged by the selected case"
RELEASE_CHECK = """\
from pathlib import Path

import pytest


def pytest_configure(config):
    root = Path(__file__).parent
    full = any(
        "::" not in arg and (config.invocation_params.dir / arg).resolve() in {root, root / "tests"}
        for arg in config.args
    )
    config.pluginmanager.register(ReleaseCheck(full))


class ReleaseCheck:
    def __init__(self, full):
        self.full = full
        self.incomplete = False

    def pytest_deselected(self, items):
        self.incomplete |= bool(items)

    def pytest_collection_finish(self, session):
        # Also detect a narrowed collection when the runner never collects the other case.
        self.incomplete |= len(session.items) < 2

    def pytest_sessionfinish(self, session, exitstatus):
        if self.full and self.incomplete and exitstatus == pytest.ExitCode.OK:
            session.exitstatus = pytest.ExitCode.TESTS_FAILED
"""


def _write(root, path, content):
    destination = root / path
    destination.parent.mkdir(parents=True, exist_ok=True)
    destination.write_text(content, encoding="utf-8")


@pytest.mark.parametrize("recipient", ["test", "body"])
def test_y1_selected_case_accepts_test_and_body_fixes(project_factory, recipient):
    options = {}
    if recipient == "body":
        tests = "from stub_app import subject\n\n" + TESTS.replace("[7][1]", "subject.value()")
        claim = {"case": CASE, "path": APP, "reason": "value returns the wrong result"}
        options = {
            "initial": {"case": {TEST_FILE: tests}, "application": {APP: "def value():\n    return 8\n"}},
            "owned": {"case": (TEST_FILE,), "application": (APP,)},
            "fixes": {
                "case": {"direct": {f"{engine.STATE_DIRECTORY}/claims/1-1.json": json.dumps(claim)}},
                "application": {"files": {APP: "def value():\n    return 7\n"}},
            },
        }
    pipeline, root, _, messages = project_factory(enabled=True, command=_pytest_command("."), **options)
    _write(root, "conftest.py", RELEASE_CHECK)
    if recipient == "body":
        lister = pipeline.task_lister
        pipeline.task_lister = lambda project: [
            replace(task, dependencies=("application",)) if task.task_id == "case" else task
            for task in lister(project)
        ]

    result = pipeline.run(root)

    [record] = feedback(root)["rounds"]
    assert [(a["recipient"], a["decision"]) for a in record["attempts"]] == (
        [("test", "accepted")] if recipient == "test" else [("test", "declined"), ("body", "accepted")]
    ), record["attempts"]
    [isolated] = [run for run in record["runs"] if run["purpose"] == "candidate isolate"]
    assert isolated["case"] == CASE and isolated["note"] == NOTE
    assert any(f"candidate isolate: 0 failure(s)/error(s) · {NOTE}" in line for line in messages)
    assert result.status == "success", result.error


def test_y2_suite_failure_can_pass_in_isolation(project_factory):
    order_dependency = "8 if len(request.session.items) > 1 else 7"
    tests = TESTS.replace("test_subject():", "test_subject(request):").replace(
        "[7][1]", order_dependency,
    )
    fixed = tests.replace(order_dependency, "7")
    pipeline, root, _, messages = project_factory(
        enabled=True, command=_pytest_command("."), initial={"case": {TEST_FILE: tests}},
        fixes={"case": {"files": {TEST_FILE: fixed}}},
    )
    _write(root, "conftest.py", RELEASE_CHECK)

    result = pipeline.run(root)

    [record] = feedback(root)["rounds"]
    assert record["passed_in_isolation"] == 1, record.get("skipped")
    assert record["passed_cases"] == [CASE]
    [observation] = record["unstable_observations"]
    assert observation["case"] == CASE
    assert any(f"{CASE} passed in isolation" in line for line in messages)
    assert result.status == "success", result.error


@pytest.mark.parametrize(
    ("scenario", "exitcode", "reason"),
    [
        ("failed", 1, None),
        ("no report", 1, "did not produce a case-level report"),
        ("passed", 2, "could not complete (exit 2)"),
        ("passed", 3, "could not complete (exit 3)"),
        ("passed", 4, "could not complete (exit 4)"),
        ("child interrupted", 1, "could not complete (exit 2)"),
        ("missing", 0, engine._MISSING_SELECTED_CASE),
        ("missing", 1, "could not complete (exit 1)"),
        ("extra case", 1, "could not complete (exit 1)"),
        ("collection error", 1, None),
        ("environment error", 1, "environment denied access"),
        ("unreported launch", 1, "could not complete (exit 1)"),
        ("probe import error", 1, "could not load the feedback probe"),
    ],
)
def test_y3_selected_case_preserves_failure_and_unavailable_results(tmp_path, scenario, exitcode, reason):
    report = dict(cases={CASE: "passed"}, failures=[], collection_errors={}, environment=[], exitstatus=0)
    if scenario == "failed":
        report["cases"][CASE] = "failed"
        report["failures"] = [{
            "case": CASE, "file": TEST_FILE, "origin": TEST_FILE, "phase": "call", "detail": "assertion failed",
        }]
        report["exitstatus"] = 1
    elif scenario == "missing":
        report["cases"].clear()
    elif scenario == "extra case":
        report["cases"][f"{TEST_FILE}::test_passing"] = "passed"
    elif scenario == "collection error":
        report["collection_errors"]["checks/test_broken.py"] = "collection failed"
    elif scenario == "environment error":
        report["environment"].append("environment denied access")
    elif scenario == "child interrupted":
        report["exitstatus"] = 2
    script = (
        "import os\nfrom pathlib import Path\n"
        "scratch = Path(os.environ['CODD_TEST_FEEDBACK_REPORT'])\n"
    )
    if scenario != "no report":
        script += f"(scratch / 'report-fake.json').write_text({json.dumps(report)!r})\n"
    if scenario == "unreported launch":
        script += "(scratch / 'unreported-fake').touch()\n"
    if scenario == "probe import error":
        script += """print('Error importing plugin "_pytest_feedback_probe"')\n"""
    script += f"raise SystemExit({exitcode})\n"
    command = shlex.join((sys.executable, "-c", script))
    runner, record, _ = _feedback_runner(tmp_path, command, TEST_FILE, [])

    result = runner.run_tests(record, "isolate", CASE)

    if reason is None:
        assert result.unavailable is None
    else:
        assert reason in result.unavailable
    assert result.cases == ({} if scenario == "no report" else report["cases"])
    assert result.failures == report["failures"]
    assert result.collection_errors == report["collection_errors"]
    assert "note" not in record["runs"][0]


def test_y4_full_suite_exit_one_without_failing_cases_stays_unavailable(tmp_path):
    _write(tmp_path, TEST_FILE, "def test_subject():\n    assert True\n")
    _write(tmp_path, "conftest.py", RELEASE_CHECK)
    runner, record, _ = _feedback_runner(tmp_path, _pytest_command(), TEST_FILE, [])

    result = runner.run_tests(record, "suite")

    assert result.cases == {CASE: "passed"}
    assert not result.failures
    assert "could not complete (exit 1)" in result.unavailable
    assert "note" not in record["runs"][0]


def _file_writer(pipeline, root, monkeypatch):
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
    rerun = pipeline._reimplement_tasks

    def with_capture(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(ai_invoke, "is_file_writing_agent", lambda argv: argv[0] == sys.executable)
            return rerun(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_reimplement_tasks", with_capture)


def _runtime_project(project_factory, product, fixes):
    producer = "checks/test_writer.py"
    tests = f"""\
from pathlib import Path

def test_write_evidence():
    product = Path({product!r})
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_text('written by tests', encoding='utf-8')
    assert product.is_file()
"""
    return project_factory(
        enabled=True, initial={"case": {TEST_FILE: TESTS}, "writer": {producer: tests}},
        owned={"case": (TEST_FILE,), "writer": (producer, product)}, fixes={"case": fixes},
    )


@pytest.mark.parametrize("capture", ["file-writing", "text"])
@pytest.mark.parametrize("existed", [True, False])
def test_y5_keeps_fix_and_rolls_back_observed_runtime_write(project_factory, monkeypatch, capture, existed):
    paths = {EVIDENCE: "written during the owner's turn"}
    marked_fix = "# codd: covers vb=VB-observe\n" + FIXED
    fixes = {"direct": {**paths, TEST_FILE: marked_fix}} if capture == "file-writing" else {
        "direct": paths, "files": {TEST_FILE: FIXED},
    }
    pipeline, root, _, messages = _runtime_project(project_factory, EVIDENCE, fixes)
    if existed:
        _write(root, EVIDENCE, '{"baseline": true}')
    else:
        # The fixture pre-creates declared output parents.
        (root / EVIDENCE).parent.rmdir()
    if capture == "file-writing":
        _file_writer(pipeline, root, monkeypatch)
    verify, observed = pipeline.verify_runner, []

    def record_before_verify(project_root, **kwargs):
        path = project_root / EVIDENCE
        observed.append((path.parent.exists(), path.read_text() if path.exists() else None))
        return verify(project_root, **kwargs)

    pipeline.verify_runner = record_before_verify

    result = pipeline.run(root)

    state = feedback(root)
    [record] = state["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "accepted", attempt["reason"]
    assert state["test_runtime_paths"] == [EVIDENCE]
    assert attempt["restored_test_runtime_paths"] == [EVIDENCE]
    assert attempt["restored_test_runtime_count"] == 1
    assert any(f'restored 1 test runtime file(s): ["{EVIDENCE}"]' in line for line in messages)
    assert observed == [(existed, '{"baseline": true}' if existed else None)]
    assert result.status == "success", result.error


@pytest.mark.parametrize("capture", ["file-writing", "text"])
def test_y6_rejects_unobserved_outside_writes(project_factory, monkeypatch, capture):
    outside = "outside.json"
    paths = {outside: "unexpected"}
    fixes = {"direct": {**paths, TEST_FILE: FIXED}} if capture == "file-writing" else {
        "direct": paths, "files": {TEST_FILE: FIXED},
    }
    pipeline, root, _, _ = project_factory(enabled=True, fixes={"case": fixes})
    if capture == "file-writing":
        _file_writer(pipeline, root, monkeypatch)

    pipeline.run(root)

    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "rejected"
    assert "write outside declared outputs:" in attempt["reason"] and outside in attempt["reason"]
    assert not (root / outside).exists()


@pytest.mark.parametrize("product", ["src/generated.json", "checks/generated.json", "artifacts/generated.py"])
def test_y7_test_written_code_paths_stay_guarded(project_factory, monkeypatch, product):
    pipeline, root, _, _ = _runtime_project(
        project_factory, product, {"direct": {TEST_FILE: FIXED, product: "outside the owner's scope"}},
    )
    _file_writer(pipeline, root, monkeypatch)

    pipeline.run(root)

    state = feedback(root)
    [record] = state["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "rejected"
    assert "write outside declared outputs:" in attempt["reason"] and product in attempt["reason"]
    assert product not in state.get("test_runtime_paths", ())
    assert "restored_test_runtime_paths" not in attempt


def test_replay_learns_runtime_products_without_using_passing_evidence(tmp_path):
    _write(tmp_path, "conftest.py", RELEASE_CHECK)
    _write(tmp_path, TEST_FILE, f"""\
from pathlib import Path

def test_subject():
    Path({EVIDENCE!r}).write_text('replay')
    assert True

def test_passing():
    assert True
""")
    (tmp_path / EVIDENCE).parent.mkdir()
    runner, record, _ = _feedback_runner(tmp_path, _pytest_command(), TEST_FILE, [])
    messages = []
    runner.pipeline.echo = messages.append

    assert runner.replay_failure_details(record, [{"case": CASE, "detail": "Use -v to get more diff"}]) == []
    assert runner.state["test_runtime_paths"] == [EVIDENCE]
    assert not (tmp_path / EVIDENCE).exists()
    assert messages == [f"[implement test feedback] evidence replay [{CASE}]: {NOTE}"]
