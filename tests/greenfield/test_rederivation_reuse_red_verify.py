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


def _drive(monkeypatch, tmp_path: Path, *, verdict: str, verify_results: list,
           on_verify=None, call_verify: bool = True):
    """Run the driver with one scripted re-derivation and a counted verify.

    The scripted re-derivation calls the ``verify`` it is handed (like the real
    one) and returns ``verdict`` with that result attached, unless
    ``call_verify`` is False (an oracle / implement-gate RED that never verifies).
    """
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
        result = verify() if call_verify else None
        return RederivationOutcome(verdict, trigger="T2", rederived_tasks=["task1"],
                                   rederived_paths=["tests/test1.js"],
                                   reason="scripted", verify_result=result)

    results = iter(verify_results)

    def _verify(root):
        calls["verify"] += 1
        if on_verify is not None:
            on_verify(calls["verify"])
        return next(results)

    monkeypatch.setattr(pipe, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(pipe, "_certify_verify_executed", lambda root, res: "ok")
    monkeypatch.setattr(tr, "run_test_rederivation", _rtr)
    monkeypatch.setattr(vr, "run_standalone_verify", _verify)
    return pipe, calls


def _run(pipe, tmp_path, run_repair, config=None):
    return pipe._drive_test_rederivation(
        tmp_path, _Outcome(blocked_test_paths=["tests/test1.js"]), config or {}, None,
        lambda m: None, run_repair=run_repair,
    )


def _failing_repair(seeds):
    def _run_repair(seed):
        seeds.append(seed)
        return _RepairOut("REPAIR_FAILED")
    return _run_repair


def test_red_verify_that_left_the_tree_unchanged_is_reused(monkeypatch, tmp_path: Path):
    red = _Verify(False)
    seeds: list = []
    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED, verify_results=[red])

    with pytest.raises(StageError):
        _run(pipe, tmp_path, _failing_repair(seeds))
    assert calls["verify"] == 1  # main: 2 (the unchanged tree was verified again)
    assert seeds == [red]


def test_red_verify_that_changed_the_tree_is_verified_again(monkeypatch, tmp_path: Path):
    """A verify that installs dependencies or lets a test write a file changes the
    tree; the driver must verify the changed tree itself (it may be green now)."""
    first, second = _Verify(False), _Verify(False)
    seeds: list = []

    def _writes_on_first(call):
        if call == 1:
            _write(tmp_path, "deps/installed.txt", "installed during verify\n")

    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED,
                         verify_results=[first, second], on_verify=_writes_on_first)

    with pytest.raises(StageError):
        _run(pipe, tmp_path, _failing_repair(seeds))
    assert calls["verify"] == 2
    assert seeds == [second]


def test_red_verify_changing_the_tree_and_then_green_is_certified(monkeypatch, tmp_path: Path):
    def _writes_on_first(call):
        if call == 1:
            _write(tmp_path, "deps/installed.txt", "installed during verify\n")

    def _run_repair(seed):  # pragma: no cover - must not be reached
        raise AssertionError("repair must not run when the changed tree verifies green")

    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED,
                         verify_results=[_Verify(False), _Verify(True)],
                         on_verify=_writes_on_first)

    detail = _run(pipe, tmp_path, _run_repair)
    assert detail and "re-derivation" in detail
    assert calls["verify"] == 2


def test_runtime_cache_written_by_verify_does_not_block_reuse(monkeypatch, tmp_path: Path):
    """Caches the language profile declares as runtime paths (written by every run)
    are not part of the tree state."""
    _write(tmp_path, "tests/test_x.py", "def test_x(): pass\n")
    red = _Verify(False)
    seeds: list = []

    def _writes_cache(call):
        _write(tmp_path, f"tests/__pycache__/test_x.cpython-3{call}.pyc", "cache\n")

    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED,
                         verify_results=[red], on_verify=_writes_cache)

    with pytest.raises(StageError):
        _run(pipe, tmp_path, _failing_repair(seeds),
             config={"project": {"language": "python"}})
    assert calls["verify"] == 1
    assert seeds == [red]


