"""W53 v3: write evidence obeys the same limits in C and T2."""

import re
import shlex
import sys
from dataclasses import replace
from types import SimpleNamespace

import pytest
import yaml

from codd import generator
from codd.greenfield import pipeline as gf
from codd.greenfield.test_rederivation import run_test_rederivation
from codd.implement_oracle_scope import OracleRerunScope
from codd.llm.impl_step_deriver import SubprocessAiCommandImplStepDeriver

from .conftest import make_stub_project
from .test_implement_test_feedback import DESIGN, FIXED, TESTS
from .test_implement_test_feedback_written_files import A_TEST, B_TEST, EXTRA, NEIGHBOR
from .test_pipeline import _fake_runners


OTHER_DESIGN = "docs/design/other.md"
BODY = "src/stub_app/support.py"
PASS = "# codd: covers vb=VB-observe\n" + FIXED
RERUN = "W53 synthetic oracle feedback"
CONFIG = {"scan": {"test_dirs": ["tests"], "source_dirs": ["src"]}}


def _write(root, path, content):
    file = root / path
    file.parent.mkdir(parents=True, exist_ok=True)
    file.write_text(content)
    return file


def _task(ident, output, *, design=DESIGN, roots=("tests",)):
    return gf.ImplementTaskRef(ident, design, roots, source="derived", expected_outputs=(output,), title=ident)


