"""W53: test re-derivation prefers a uniquely recorded author."""

from types import SimpleNamespace

import pytest

from codd.greenfield.pipeline import ImplementTaskRef, new_session, save_session
from codd.greenfield.test_rederivation import (
    STATUS_NOT_APPLICABLE,
    STATUS_RED,
    run_test_rederivation,
)


TEST_PATH = "tests/x.py"
DESIGN = "docs/design/shared.md"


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

    def run(written_files, *, gate=False):
        current_tasks = list(tasks)
        if gate:
            current_tasks.insert(
                0, ImplementTaskRef("gate", DESIGN, ("tests",), expected_outputs=("pytest -q output",)),
            )
        session = new_session({})
        record = session["stages"]["implement"]
        record.update(status="done", units={task.task_id: "done" for task in current_tasks})
        if written_files is not None:
            record["written_files"] = written_files
        save_session(tmp_path, session)
        return run_test_rederivation(
            tmp_path,
            outcome=SimpleNamespace(test_defect_claim=[{"file": TEST_PATH}]),
            config={"scan": {"source_dirs": ["src"], "test_dirs": ["tests"]}},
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