def test_red_without_verify_result_still_verifies_the_rederived_tree(monkeypatch, tmp_path: Path):
    """An oracle / implement-gate RED never ran verify, so the driver verifies the
    re-derived tree (it may already be green)."""
    fresh = _Verify(False)
    seeds: list = []
    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED,
                         verify_results=[fresh], call_verify=False)

    with pytest.raises(StageError):
        _run(pipe, tmp_path, _failing_repair(seeds))
    assert calls["verify"] == 1
    assert seeds == [fresh]


def test_gate_red_tree_that_is_already_green_is_still_certified(monkeypatch, tmp_path: Path):
    def _run_repair(seed):  # pragma: no cover - must not be reached
        raise AssertionError("repair must not run when the verify is green")

    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_RED,
                         verify_results=[_Verify(True)], call_verify=False)

    detail = _run(pipe, tmp_path, _run_repair)
    assert detail and "re-derivation" in detail
    assert calls["verify"] == 1


def test_green_rederivation_keeps_the_second_certifying_verify(monkeypatch, tmp_path: Path):
    """GREEN is still re-verified once more before certification (unchanged)."""
    def _run_repair(seed):  # pragma: no cover - must not be reached
        raise AssertionError("repair must not run on a green re-derivation")

    pipe, calls = _drive(monkeypatch, tmp_path, verdict=STATUS_GREEN,
                         verify_results=[_Verify(True), _Verify(True)])

    detail = _run(pipe, tmp_path, _run_repair)
    assert detail and "re-derivation" in detail
    assert calls["verify"] == 2


def test_project_tree_state_sees_changes_and_skips_state_and_caches(tmp_path: Path):
    from codd.greenfield.test_rederivation import project_tree_state

    _write(tmp_path, "src/app.py", "x = 1\n")
    _write(tmp_path, "tests/test_app.py", "def test(): pass\n")
    ignored = ("**/__pycache__/**", "__pycache__/**")
    base = project_tree_state(tmp_path, ignored)
    assert project_tree_state(tmp_path, ignored) == base

    _write(tmp_path, ".codd/verify/report.xml", "<x/>\n")
    _write(tmp_path, ".git/HEAD", "ref\n")
    _write(tmp_path, "tests/__pycache__/test_app.pyc", "cache\n")
    assert project_tree_state(tmp_path, ignored) == base

    _write(tmp_path, "node_modules/pkg/index.js", "module.exports = 1\n")
    assert project_tree_state(tmp_path, ignored) != base


def test_project_tree_state_sees_a_rewritten_file(tmp_path: Path):
    from codd.greenfield.test_rederivation import project_tree_state

    _write(tmp_path, "src/app.py", "x = 1\n")
    base = project_tree_state(tmp_path)
    _write(tmp_path, "src/app.py", "x = 22\n")
    assert project_tree_state(tmp_path) != base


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


def test_project_tree_state_sees_same_size_same_mtime_content_change(tmp_path: Path):
    import os

    from codd.greenfield.test_rederivation import project_tree_state

    _write(tmp_path, "tests/fixture.txt", "aaaa\n")
    stamp = os.stat(tmp_path / "tests/fixture.txt")
    base = project_tree_state(tmp_path)
    _write(tmp_path, "tests/fixture.txt", "bbbb\n")
    os.utime(tmp_path / "tests/fixture.txt", ns=(stamp.st_atime_ns, stamp.st_mtime_ns))
    assert project_tree_state(tmp_path) != base


def test_project_tree_state_handles_non_utf8_names(tmp_path: Path):
    import os

    from codd.greenfield.test_rederivation import project_tree_state

    name = os.fsencode(str(tmp_path)) + b"/legacy-data-\xff.dat"
    try:
        with open(name, "wb") as stream:
            stream.write(b"x")
    except OSError:
        pytest.skip("this filesystem refuses non-UTF-8 names")
    base = project_tree_state(tmp_path)
    assert project_tree_state(tmp_path) == base
    with open(name, "wb") as stream:
        stream.write(b"yy")
    assert project_tree_state(tmp_path) != base
