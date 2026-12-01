"""F7 route: a RED verdict that came from the re-derivation's own fresh verify is
reused by the driver instead of verifying the unchanged tree a second time.

The GREEN certification run (a second full verify after a GREEN re-derivation) and
the verify after an oracle / implement-gate RED (which never ran verify) are kept.
"""
from __future__ import annotations

from dataclasses import dataclass, field
from pathlib import Path

import pytest

from codd.greenfield.pipeline import StageError
from codd.greenfield.test_rederivation import (
    RederivationOutcome,
    STATUS_GREEN,
    STATUS_NOT_APPLICABLE,
    STATUS_RED,
    run_test_rederivation,
)


@dataclass
class _Task:
    task_id: str
    design_node: str
    output_paths: tuple[str, ...] = ()
    expected_outputs: tuple[str, ...] = ()
    title: str = ""
    description: str = ""


@dataclass
class _Outcome:
    blocked_test_paths: list[str] = field(default_factory=list)
    test_defect_claim: list[dict] = field(default_factory=list)
    history_session_dir: Path | None = None


@dataclass
class _Verify:
    passed: bool
    failures: list = field(default_factory=list)
    executed_anything: bool = True
    warnings: list = field(default_factory=list)


@dataclass
class _RepairOut:
    status: str
    blocked_test_paths: list[str] = field(default_factory=list)
    test_defect_claim: list[dict] = field(default_factory=list)


_HEADER = "// @generated-by: codd implement\n"


def _write(root: Path, rel: str, body: str) -> None:
    path = root / rel
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(body, encoding="utf-8")


