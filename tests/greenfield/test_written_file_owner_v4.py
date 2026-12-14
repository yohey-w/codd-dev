"""W53 regressions for write records whose files or tasks have changed."""

from dataclasses import replace
from hashlib import sha256
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml

from codd import cli, generator
from codd.greenfield import implement_test_feedback as feedback, pipeline as gf
from codd.greenfield.test_rederivation import run_test_rederivation
from codd.greenfield.written_files import collect_task_writes, record_task_writes
from codd.implement_oracle_scope import OracleRerunScope
from codd.implementer.chunked_runner import ChunkedRunResult

from .test_implement_test_feedback import DESIGN, FIXED, TESTS
from .test_implement_test_feedback_written_files import A_TEST, B_TEST, EXTRA, NEIGHBOR
from .test_written_file_owner_v3 import CONFIG, OTHER_DESIGN, PASS, RERUN, _rederive, _run, _task, _write, project


def _header(design):
    return (
        "# @generated-by: codd implement\n"
        f"# @generated-from: {design}\n# @design-node: {design}\n# @output-paths: tests\n"
    )


def _session_with_writes(root, *task_paths):
    session = gf.new_session({})
    for task, paths in task_paths:
        record_task_writes(session["stages"]["implement"], task, collect_task_writes(root, paths), CONFIG)
    gf.save_session(root, session)
    return session


def _interrupt_after_a_checkpoint(pipeline):
    def echo(message):
        if message.startswith("[greenfield] implement a:"):
            raise KeyboardInterrupt

    pipeline.echo = echo


@pytest.mark.parametrize("scoped", [False, True])
def test_y14_interrupted_oracle_overwrite_falls_back_in_c_and_t2(project, monkeypatch, scoped):
    root, setup = project
    a, b = _task("a", A_TEST), _task("b", B_TEST, design=OTHER_DESIGN)
    amended = TESTS.replace("[7][1]", "[7][2]")
    pipeline, calls, runners = setup([b, a], {
        ("initial", "b"): {B_TEST: PASS},
        ("initial", "a"): {A_TEST: FIXED, EXTRA: TESTS},
        ("rerun", "b"): {EXTRA: amended},
        ("feedback", "b"): {EXTRA: FIXED},
    })

    def generate(command, prompt, **kwargs):
        if RERUN in prompt and "- Task: a\n" in prompt:
            raise KeyboardInterrupt
        return fake_generation(command, prompt, **kwargs)

    fake_generation = generator._invoke_ai_command
    monkeypatch.setattr(generator, "_invoke_ai_command", generate)
    scope = OracleRerunScope("narrow", ("b", "a"), (EXTRA,), detail="synthetic") if scoped else None

    def oracle(root, tasks, options, *, verdict_only=False, **kwargs):
        if not verdict_only and not (root / EXTRA).read_text().endswith(amended):
            pipeline._rerun_tasks_with_feedback(root, tasks, RERUN, options, scope=scope)

    monkeypatch.setattr(pipeline, "_enforce_implement_oracle_gate", oracle)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run(root)
    saved = gf.load_session(root)["stages"]["implement"]["written_files"]
    assert EXTRA not in saved["b"]
    assert saved["a"][EXTRA]["sha256"] != sha256((root / EXTRA).read_bytes()).hexdigest()
    assert _rederive(root, [b, a]) == (["b"], {"b": 1})

    resumed = gf.GreenfieldPipeline(ai_command="w53-fake", **runners)
    monkeypatch.setattr(resumed, "_enforce_implement_oracle_gate", oracle)
    [round_record] = _run(resumed, root, resume=True)["test_feedback"]["rounds"]
    [attempt] = round_record["attempts"]
    assert (attempt["owner"], attempt["decision"]) == ("b", "accepted")
    assert ("feedback", "a") not in calls


def test_y14_chunk_resume_overwrite_falls_back_in_c_and_t2(project, monkeypatch):
    root, setup = project
    a, b = _task("a", A_TEST), _task("b", B_TEST, design=OTHER_DESIGN)
    pipeline, _, runners = setup([a, b], {
        ("initial", "a"): {A_TEST: PASS, EXTRA: TESTS},
        ("feedback", "b"): {EXTRA: FIXED},
    })
    _interrupt_after_a_checkpoint(pipeline)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run(root)

    def chunk(**kwargs):
        assert kwargs["task_id"] == OTHER_DESIGN
        _write(root, B_TEST, PASS)
        _write(root, EXTRA, _header(OTHER_DESIGN) + TESTS)
        assert _rederive(root, [a, b]) == (["b"], {"b": 1})
        return ChunkedRunResult([], 1, "SUCCESS", root / "history")

    monkeypatch.setattr(cli, "_run_chunked_implementation", chunk)
    resumed = gf.GreenfieldPipeline(ai_command="w53-fake", chunk_size=1, **runners)
    [round_record] = _run(resumed, root, resume=True)["test_feedback"]["rounds"]
    [attempt] = round_record["attempts"]
    assert (attempt["owner"], attempt["decision"]) == ("b", "accepted")


