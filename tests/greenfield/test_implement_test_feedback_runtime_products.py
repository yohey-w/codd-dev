"""Selected pytest outcomes and test-written files through greenfield feedback."""

import json
import os
import shlex
import subprocess
import sys
import venv
from dataclasses import replace
from pathlib import Path

import pytest
import yaml

from codd import ai_invoke
from codd.greenfield import implement_test_feedback as engine

from .test_full_failure_evidence import _feedback_runner, _pytest_command
from .test_implement_test_feedback import APP, FIXED, TEST_FILE, TESTS, feedback, project_factory


CASE = f"{TEST_FILE}::test_subject"
EVIDENCE = "artifacts/evidence.json"
RELEASE_CHECK = """\
from pathlib import Path

import pytest


@pytest.hookimpl(tryfirst=True)
def pytest_configure(config):
    full = any(
        "::" not in arg and (config.invocation_params.dir / arg).resolve()
        in {config.rootpath, Path(__file__).parent}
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
    selection = "." if recipient == "test" else str(Path(TEST_FILE).parent)
    pipeline, root, _, messages = project_factory(enabled=True, command=_pytest_command(selection), **options)
    conftest = "conftest.py" if recipient == "test" else Path(TEST_FILE).with_name("conftest.py")
    _write(root, conftest, RELEASE_CHECK)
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
    assert isolated["case"] == CASE and isolated["executed_cases"] == 1
    assert "unavailable" not in isolated
    assert "[implement test feedback] candidate isolate: 0 failure(s)/error(s)" in messages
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


def test_y4_full_suite_exit_one_without_failing_cases_stays_unavailable(tmp_path):
    _write(tmp_path, TEST_FILE, "def test_subject():\n    assert True\n")
    _write(tmp_path, "conftest.py", RELEASE_CHECK)
    runner, record, _ = _feedback_runner(tmp_path, _pytest_command(), TEST_FILE, [])

    result = runner.run_tests(record, "suite")

    assert result.cases == {CASE: "passed"}
    assert not result.failures
    assert "could not complete (exit 1)" in result.unavailable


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


def _runtime_project(project_factory, product, fixes, *, content="written by tests"):
    producer = "checks/test_writer.py"
    tests = f"""\
from pathlib import Path

def test_write_evidence():
    product = Path({product!r})
    product.parent.mkdir(parents=True, exist_ok=True)
    product.write_text({content!r}, encoding='utf-8')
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


def test_y9_selected_case_session_check_can_reject_candidate(project_factory):
    original = TESTS.replace("    assert actual == 7", "    print('assertion executed')\n    assert actual == 7")
    original += "\ndef test_unfixed_other():\n    assert False\n"
    fixed = original.replace("actual = [7][1]", "actual = 7").replace(
        "    print('assertion executed')\n    assert actual == 7",
        "    if actual > 7:\n        print('assertion executed')\n        assert actual == 7",
    )
    pipeline, root, _, _ = project_factory(
        enabled=True, initial={"case": {TEST_FILE: original}}, fixes={"case": {"files": {TEST_FILE: fixed}}},
    )
    _write(root, "conftest.py", """\
import pytest

missing_assertion = False


def pytest_runtest_logreport(report):
    global missing_assertion
    if report.nodeid.endswith('::test_subject') and report.when == 'call' and report.passed:
        missing_assertion = 'assertion executed' not in report.capstdout


def pytest_sessionfinish(session, exitstatus):
    if missing_assertion and exitstatus == pytest.ExitCode.OK:
        print('test_subject had no executed assertion')
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
""")

    pipeline.run(root)

    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "rejected"
    assert attempt["reason"] == f"candidate could not verify {CASE}"
    [isolated] = [run for run in record["runs"] if run["purpose"] == "candidate isolate"]
    assert isolated["failures_and_errors"] == 0
    assert "could not complete (exit 1)" in isolated["unavailable"]
    assert "test_subject had no executed assertion" in isolated["unavailable"]


@pytest.mark.parametrize("tail", ["pytest-without-probe", "false"])
def test_y10_failed_compound_tail_stays_unavailable(tmp_path, tail):
    _write(tmp_path, TEST_FILE, """\
import os


def test_subject():
    assert 'SECOND_LAUNCH' not in os.environ
""")
    suffix = (
        "env -u PYTEST_PLUGINS SECOND_LAUNCH=1 " + _pytest_command(CASE)
        if tail == "pytest-without-probe" else "false"
    )
    command = f"{_pytest_command(TEST_FILE)} && {suffix}"
    runner, record, _ = _feedback_runner(tmp_path, command, TEST_FILE, [])

    result = runner.run_tests(record, "isolate", CASE)

    assert result.cases == {CASE: "passed"}
    assert result.failures == []
    assert "could not complete (exit 1)" in result.unavailable
    if tail == "pytest-without-probe":
        assert "1 failed" in result.output


