"""W53: keep task writes across resume and use them as exact output claims."""

import re
import shlex
import sys

import pytest
import yaml

from codd import generator
from codd.greenfield import pipeline as greenfield
from codd.llm.impl_step_deriver import SubprocessAiCommandImplStepDeriver

from .conftest import make_stub_project
from .test_implement_test_feedback import DESIGN, FIXED, TESTS
from .test_pipeline import _fake_runners


A_TEST = "tests/test_a.py"
B_TEST = "tests/test_b.py"
EXTRA = "tests/test_extra.py"
NEIGHBOR = "tests/test_neighbor.py"


@pytest.fixture
def checkpointed_project(tmp_path, monkeypatch):
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "CODD_AI_USAGE_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(SubprocessAiCommandImplStepDeriver, "derive_steps", lambda *args, **kwargs: [])
    monkeypatch.setattr(greenfield.GreenfieldPipeline, "_provision_env", lambda self, root: None)

    def make(*, extra=EXTRA, shared=False, b_output=B_TEST, fixes=None, unowned=None):
        root = make_stub_project(
            tmp_path, "fake-ai",
            greenfield_config={"implement_test_feedback": True, "implement_test_feedback_rounds": 2},
            coverage_gate=True,
        )
        config_path = root / "codd/codd.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["verify"] = {
            "test_command": shlex.join((sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider")),
            "test_timeout_seconds": 30,
        }
        config_path.write_text(yaml.safe_dump(config))
        design = root / DESIGN
        design.parent.mkdir(parents=True)
        design.write_text("# Subject design\n\nThe examples evaluate literal values.\n")
        behaviors = root / "docs/test/behaviors.md"
        behaviors.parent.mkdir()
        behaviors.write_text(
            "| VB | Description | Scenario |\n| --- | --- | --- |\n"
            "| VB-observe | observes the result | evaluate the example |\n"
        )
        (root / "tests").mkdir()
        for path, content in (unowned or {}).items():
            (root / path).write_text(content)

        # Both tasks share a design, so the generated banner alone cannot identify the writer.
        tasks = [
            greenfield.ImplementTaskRef("a", DESIGN, ("tests",), expected_outputs=(A_TEST,), title="a"),
            greenfield.ImplementTaskRef("b", DESIGN, ("tests",), expected_outputs=(b_output,), title="b"),
        ]
        coverage_test = "# codd: covers vb=VB-observe\n" + FIXED
        initial = {"a": {A_TEST: coverage_test, extra: TESTS}, "b": {B_TEST: FIXED}}
        if shared:
            initial["b"][extra] = TESTS
        fixes = {"a": {extra: FIXED}} if fixes is None else fixes
        calls = []

        def generate(command, prompt, **kwargs):
            assert command == "fake-ai"
            task = re.search(r"^- Task: (.+)$", prompt, re.M)[1]
            repairing = "--- REVIEW FEEDBACK" in prompt
            calls.append(("feedback" if repairing else "initial", task))
            files = (fixes if repairing else initial)[task]
            return "\n".join(f"=== FILE: {path} ===\n{body}" for path, body in files.items())

        monkeypatch.setattr(generator, "_invoke_ai_command", generate)
        stdout = []
        runners = _fake_runners([])
        runners.pop("implement_task_runner")
        runners["task_lister"] = lambda _: tasks

        def interrupt_after_checkpoint(message):
            stdout.append(message)
            if message.startswith("[greenfield] implement b:"):
                raise KeyboardInterrupt

        with pytest.raises(KeyboardInterrupt):
            greenfield.GreenfieldPipeline(
                ai_command="fake-ai", echo=interrupt_after_checkpoint, **runners,
            ).run(root)
        session = greenfield.load_session(root)
        assert session["stages"]["implement"]["units"] == {"a": "done", "b": "done"}
        assert calls == [("initial", "a"), ("initial", "b")]

        def resume():
            result = greenfield.GreenfieldPipeline(echo=stdout.append, **runners).run(root, resume=True)
            assert result.status == "success", result.error
            assert [call for call in calls if call[0] == "initial"] == [("initial", "a"), ("initial", "b")]
            return greenfield.load_session(root)["stages"]["implement"]["test_feedback"]["rounds"]

        return root, session, resume, stdout

    return make


def test_y1_single_writer_receives_and_repairs_extra_test_after_resume(checkpointed_project):
    root, session, resume, stdout = checkpointed_project()
    [round_record] = resume()
    assert [(a["owner"], a["decision"]) for a in round_record["attempts"]] == [("a", "accepted")]
    [attempt] = round_record["attempts"]
    assert [f["file"] for f in attempt["returned_failures"]] == [EXTRA]
    assert (attempt["suite_before"], attempt["suite_after"], attempt["isolated_after"]) == (1, 0, 0)
    assert (root / EXTRA).read_text().endswith(FIXED)
    assert {task: set(files) for task, files in session["stages"]["implement"]["written_files"].items()} == {
        "a": {A_TEST, EXTRA}, "b": {B_TEST},
    }
    assert "[greenfield] implement a: 2 file(s) generated" in stdout


def test_y2_two_writers_leave_extra_test_unowned(checkpointed_project):
    _, _, resume, _ = checkpointed_project(shared=True)
    [round_record] = resume()
    assert round_record["runs"][0]["failures_and_errors"] == 1
    assert round_record["stop"] and round_record["attempts"] == []


@pytest.mark.parametrize(("extra", "declaration"), [
    (EXTRA, EXTRA),
    (EXTRA, "tests/test_ext*.py"),
    ("tests/extra/test_extra.py", "tests/extra/"),
])
def test_declared_output_has_priority_over_the_writer(checkpointed_project, extra, declaration):
    _, _, resume, _ = checkpointed_project(extra=extra, b_output=declaration, fixes={"b": {extra: FIXED}})
    [round_record] = resume()
    assert [(a["owner"], a["decision"]) for a in round_record["attempts"]] == [("b", "accepted")]


def test_y3_writer_cannot_write_the_undeclared_neighbor(checkpointed_project):
    root, _, resume, _ = checkpointed_project(
        fixes={"a": {EXTRA: FIXED, NEIGHBOR: "# outside the output scope\n"}},
        unowned={NEIGHBOR: FIXED},
    )
    first = resume()[0]
    [attempt] = first["attempts"]
    assert attempt["owner"] == "a" and attempt["decision"] == "rejected"
    assert f"write outside declared outputs: {NEIGHBOR}" in attempt["reason"]
    assert (root / NEIGHBOR).read_text() == FIXED
    assert (root / EXTRA).read_text().endswith(TESTS)


def test_y4_resume_without_written_files_keeps_legacy_ownership(checkpointed_project):
    root, session, resume, _ = checkpointed_project()
    session["stages"]["implement"].pop("written_files", None)
    greenfield.save_session(root, session)
    [round_record] = resume()
    assert round_record["runs"][0]["failures_and_errors"] == 1
    assert round_record["stop"] and round_record["attempts"] == []
    assert (root / EXTRA).read_text().endswith(TESTS)


def test_y5_unowned_failures_are_counted_by_file_when_round_stops(checkpointed_project):
    _, _, resume, stdout = checkpointed_project(
        shared=True, unowned={NEIGHBOR: TESTS + "\n" + TESTS.replace("test_", "test_second_")},
    )
    [round_record] = resume()
    assert round_record["stop"] and round_record["attempts"] == []
    assert round_record["unowned_failures"] == {EXTRA: 1, NEIGHBOR: 2}
    assert [line for line in stdout if "unowned failures/errors" in line] == [
        '[implement test feedback] unowned failures/errors by file: {"tests/test_extra.py": 1, '
        '"tests/test_neighbor.py": 2}'
    ]