@pytest.fixture
def project(tmp_path, monkeypatch):
    root = make_stub_project(
        tmp_path, "w53-fake", coverage_gate=True,
        greenfield_config={"implement_test_feedback": True, "implement_test_feedback_rounds": 1},
    )
    path = root / "codd/codd.yaml"
    config = yaml.safe_load(path.read_text())
    config["verify"] = {
        "test_command": shlex.join((sys.executable, "-m", "pytest", "tests", "-q", "-p", "no:cacheprovider")),
        "test_timeout_seconds": 30,
    }
    path.write_text(yaml.safe_dump(config))
    _write(root, DESIGN, "# Core design\n\nEvaluate the example.\n")
    _write(root, OTHER_DESIGN, "# Other design\n\nIndependent example.\n")
    _write(root, "docs/test/behaviors.md", (
        "| VB | Description | Scenario |\n| --- | --- | --- |\n"
        "| VB-observe | observes the result | evaluate the example |\n"
    ))
    monkeypatch.setenv("PYTEST_DISABLE_PLUGIN_AUTOLOAD", "1")
    for name in ("PYTEST_ADDOPTS", "PYTEST_PLUGINS", "CODD_AI_USAGE_LOG"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setattr(SubprocessAiCommandImplStepDeriver, "derive_steps", lambda *a, **kw: [])
    monkeypatch.setattr(gf.GreenfieldPipeline, "_provision_env", lambda *a: None)
    monkeypatch.setattr(gf.GreenfieldPipeline, "_api_facade_paths", lambda *a: set())

    def setup(tasks, payloads):
        calls = []

        def generate(command, prompt, **kwargs):
            assert command == "w53-fake"
            ident = re.search(r"^- Task: (.+)$", prompt, re.M)[1]
            if RERUN in prompt:
                phase = "rerun"
            elif "--- REVIEW FEEDBACK" in prompt:
                phase = "feedback"
            else:
                phase = "initial"
            calls.append((phase, ident))
            return "\n".join(f"=== FILE: {path} ===\n{body}" for path, body in payloads[phase, ident].items())

        monkeypatch.setattr(generator, "_invoke_ai_command", generate)
        runners = _fake_runners([])
        runners.pop("implement_task_runner")
        runners["task_lister"] = lambda _: list(tasks)
        return gf.GreenfieldPipeline(ai_command="w53-fake", **runners), calls, runners

    return root, setup


def _run(pipeline, root, *, resume=False):
    result = pipeline.run(root, resume=resume)
    assert result.status == "success", result.error
    return gf.load_session(root)["stages"]["implement"]


def _rederive(root, tasks, claim=EXTRA):
    calls, budget = [], {}
    run_test_rederivation(
        root, outcome=SimpleNamespace(test_defect_claim=[{"file": claim}]), config=CONFIG,
        tasks=tasks, implement_runner=lambda task, _: calls.append(task.task_id),
        verify=lambda: SimpleNamespace(passed=False), budget_used=budget, trigger="T2",
    )
    return calls, budget


@pytest.mark.parametrize("link_path", ["tests/alias.py", "tests/alias_dir/support.py"])
def test_y10_feedback_cannot_rewrite_source_through_recorded_test_alias(project, link_path):
    root, setup = project
    (root / "tests").mkdir()
    _write(root, BODY, "answer = 0\n")
    alias = root / link_path
    if alias.parent != root / "tests":
        alias.parent.symlink_to("../src/stub_app", target_is_directory=True)
    else:
        alias.symlink_to("../" + BODY)
    body_test = (
        "from pathlib import Path\n\n"
        "def test_body():\n"
        "    scope = {}\n"
        f"    exec(Path({BODY!r}).read_text(), scope)\n"
        '    assert scope["answer"] == 2\n'
    )
    pipeline, calls, _ = setup([_task("a", A_TEST), _task("b", B_TEST)], {
        ("initial", "a"): {A_TEST: body_test, link_path: "answer = 1\n"},
        ("initial", "b"): {B_TEST: PASS},
        ("feedback", "a"): {BODY: "answer = 2\n"},
    })

    record = _run(pipeline, root)

    [attempt] = record["test_feedback"]["rounds"][0]["attempts"]
    assert ("feedback", "a") in calls
    assert (attempt["owner"], attempt["recipient"], attempt["decision"]) == ("a", "test", "rejected")
    assert "write outside declared outputs" in attempt["reason"]
    assert (root / BODY).read_text().endswith("answer = 1\n")
    assert set(record["written_files"]["a"]) == {BODY, A_TEST}
    assert record["written_files"]["a"][BODY]["via_symlink"] is True


@pytest.mark.parametrize(("scoped", "via_symlink"), [(False, False), (True, False), (False, True)])
def test_y11_an_oracle_overwrite_makes_the_record_ambiguous(project, monkeypatch, scoped, via_symlink):
    root, setup = project
    b, a = _task("b", B_TEST), _task("a", A_TEST)
    tasks = [b, a]
    amended = TESTS.replace("[7][1]", "[7][2]")
    destination = EXTRA
    if via_symlink:
        destination = "tests/extra_alias.py"
        (root / "tests").mkdir()
        (root / destination).symlink_to("test_extra.py")
    files = {B_TEST: PASS, destination: amended}
    if scoped:
        files[NEIGHBOR] = FIXED
    pipeline, calls, _ = setup(tasks, {
        ("initial", "b"): {B_TEST: PASS},
        ("initial", "a"): {A_TEST: FIXED, EXTRA: TESTS},
        ("rerun", "b"): files,
        ("feedback", "a"): {EXTRA: FIXED},
    })

    def oracle(root, tasks, options, *, verdict_only=False, **kwargs):
        if verdict_only:
            return
        scope = OracleRerunScope("narrow", ("b",), (B_TEST, EXTRA), detail="synthetic") if scoped else None
        pipeline._rerun_tasks_with_feedback(root, [b], RERUN, options, scope=scope)

    monkeypatch.setattr(pipeline, "_enforce_implement_oracle_gate", oracle)
    record = _run(pipeline, root)

    assert ("rerun", "b") in calls
    assert [(phase, task) for phase, task in calls if phase == "feedback"] == []
    assert (root / EXTRA).read_text().endswith(amended)
    assert not (root / NEIGHBOR).exists()
    assert {task: set(files) for task, files in record["written_files"].items()} == {
        "a": {A_TEST, EXTRA}, "b": {B_TEST, EXTRA},
    }
    assert record["written_files"]["b"][EXTRA]["via_symlink"] is via_symlink
    [round_record] = record["test_feedback"]["rounds"]
    assert round_record["stop"] and round_record["unowned_failures"] == {EXTRA: 1}
    assert _rederive(root, tasks) == (["b"], {"b": 1})


@pytest.mark.parametrize("change", [
    {"design_node": OTHER_DESIGN},
    {"expected_outputs": ("tests/test_new.py",)},
    {"output_paths": ("src",)},
], ids=["design", "declared-output", "write-scope"])
def test_y12_a_resumed_task_with_the_same_id_cannot_inherit_the_old_writes(project, change):
    root, setup = project
    old = _task("a", A_TEST)
    tasks = [_task("b", B_TEST), _task("c", "tests/test_c.py"), old]
    pipeline, calls, runners = setup(tasks, {
        ("initial", "b"): {B_TEST: PASS},
        ("initial", "c"): {"tests/test_c.py": FIXED},
        ("initial", "a"): {A_TEST: FIXED, EXTRA: TESTS},
        ("feedback", "a"): {EXTRA: FIXED},
    })

    def interrupt_after_checkpoint(message):
        if message.startswith("[greenfield] implement a:"):
            raise KeyboardInterrupt

    pipeline.echo = interrupt_after_checkpoint
    with pytest.raises(KeyboardInterrupt):
        pipeline.run(root)
    tasks[-1] = replace(old, **change)
    resumed = gf.GreenfieldPipeline(ai_command="w53-fake", **runners)
    record = _run(resumed, root, resume=True)

    assert calls == [("initial", "b"), ("initial", "c"), ("initial", "a")]
    assert set(record["written_files"]["a"]) == {A_TEST, EXTRA}
    [round_record] = record["test_feedback"]["rounds"]
    assert round_record["stop"] and round_record["unowned_failures"] == {EXTRA: 1}
    assert _rederive(root, tasks) == (["b"], {"b": 1})