def test_y11_default_source_layout_keeps_non_python_files_guarded(project_factory, monkeypatch):
    product = "src/stub_app/template.html"
    pipeline, root, _, _ = _runtime_project(
        project_factory, product, {"direct": {TEST_FILE: FIXED, product: "outside the owner's scope"}},
    )
    config = root / "codd/codd.yaml"
    data = yaml.safe_load(config.read_text(encoding="utf-8"))
    data["scan"]["source_dirs"] = []
    _write(root, config.relative_to(root), yaml.safe_dump(data))
    assert pipeline._resolve_layout_profile(root).source_root == "src"
    _file_writer(pipeline, root, monkeypatch)

    pipeline.run(root)

    state = feedback(root)
    [record] = state["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "rejected", attempt["reason"]
    assert "write outside declared outputs:" in attempt["reason"] and product in attempt["reason"]
    assert product not in state.get("test_runtime_paths", ())
    assert "restored_test_runtime_paths" not in attempt


def test_y12_runtime_path_survives_interruption_before_restore(project_factory, monkeypatch):
    pipeline, root, _, _ = project_factory(
        enabled=True, owned={"case": (TEST_FILE,), "writer": (EVIDENCE,)},
        fixes={"case": {"direct": {EVIDENCE: "owner side effect"}, "files": {TEST_FILE: FIXED}}},
    )
    flag = root.parent / "wrote_evidence_once"
    _write(root, "conftest.py", f"""\
from pathlib import Path


def pytest_sessionfinish(session, exitstatus):
    flag = Path({str(flag)!r})
    if not flag.exists():
        Path({EVIDENCE!r}).write_text('first run only')
        flag.touch()
""")
    restore = engine._Snapshot.restore

    def interrupt_before_restore(snapshot, target, **kwargs):
        if flag.exists() and (root / EVIDENCE).exists():
            raise KeyboardInterrupt
        return restore(snapshot, target, **kwargs)

    with monkeypatch.context() as patch:
        patch.setattr(engine._Snapshot, "restore", interrupt_before_restore)
        with pytest.raises(KeyboardInterrupt):
            pipeline.run(root)
    assert (root / EVIDENCE).read_text(encoding="utf-8") == "first run only"
    learned_before_restore = feedback(root).get("test_runtime_paths", [])

    result = pipeline.run(root, resume=True)

    state = feedback(root)
    [record] = state["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "accepted", attempt["reason"]
    assert learned_before_restore == state["test_runtime_paths"] == [EVIDENCE]
    assert attempt["restored_test_runtime_paths"] == [EVIDENCE]
    assert not (root / EVIDENCE).exists()
    assert result.status == "success", result.error


@pytest.mark.parametrize("hook", ["pytest_cmdline_main", "pytest_configure"])
@pytest.mark.parametrize("invocation", ["broadened", "expanded", "compound"])
def test_y13_selects_again_after_project_rewrites_args(tmp_path, hook, invocation):
    _write(tmp_path, TEST_FILE, "def test_subject():\n    assert True\n")
    _write(tmp_path, "other/test_other.py", "def test_other():\n    assert False\n")
    _write(tmp_path, "routes_plugin.py", f"""\
def pytest_addoption(parser):
    parser.addoption('--smoke', action='store_true')


def {hook}(config):
    if config.getoption('smoke'):
        config.args[:] = [{('other' if invocation == 'compound' else '.')!r}]
""")
    arg = "smoke" if invocation == "expanded" else "."
    command = _pytest_command("-p", "routes_plugin", "--smoke", arg)
    if invocation == "compound":
        command += " && " + _pytest_command(CASE)
    runner, record, _ = _feedback_runner(tmp_path, command, TEST_FILE, [])

    result = runner.run_tests(record, "isolate", CASE)

    assert result.cases == {CASE: "passed"}
    assert result.unavailable is None


ARGS_SOURCE_CHECK = """\
import pytest


def pytest_sessionfinish(session, exitstatus):
    whole_suite = session.config.args_source != pytest.Config.ArgsSource.ARGS
    if whole_suite and len(session.items) < 2 and exitstatus == pytest.ExitCode.OK:
        session.exitstatus = pytest.ExitCode.TESTS_FAILED
"""


def test_selected_case_is_an_explicit_command_line_selection(tmp_path):
    # A project may tell a whole-suite run from a selected one by where the
    # arguments came from. The narrowed run must look like a developer's selection.
    _write(tmp_path, TEST_FILE, "def test_subject():\n    assert True\n")
    _write(tmp_path, str(Path(TEST_FILE).with_name("test_other.py")), "def test_other():\n    assert True\n")
    _write(tmp_path, "conftest.py", ARGS_SOURCE_CHECK)
    runner, record, _ = _feedback_runner(tmp_path, _pytest_command(), TEST_FILE, [])

    result = runner.run_tests(record, "isolate", CASE)

    assert result.cases == {CASE: "passed"}
    assert result.unavailable is None


@pytest.mark.parametrize("alias", [".venv", ".pytest_cache"])
def test_y14_linked_excluded_directory_stays_guarded(project_factory, monkeypatch, alias):
    physical = "support_env"
    product = f"{physical}/observation.json"
    fixed = "# codd: covers vb=VB-observe\n" + FIXED
    pipeline, root, _, _ = _runtime_project(
        project_factory, f"{alias}/observation.json",
        {"direct": {TEST_FILE: fixed, product: "owner changed the environment"}},
    )
    (root / alias).rmdir()
    _write(root, product, "baseline")
    (root / alias).symlink_to(physical, target_is_directory=True)
    _file_writer(pipeline, root, monkeypatch)

    pipeline.run(root)

    state = feedback(root)
    [attempt] = state["rounds"][0]["attempts"]
    assert product not in state.get("test_runtime_paths", ())
    assert attempt["decision"] == "rejected", attempt["reason"]
    assert "write outside declared outputs:" in attempt["reason"] and product in attempt["reason"]


def test_y14_saved_path_with_linked_parent_is_not_exempt(tmp_path):
    _write(tmp_path, TEST_FILE, "def test_subject():\n    assert True\n")
    (tmp_path / "physical").mkdir()
    (tmp_path / "alias").symlink_to("physical", target_is_directory=True)
    runner, _, _ = _feedback_runner(tmp_path, _pytest_command(), TEST_FILE, [])
    # The older checkpoint may name a path that now passes through a link.
    runner.state["test_runtime_paths"] = ["alias/old.json", "artifacts/other.json"]

    assert runner.scope("case", {}).test_runtime_paths == ("artifacts/other.json",)


@pytest.mark.parametrize("limit", ["count", "bytes"])
def test_y15_oversized_runtime_set_keeps_owner_start_and_rejects_outside_write(
    project_factory, monkeypatch, limit,
):
    fixed = "# codd: covers vb=VB-observe\n" + FIXED
    product = "artifacts/evidence [1].json"
    pipeline, root, trace, _ = _runtime_project(
        project_factory, product, {"direct": {TEST_FILE: fixed, product: "owner wrote evidence"}},
    )
    _write(root, product, "baseline")
    _file_writer(pipeline, root, monkeypatch)
    if limit == "count":
        known = [product, *(f"a/{number:03d}" for number in range(1728))]
    else:
        directory = "/".join(("artifacts", *("é" * 120 for _ in range(5))))
        known = [product, *(f"{directory}/{number:02d}.json" for number in range(16))]
    prepare = engine._Feedback.prepare
    invoke = ai_invoke.invoke_file_writing_agent
    exclusions = []

    def prepare_with_saved_paths(runner, record):
        runner.state["test_runtime_paths"] = known
        return prepare(runner, record)

    def record_exclusions(*args, **kwargs):
        exclusions.append(kwargs["file_capture_exclusions"])
        return invoke(*args, **kwargs)

    monkeypatch.setattr(engine._Feedback, "prepare", prepare_with_saved_paths)
    monkeypatch.setattr(ai_invoke, "invoke_file_writing_agent", record_exclusions)

    pipeline.run(root)

    [attempt] = feedback(root)["rounds"][0]["attempts"]
    assert exclusions == [(engine.STATE_DIRECTORY,)]
    assert trace.read_text(encoding="utf-8").splitlines().count("feedback case") == 1
    assert attempt["decision"] == "rejected"
    assert "write outside declared outputs:" in attempt["reason"] and product in attempt["reason"]
    assert "restored_test_runtime_paths" not in attempt


def test_y16_venv_with_internal_links_still_restores_artifact(project_factory, monkeypatch):
    baseline = '{"baseline": true}'
    fixed = "# codd: covers vb=VB-observe\n" + FIXED
    pipeline, root, _, messages = _runtime_project(
        project_factory, EVIDENCE, {"direct": {TEST_FILE: fixed, EVIDENCE: '{"owner": true}'}},
        content='{"test": true}',
    )
    _write(root, EVIDENCE, baseline)
    _write(root, ".gitignore", ".venv/\n.codd/\n")
    venv.EnvBuilder(symlinks=True).create(root / ".venv")
    executable_link = root / ".venv/bin/python3"
    assert (root / ".venv").is_dir() and not (root / ".venv").is_symlink()
    assert executable_link.is_symlink() and executable_link.is_file()
    _file_writer(pipeline, root, monkeypatch)
    verify, before_verify = pipeline.verify_runner, []

    def record_before_verify(project_root, **kwargs):
        before_verify.append((project_root / EVIDENCE).read_text(encoding="utf-8"))
        return verify(project_root, **kwargs)

    pipeline.verify_runner = record_before_verify

    result = pipeline.run(root)

    state = feedback(root)
    [attempt] = state["rounds"][0]["attempts"]
    assert attempt["decision"] == "accepted", attempt["reason"]
    assert state["test_runtime_paths"] == [EVIDENCE]
    assert attempt["restored_test_runtime_paths"] == [EVIDENCE]
    assert before_verify == [baseline]
    assert any(f'restored 1 test runtime file(s): ["{EVIDENCE}"]' in line for line in messages)
    assert executable_link.is_symlink() and executable_link.is_file()
    assert result.status == "success", result.error


@pytest.mark.parametrize("recipient", ["test", "body"])
def test_y17_accepted_owner_fix_cannot_keep_observed_outside_writes(project_factory, monkeypatch, recipient):
    linked = "support_data/observation.json"
    ordinary = "notes/review.json"
    outside = {path: '{"owner": true}' for path in (linked, ordinary)}
    if recipient == "test":
        fixed = "# codd: covers vb=VB-observe\n" + FIXED
        pipeline, root, _, _ = project_factory(fixes={"case": {"direct": {**outside, TEST_FILE: fixed}}})
    else:
        tests = "from stub_app import subject\n\n" + TESTS.replace("[7][1]", "subject.value()")
        claim = {"case": CASE, "path": APP, "reason": "value returns the wrong result"}
        pipeline, root, _, _ = project_factory(
            initial={"application": {APP: "def value():\n    return 8\n"}, "case": {TEST_FILE: tests}},
            owned={"application": (APP,), "case": (TEST_FILE,)},
            fixes={
                "case": {"direct": {f"{engine.STATE_DIRECTORY}/claims/1-1.json": json.dumps(claim)}},
                "application": {"direct": {**outside, APP: "def value():\n    return 7\n"}},
            },
        )
        lister = pipeline.task_lister
        pipeline.task_lister = lambda project: [
            replace(task, dependencies=("application",)) if task.task_id == "case" else task
            for task in lister(project)
        ]
    for path in outside:
        _write(root, path, '{"baseline": true}')
    (root / ".venv").mkdir()
    (root / ".venv/shared").symlink_to("../support_data", target_is_directory=True)
    # During feedback, a test hook also writes these ordinary project files.
    # The write through the excluded directory is visible at its physical path.
    _write(root, "conftest.py", f"""\
import os
from pathlib import Path


def pytest_sessionfinish(session, exitstatus):
    if 'CODD_TEST_FEEDBACK_CASE' in os.environ:
        for path in ('.venv/shared/observation.json', {ordinary!r}):
            Path(path).write_text('{{"test": true}}', encoding='utf-8')
""")
    _file_writer(pipeline, root, monkeypatch)

    result = pipeline.run(root)

    state = feedback(root)
    attempts = state["rounds"][0]["attempts"]
    assert [(a["recipient"], a["decision"]) for a in attempts] == (
        [("test", "accepted")] if recipient == "test" else [("test", "declined"), ("body", "accepted")]
    ), attempts
    assert set(state["test_runtime_paths"]) == set(outside)
    assert set(attempts[-1]["restored_test_runtime_paths"]) == set(outside)
    assert attempts[-1]["restored_test_runtime_count"] == len(outside)
    assert {path: (root / path).read_text(encoding="utf-8") for path in outside} == dict.fromkeys(
        outside, '{"baseline": true}',
    )
    assert result.status == "success", result.error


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

    assert runner.replay_failure_details(record, [{"case": CASE, "detail": "Use -v to get more diff"}]) == []
    assert runner.state["test_runtime_paths"] == [EVIDENCE]
    assert not (tmp_path / EVIDENCE).exists()
