"""A failure ruled unrepairable by strikes stays ruled out across re-verifies.

Field case: one failing test needed a person's record, so every proposal for it
was empty. Each re-verify printed the same failing test with different
surrounding text, the strike counter restarted, and 8 of 10 attempts went to
that one failure. The other failure, which did accept patches, got 2.
"""

from __future__ import annotations

from dataclasses import dataclass
from pathlib import Path

import pytest
import yaml

from codd.dag import DAG, Edge, Node
from codd.repair import engine as engine_registry
from codd.repair.engine import RepairEngine, register_repair_engine
from codd.repair.llm_repair_engine import RepairFailed
from codd.repair.loop import RepairabilityClassification, RepairLoop, RepairLoopConfig
from codd.repair.schema import (
    ApplyResult,
    FilePatch,
    RepairProposal,
    RootCauseAnalysis,
    VerificationFailureReport,
)

STUCK = "tests/test_stuck.py"
FIXABLE = "tests/test_fixable.py"


@dataclass
class VerifyResult:
    passed: bool
    failures: list[object] | None = None


@pytest.fixture(autouse=True)
def isolated_repair_registry(monkeypatch):
    monkeypatch.setattr(engine_registry, "_REPAIR_ENGINES", {})


def _failure(node: str, run: int, *, volatile: bool = True) -> VerificationFailureReport:
    noise = f" in {run}.{run}s on port {40000 + run}" if volatile else ""
    return VerificationFailureReport(
        check_name="verification_test_runtime",
        failed_nodes=[node],
        error_messages=[f"1 failed{noise}\nFAILED {node}::test_case - AssertionError: run {run if volatile else 0}"],
        dag_snapshot={},
        timestamp="2026-11-30T00:00:00Z",
    )


class _EverythingRepairable:
    def classify(self, violations, baseline_ref=None):
        return RepairabilityClassification(repairable=list(violations))


class _FirstListed:
    def pick(self, violations, dag=None):
        return violations[0]


def _dag() -> DAG:
    dag = DAG()
    dag.add_node(Node("design:app", "design_doc", "docs/app.md", {}))
    dag.add_node(Node("src/app.py", "impl_file", "src/app.py", {}))
    dag.add_edge(Edge("design:app", "src/app.py", "expects"))
    return dag


def _engine(name: str) -> type[RepairEngine]:
    class Engine(RepairEngine):
        analyzed: list[str] = []

        def __init__(self, project_root: Path | None = None):
            self.current = ""

        def analyze(self, failure, dag):
            self.current = failure.failed_nodes[0]
            type(self).analyzed.append(self.current)
            return RootCauseAnalysis("cause", ["src/app.py"], "full_file_replacement", 0.8, "2026-11-30T00:00:01Z")

        def propose_fix(self, rca, file_contents, **kwargs):
            if self.current == STUCK:
                raise RepairFailed("no patch: this needs a person")
            return RepairProposal(
                [FilePatch("src/app.py", "full_file_replacement", "VALUE = 1\n")],
                "fix", 0.8, "2026-11-30T00:00:02Z", "2026-11-30T00:00:01Z",
            )

        def apply(self, proposal, *, dry_run: bool = False):
            return ApplyResult(True, [patch.file_path for patch in proposal.patches], [], None)

    Engine.analyzed = []
    return register_repair_engine(name)(Engine)


def _run(project: Path, name: str, *, volatile: bool, max_attempts: int = 10):
    codd_dir = project / "codd"
    codd_dir.mkdir(exist_ok=True)
    (codd_dir / "codd.yaml").write_text(
        yaml.safe_dump({"repair": {"allow_auto": {"require_explicit_optin": True}}}), encoding="utf-8"
    )
    loop = RepairLoop(
        RepairLoopConfig(max_attempts=max_attempts, approval_mode="auto", engine_name=name),
        project,
        repairability_classifier=_EverythingRepairable(),
        primary_picker=_FirstListed(),
    )
    runs = iter(range(1, 100))

    def verify():
        run = next(runs)
        return VerifyResult(False, [_failure(STUCK, run, volatile=volatile), _failure(FIXABLE, run, volatile=volatile)])

    initial = VerifyResult(False, [_failure(STUCK, 0, volatile=volatile), _failure(FIXABLE, 0, volatile=volatile)])
    return loop.run(
        _failure(STUCK, 0, volatile=volatile), _dag(), verify_callable=verify, initial_verify_result=initial
    )


