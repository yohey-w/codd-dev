"""W53: test re-derivation prefers a uniquely recorded author."""

from dataclasses import replace
from types import SimpleNamespace

import pytest

from codd.greenfield.pipeline import ImplementTaskRef, new_session, save_session
from codd.greenfield.test_rederivation import (
    STATUS_NOT_APPLICABLE,
    STATUS_RED,
    run_test_rederivation,
)
from codd.greenfield.written_files import file_write, record_task_writes, task_fingerprint


TEST_PATH = "tests/x.py"
DESIGN = "docs/design/shared.md"
CONFIG = {"scan": {"source_dirs": ["src"], "test_dirs": ["tests"]}}


@pytest.fixture
def rederivation(tmp_path):
    test_file = tmp_path / TEST_PATH
    test_file.parent.mkdir()
    test_file.write_text(
        f"# @generated-by: codd implement\n# @generated-from: {DESIGN}\n"
        "def test_example():\n    assert 1 == 2\n",
        encoding="utf-8",
    )
    tasks = [
        ImplementTaskRef(task_id, DESIGN, ("src", "tests"), expected_outputs=(f"src/{task_id}.py",))
        for task_id in ("first", "second", "third", "fourth")
    ]
    calls = []
    budget = {}

    def run(written_files, *, gate=False, claim=TEST_PATH, link=None, declared=False, legacy=False):
        current_tasks = list(tasks)
        if gate:
            current_tasks.insert(
                0, ImplementTaskRef("gate", DESIGN, ("tests",), expected_outputs=("pytest -q output",)),
            )
        if declared:
            current_tasks[1] = ImplementTaskRef("second", DESIGN, ("tests",), expected_outputs=(TEST_PATH,))
        if link:
            alias, target = link
            if target == "subdir":
                (test_file.parent / target).mkdir()
            (tmp_path / alias).symlink_to(target)
        session = new_session({})
        record = session["stages"]["implement"]
        record.update(status="done", units={task.task_id: "done" for task in current_tasks})
        if legacy:
            record["written_files"] = written_files
            if legacy == 3:
                record["written_file_fingerprints"] = {
                    task.task_id: task_fingerprint(task, CONFIG) for task in current_tasks
                }
        else:
            by_id = {task.task_id: task for task in current_tasks}
            for task_id, paths in (written_files or {}).items():
                writer = by_id.get(task_id, replace(tasks[0], task_id=task_id))
                record_task_writes(
                    record, writer, {path: file_write(test_file.read_bytes()) for path in paths}, CONFIG,
                )
        save_session(tmp_path, session)
        return run_test_rederivation(
            tmp_path,
            outcome=SimpleNamespace(test_defect_claim=[{"file": claim}]),
            config=CONFIG,
            tasks=current_tasks,
            implement_runner=lambda task, feedback: calls.append(task.task_id),
            verify=lambda: SimpleNamespace(passed=False),
            budget_used=budget,
            trigger="T2",
        )

    return run, calls, budget


def test_y7_unique_writer_is_rederived_and_spends_its_own_budget(rederivation):
    run, calls, budget = rederivation
    written_files = {"third": [TEST_PATH]}

    first = run(written_files)
    assert first.status == STATUS_RED
    assert first.rederived_tasks == ["third"]
    assert first.rederived_paths == [TEST_PATH]
    assert budget == {"third": 1}

    second = run(written_files)
    assert second.status == STATUS_NOT_APPLICABLE
    assert second.skipped_paths == [TEST_PATH]
    assert "budget already spent" in second.reason
    assert calls == ["third"]
    assert budget == {"third": 1}


@pytest.mark.parametrize("written_files", [
    pytest.param(None, id="legacy-session"),
    pytest.param({"third": ["tests/other.py"]}, id="no-writer"),
    pytest.param({"second": [TEST_PATH], "third": [TEST_PATH]}, id="two-writers"),
    pytest.param({"removed": [TEST_PATH], "third": [TEST_PATH]}, id="stale-writer"),
])
def test_y8_missing_or_ambiguous_write_record_keeps_legacy_owner(rederivation, written_files):
    run, calls, budget = rederivation

    result = run(written_files)

    assert result.rederived_tasks == calls == ["first"]
    assert budget == {"first": 1}


@pytest.mark.parametrize(("written_files", "owner"), [
    pytest.param({"gate": [TEST_PATH]}, "first", id="gate-only"),
    pytest.param({"gate": [TEST_PATH], "third": [TEST_PATH]}, "third", id="gate-and-author"),
])
def test_y9_gate_task_does_not_count_as_a_writer(rederivation, written_files, owner):
    run, calls, budget = rederivation

    result = run(written_files, gate=True)

    assert result.rederived_tasks == calls == [owner]
    assert budget == {owner: 1}


@pytest.mark.parametrize("claim", ["tests/../tests/x.py", "tests//x.py"])
def test_y13_normalizes_the_claim_before_selecting_the_writer(rederivation, claim):
    run, calls, budget = rederivation

    result = run({"third": [TEST_PATH]}, claim=claim)

    assert result.rederived_tasks == calls == ["third"]
    assert result.rederived_paths == [TEST_PATH]
    assert budget == {"third": 1}


@pytest.mark.parametrize(("claim", "written"), [
    ("tests/alias.py", TEST_PATH),
    (TEST_PATH, "tests/alias.py"),
    ("tests/overlay/../x.py", TEST_PATH),
])
def test_y13_a_symlink_in_the_claim_or_record_leaves_the_legacy_owner(rederivation, claim, written):
    run, calls, budget = rederivation
    link = ("tests/overlay", "subdir") if "overlay" in claim else ("tests/alias.py", "x.py")

    result = run({"third": [written]}, claim=claim, link=link)

    assert result.rederived_tasks == calls == ["first"]
    assert budget == {"first": 1}


def test_t2_declared_output_keeps_its_owner(rederivation):
    run, calls, budget = rederivation

    result = run({"third": [TEST_PATH]}, declared=True)

    assert result.rederived_tasks == calls == ["second"]
    assert budget == {"second": 1}


@pytest.mark.parametrize("legacy", [2, 3])
def test_t2_session_without_content_hashes_keeps_its_legacy_owner(rederivation, legacy):
    run, calls, budget = rederivation

    result = run({"third": [TEST_PATH]}, legacy=legacy)

    assert result.rederived_tasks == calls == ["first"]
    assert budget == {"first": 1}