def _drive(monkeypatch, tmp_path: Path, *, rederived: RederivationOutcome,
           verify_results: list, run_repair):
    """Run the driver with one scripted re-derivation and a counted verify."""
    import codd.greenfield.pipeline as pipe
    import codd.greenfield.test_rederivation as tr
    import codd.repair.verify_runner as vr

    task = _Task("task1", "d1")
    calls = {"rtr": 0, "verify": 0}

    def _rtr(project_root, *, outcome, config, tasks, implement_runner, verify, echo,
             budget_used, history_session_dir, trigger, oracle_check=None):
        calls["rtr"] += 1
        if calls["rtr"] > 1:
            return RederivationOutcome(STATUS_NOT_APPLICABLE,
                                       skipped_paths=["tests/test1.js"],
                                       reason="re-derivation budget already spent")
        return rederived

    results = iter(verify_results)

    def _verify(root):
        calls["verify"] += 1
        return next(results)

    monkeypatch.setattr(pipe, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(pipe, "_certify_verify_executed", lambda root, res: "ok")
    monkeypatch.setattr(tr, "run_test_rederivation", _rtr)
    monkeypatch.setattr(vr, "run_standalone_verify", _verify)
    return pipe, calls


def test_red_from_fresh_verify_is_reused_not_verified_again(monkeypatch, tmp_path: Path):
    red = _Verify(False)
    rederived = RederivationOutcome(STATUS_RED, trigger="T2", rederived_tasks=["task1"],
                                    rederived_paths=["tests/test1.js"],
                                    reason="re-derived test still fails fresh verify",
                                    verify_result=red)
    seeds: list = []

    def _run_repair(seed):
        seeds.append(seed)
        return _RepairOut("REPAIR_FAILED")

    pipe, calls = _drive(monkeypatch, tmp_path, rederived=rederived,
                         verify_results=[], run_repair=_run_repair)

    with pytest.raises(StageError):
        pipe._drive_test_rederivation(
            tmp_path, _Outcome(blocked_test_paths=["tests/test1.js"]), {}, None,
            lambda m: None, run_repair=_run_repair,
        )
    assert calls["verify"] == 0
    assert seeds == [red]  # the follow-up repair is seeded with the reused RED result


def test_red_without_verify_result_still_verifies_the_rederived_tree(monkeypatch, tmp_path: Path):
    """An oracle / implement-gate RED never ran verify, so the driver verifies the
    re-derived tree (it may already be green)."""
    rederived = RederivationOutcome(STATUS_RED, trigger="T2", rederived_tasks=["task1"],
                                    rederived_paths=["tests/test1.js"],
                                    reason="regenerated test failed implement-side gate")
    seeds: list = []

    def _run_repair(seed):
        seeds.append(seed)
        return _RepairOut("REPAIR_FAILED")

    fresh = _Verify(False)
    pipe, calls = _drive(monkeypatch, tmp_path, rederived=rederived,
                         verify_results=[fresh], run_repair=_run_repair)

    with pytest.raises(StageError):
        pipe._drive_test_rederivation(
            tmp_path, _Outcome(blocked_test_paths=["tests/test1.js"]), {}, None,
            lambda m: None, run_repair=_run_repair,
        )
    assert calls["verify"] == 1
    assert seeds == [fresh]


def test_gate_red_tree_that_is_already_green_is_still_certified(monkeypatch, tmp_path: Path):
    rederived = RederivationOutcome(STATUS_RED, trigger="T2", rederived_tasks=["task1"],
                                    rederived_paths=["tests/test1.js"],
                                    reason="regenerated test failed implement-side gate")

    def _run_repair(seed):  # pragma: no cover - must not be reached
        raise AssertionError("repair must not run when the verify is green")

    pipe, calls = _drive(monkeypatch, tmp_path, rederived=rederived,
                         verify_results=[_Verify(True)], run_repair=_run_repair)

    detail = pipe._drive_test_rederivation(
        tmp_path, _Outcome(blocked_test_paths=["tests/test1.js"]), {}, None,
        lambda m: None, run_repair=_run_repair,
    )
    assert detail and "re-derivation" in detail
    assert calls["verify"] == 1


def test_green_rederivation_keeps_the_second_certifying_verify(monkeypatch, tmp_path: Path):
    """GREEN is still re-verified once more before certification (unchanged)."""
    rederived = RederivationOutcome(STATUS_GREEN, trigger="T2", rederived_tasks=["task1"],
                                    rederived_paths=["tests/test1.js"],
                                    reason="fresh verify green after re-derivation",
                                    verify_result=_Verify(True))

    def _run_repair(seed):  # pragma: no cover - must not be reached
        raise AssertionError("repair must not run on a green re-derivation")

    pipe, calls = _drive(monkeypatch, tmp_path, rederived=rederived,
                         verify_results=[_Verify(True)], run_repair=_run_repair)

    detail = pipe._drive_test_rederivation(
        tmp_path, _Outcome(blocked_test_paths=["tests/test1.js"]), {}, None,
        lambda m: None, run_repair=_run_repair,
    )
    assert detail and "re-derivation" in detail
    assert calls["verify"] == 1


def test_route_red_from_fresh_verify_carries_that_result(tmp_path: Path):
    _write(tmp_path, "tests/foo.test.js", _HEADER + "expect(x).toBe(1)\n")
    task = _Task("t_test", "test:foo", output_paths=("tests/foo.test.js",))
    red = _Verify(False)

    result = run_test_rederivation(
        tmp_path,
        outcome=_Outcome(blocked_test_paths=["tests/foo.test.js"]),
        config={},
        tasks=[task],
        implement_runner=lambda t, fb: None,
        verify=lambda: red,
        budget_used={},
    )
    assert result.status == STATUS_RED
    assert result.verify_result is red


def test_route_gate_red_carries_no_verify_result(tmp_path: Path):
    _write(tmp_path, "tests/foo.test.js", _HEADER + "expect(x).toBe(1)\n")
    task = _Task("t_test", "test:foo", output_paths=("tests/foo.test.js",))
    verify_calls: list[int] = []

    def _gate():
        raise RuntimeError("coverage marker dropped")

    result = run_test_rederivation(
        tmp_path,
        outcome=_Outcome(blocked_test_paths=["tests/foo.test.js"]),
        config={},
        tasks=[task],
        implement_runner=lambda t, fb: None,
        verify=lambda: verify_calls.append(1) or _Verify(False),
        budget_used={},
        implement_gate=_gate,
    )
    assert result.status == STATUS_RED
    assert result.verify_result is None
    assert verify_calls == []