def test_struck_out_failure_is_not_counted_again_after_a_reverify(tmp_path: Path):
    engine = _engine("strike-volatile")

    outcome = _run(tmp_path, "strike-volatile", volatile=True)

    assert engine.analyzed.count(STUCK) == 3
    assert engine.analyzed.count(FIXABLE) == 7
    assert engine.analyzed[:4] == [STUCK, STUCK, STUCK, FIXABLE]
    # Still a failure: ruling a violation out never turns the run green.
    assert outcome.status == "PARTIAL_SUCCESS"
    assert [v.failed_nodes for v in outcome.unrepairable_violations] == [[STUCK]]


def test_identical_message_is_not_retried_after_a_reverify_either(tmp_path: Path):
    """With an unchanging message the old counter kept its strikes, yet still
    spent one more attempt on the failure after every re-verify (6 of 10)."""
    engine = _engine("strike-stable")

    _run(tmp_path, "strike-stable", volatile=False)

    assert engine.analyzed.count(STUCK) == 3
    assert engine.analyzed.count(FIXABLE) == 7


def _named(case: str, reason: str = "AssertionError") -> VerificationFailureReport:
    return VerificationFailureReport(
        "verification_test_runtime", [STUCK], [f"1 failed\nFAILED {STUCK}::{case} - {reason}"], {}, "t"
    )


def test_strike_key_never_merges_two_different_failures():
    from codd.repair.loop import _strike_key

    # Same case, different run-to-run text: one failure.
    assert _strike_key(_failure(STUCK, 1)) == _strike_key(_failure(STUCK, 2))
    assert _strike_key(_named("test_a[x - y]", "boom 1")) == _strike_key(_named("test_a[x - y]", "boom 2"))
    # A different case in the same file is a different failure.
    assert _strike_key(_named("test_case")) != _strike_key(_named("test_other"))
    # A " - " inside the case's own parameters is part of its name.
    assert _strike_key(_named("test_a[card - declined]")) != _strike_key(_named("test_a[card - expired]"))
    # Output with no `FAILED <case>` line keeps the full message as its identity,
    # so nothing is merged that the previous key kept apart.
    for first, second in (
        ("exit 1: boom 1", "exit 1: boom 2"),
        ("--- FAIL: TestParse (0.01s)\nFAIL\texample/a\t0.01s", "--- FAIL: TestParse (0.01s)\nFAIL\texample/b\t0.01s"),
    ):
        one = VerificationFailureReport("test_command", [], [first], {}, "t")
        two = VerificationFailureReport("test_command", [], [second], {}, "t")
        assert _strike_key(one) != _strike_key(two)


