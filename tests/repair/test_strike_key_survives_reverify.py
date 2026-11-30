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


def test_a_different_failing_case_in_the_same_file_starts_its_own_strikes(tmp_path: Path):
    from codd.repair.loop import _strike_key

    first = _failure(STUCK, 1)
    again = _failure(STUCK, 2)
    other = VerificationFailureReport(
        "verification_test_runtime", [STUCK], [f"1 failed\nFAILED {STUCK}::test_other - AssertionError"], {}, "t"
    )
    unnamed = VerificationFailureReport("test_command", [], ["exit 1: boom 1"], {}, "t")
    unnamed_again = VerificationFailureReport("test_command", [], ["exit 1: boom 2"], {}, "t")

    assert _strike_key(first) == _strike_key(again)
    assert _strike_key(first) != _strike_key(other)
    # No named case: the full message identifies the failure, as before.
    assert _strike_key(unnamed) != _strike_key(unnamed_again)