def test_y14_red_t2_overwrite_of_another_test_is_reverted_and_keeps_its_writer(tmp_path):
    a, b = _task("a", A_TEST), _task("b", B_TEST, design=OTHER_DESIGN)
    extra = _write(tmp_path, EXTRA, _header(DESIGN) + TESTS)
    other = _write(tmp_path, B_TEST, _header(OTHER_DESIGN) + TESTS)
    _session_with_writes(tmp_path, (a, [extra]), (b, [other]))
    budget = {}

    def redraw(task, _):
        if task.task_id == "b":
            # A re-derivation of B_TEST that also rewrites a's test: the fence
            # keeps only B_TEST, so the overwrite is reverted.
            _write(tmp_path, EXTRA, _header(OTHER_DESIGN) + TESTS)

    def run(path):
        return run_test_rederivation(
            tmp_path, outcome=SimpleNamespace(test_defect_claim=[{"file": path}]), config=CONFIG,
            tasks=[a, b], implement_runner=redraw, verify=lambda: SimpleNamespace(passed=False),
            budget_used=budget, trigger="T2",
        )

    assert run(B_TEST).rederived_tasks == ["b"]
    assert extra.read_text() == _header(DESIGN) + TESTS
    second = run(EXTRA)
    assert second.rederived_tasks == ["a"]
    assert budget == {"b": 1, "a": 1}


@pytest.mark.parametrize("reuse", ["different-task", "gate"])
def test_y15_reusing_an_id_keeps_the_other_files_write_evidence(project, reuse):
    root, _ = project
    a = _task("a", A_TEST, design=OTHER_DESIGN)
    b = _task("b", B_TEST)
    c = _task("c", "tests/test_c.py", design=OTHER_DESIGN)
    extra = _write(root, EXTRA, _header(OTHER_DESIGN) + TESTS)
    session = _session_with_writes(root, (a, [extra]), (b, [extra]))
    record = session["stages"]["implement"]
    old_write = record["written_files"]["a"][EXTRA].copy()
    if reuse == "gate":
        current = _task("a", "pytest -q output", design="docs/design/release.md")
    else:
        current = replace(a, design_node=DESIGN)
        changed = _write(root, A_TEST, FIXED)
        record_task_writes(record, current, collect_task_writes(root, [changed]), CONFIG)
        gf.save_session(root, session)

    assert record["written_files"]["a"][EXTRA] == old_write
    tasks = [b, current, c]
    instance = feedback._Feedback(
        SimpleNamespace(), root, tasks, {"rounds": [], "ignored": [], "environment_paths": []}, {},
        CONFIG, None, (Path("tests"),), ("src",), (), implement_record=record,
    )
    instance.target = instance.snapshot.capture()
    scopes = instance.round_outputs()
    assert [owner for owner, scope in scopes.items() if scope.allows(extra)] == ["c"]
    assert _rederive(root, tasks) == (["c"], {"c": 1})


@pytest.mark.parametrize("source_root", ["tests/../tests/application", "source_alias", "missing/../tests/application"])
def test_y16_feedback_cannot_claim_production_inside_the_test_tree(project, source_root):
    root, setup = project
    production = "tests/application/stub_app/model.py"
    if source_root == "source_alias":
        (root / production).parent.mkdir(parents=True)
        (root / source_root).symlink_to("tests/application", target_is_directory=True)
    config_file = root / "codd/codd.yaml"
    config = yaml.safe_load(config_file.read_text())
    config["scan"]["source_dirs"] = [source_root]
    config_file.write_text(yaml.safe_dump(config))
    body_test = (
        "from pathlib import Path\n\n"
        "def test_body():\n"
        "    scope = {}\n"
        f"    exec(Path({production!r}).read_text(), scope)\n"
        '    assert scope["answer"] == 2\n'
    )
    pipeline, _, _ = setup([_task("a", A_TEST), _task("b", B_TEST)], {
        ("initial", "a"): {A_TEST: body_test, production: "answer = 1\n"},
        ("initial", "b"): {B_TEST: PASS},
        ("feedback", "a"): {production: "answer = 2\n"},
    })

    result = pipeline.run(root)
    if source_root == "source_alias":
        assert result.status == "failed" and "import-coherence gate FAILED" in result.error
    else:
        assert result.status == "success", result.error
    record = gf.load_session(root)["stages"]["implement"]
    assert production in record["written_files"]["a"]
    [attempt] = record["test_feedback"]["rounds"][0]["attempts"]
    assert (attempt["owner"], attempt["recipient"], attempt["decision"]) == ("a", "test", "rejected")
    assert "write outside declared outputs" in attempt["reason"]
    assert (root / production).read_text().endswith("answer = 1\n")


@pytest.mark.parametrize("accepted", [True, False])
def test_y17_only_accepted_feedback_replaces_the_owners_hash(project, accepted):
    root, setup = project
    tasks = [_task("b", B_TEST), _task("a", A_TEST)]
    candidate = {EXTRA: FIXED}
    if not accepted:
        candidate[NEIGHBOR] = FIXED
    pipeline, _, runners = setup(tasks, {
        ("initial", "b"): {B_TEST: PASS},
        ("initial", "a"): {A_TEST: FIXED, EXTRA: TESTS},
        ("feedback", "a"): candidate,
    })
    _interrupt_after_a_checkpoint(pipeline)
    with pytest.raises(KeyboardInterrupt):
        pipeline.run(root)
    before = gf.load_session(root)["stages"]["implement"]["written_files"]
    assert before["a"][EXTRA]["sha256"] == sha256((root / EXTRA).read_bytes()).hexdigest()

    resumed = gf.GreenfieldPipeline(ai_command="w53-fake", **runners)
    record = _run(resumed, root, resume=True)
    [attempt] = record["test_feedback"]["rounds"][0]["attempts"]
    assert (attempt["owner"], attempt["decision"]) == ("a", "accepted" if accepted else "rejected")
    after = record["written_files"]
    assert after["a"][EXTRA]["sha256"] == sha256((root / EXTRA).read_bytes()).hexdigest()
    assert (after != before) is accepted
    assert after["b"] == before["b"]
    assert after["a"][A_TEST] == before["a"][A_TEST]
    assert _rederive(root, tasks) == (["a"], {"a": 1})