def test_a_later_different_failure_in_the_same_file_is_still_repaired(tmp_path: Path):
    """After the stuck failure is ruled out, a different case failing in the same
    file must still reach the engine."""
    calls: list[str] = []

    class Engine(RepairEngine):
        def __init__(self, project_root: Path | None = None):
            self.case = ""

        def analyze(self, failure, dag):
            self.case = failure.error_messages[0].splitlines()[-1].split("::")[1].rsplit(" - ", 1)[0]
            calls.append(self.case)
            return RootCauseAnalysis("cause", ["src/app.py"], "full_file_replacement", 0.8, "t")

        def propose_fix(self, rca, file_contents, **kwargs):
            if self.case == "test_a[card - declined]":
                raise RepairFailed("no patch: this needs a person")
            return RepairProposal(
                [FilePatch("src/app.py", "full_file_replacement", "VALUE = 1\n")], "fix", 0.8, "t", "t"
            )

        def apply(self, proposal, *, dry_run: bool = False):
            return ApplyResult(True, ["src/app.py"], [], None)

    register_repair_engine("strike-distinct")(Engine)
    codd_dir = tmp_path / "codd"
    codd_dir.mkdir()
    (codd_dir / "codd.yaml").write_text(
        yaml.safe_dump({"repair": {"allow_auto": {"require_explicit_optin": True}}}), encoding="utf-8"
    )
    stuck, bridge, later = _named("test_a[card - declined]"), _failure(FIXABLE, 0), _named("test_a[card - expired]")
    results = iter([VerifyResult(False, [later]), VerifyResult(True)])
    loop = RepairLoop(
        RepairLoopConfig(max_attempts=10, approval_mode="auto", engine_name="strike-distinct"),
        tmp_path, repairability_classifier=_EverythingRepairable(), primary_picker=_FirstListed(),
    )

    outcome = loop.run(
        stuck, _dag(), verify_callable=lambda: next(results),
        initial_verify_result=VerifyResult(False, [stuck, bridge]),
    )

    assert calls == ["test_a[card - declined]"] * 3 + ["test_case", "test_a[card - expired]"]
    assert outcome.status == "REPAIR_SUCCESS"


def test_a_ruled_out_failure_stays_in_the_remaining_list_of_a_claim_terminal(tmp_path: Path):
    """Setting a failure aside must not erase it from the record: when the loop
    ends by handing a test back for re-derivation, the failure that was ruled out
    earlier and failed again is still reported as remaining."""

    class Engine(RepairEngine):
        def __init__(self, project_root: Path | None = None):
            self.case = ""

        def analyze(self, failure, dag):
            self.case = failure.error_messages[0].splitlines()[-1].split("::")[1].rsplit(" - ", 1)[0]
            return RootCauseAnalysis("cause", ["src/app.py"], "full_file_replacement", 0.8, "t")

        def propose_fix(self, rca, file_contents, **kwargs):
            if self.case in ("test_manual", "test_empty"):
                raise RepairFailed("no patch")
            if self.case == "test_claim":
                return RepairProposal([], "mistaken assertion", 1.0, "t", "t", test_defect_claim=[
                    {"file": "tests/test_claim.py", "assertion": "assert a == b", "reason": "contradicts the design"},
                ])
            return RepairProposal(
                [FilePatch("src/app.py", "full_file_replacement", "VALUE = 1\n")], "fix", 0.8, "t", "t"
            )

        def apply(self, proposal, *, dry_run: bool = False):
            return ApplyResult(True, ["src/app.py"], [], None)

    register_repair_engine("strike-claim")(Engine)
    codd_dir = tmp_path / "codd"
    codd_dir.mkdir()
    (codd_dir / "codd.yaml").write_text(
        yaml.safe_dump({"repair": {"allow_auto": {"require_explicit_optin": True}}}), encoding="utf-8"
    )
    manual_again = _named("test_manual", "boom 2")
    loop = RepairLoop(
        RepairLoopConfig(max_attempts=10, approval_mode="auto", engine_name="strike-claim"),
        tmp_path, repairability_classifier=_EverythingRepairable(), primary_picker=_FirstListed(),
    )

    outcome = loop.run(
        _named("test_manual", "boom 1"), _dag(),
        verify_callable=lambda: VerifyResult(False, [_named("test_empty"), _named("test_claim"), manual_again]),
        initial_verify_result=VerifyResult(False, [_named("test_manual", "boom 1"), _failure(FIXABLE, 0)]),
    )

    assert (outcome.status, outcome.reason) == ("REPAIR_FAILED", "TEST_DEFECT_CLAIM")
    assert manual_again in outcome.remaining_violations
