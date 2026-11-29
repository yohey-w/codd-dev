from unittest.mock import Mock

import pytest

from codd.dag import DAG
from codd.repair import loop as loop_module
from codd.repair.engine import RepairEngine
from codd.repair.loop import RepairLoop, RepairLoopConfig
from codd.repair.repairability_classifier import RepairabilityClassifier
from codd.repair.schema import (
    ApplyResult,
    FilePatch,
    RepairProposal,
    RootCauseAnalysis,
    VerificationFailureReport,
)
from codd.repair.verify_runner import VerificationFailure, VerificationResult


PER_NODE_CHECK = "verification_test_runtime"


def _unexpected_classification(_prompt):
    pytest.fail("AI classification must not be called")


@pytest.mark.parametrize(
    "failure_class",
    ["assertion_failure", "runtime_exception", "import_collection_error"],
)
@pytest.mark.parametrize("in_details", [False, True], ids=["top-level", "details"])
def test_attributed_per_node_failure_skips_ai(tmp_path, failure_class, in_details):
    if in_details:
        failure = VerificationFailure(
            PER_NODE_CHECK, PER_NODE_CHECK, "test failed", {"failure_class": failure_class}
        )
    else:
        failure = {"check_name": PER_NODE_CHECK, "failure_class": failure_class}

    classifier = RepairabilityClassifier(llm=_unexpected_classification, repo_path=tmp_path)
    result = classifier.classify([failure])

    assert result.repairable == [failure]
    assert result.pre_existing == []
    assert result.unrepairable == []


@pytest.mark.parametrize(
    ("check_name", "details"),
    [
        (PER_NODE_CHECK, {"failure_class": "unknown"}),
        (PER_NODE_CHECK, {"failure_class": "harness_contract_violation"}),
        (PER_NODE_CHECK, {}),
        ("node_completeness", {"failure_class": "assertion_failure"}),
    ],
    ids=["unknown", "harness-contract", "unclassified", "other-check"],
)
def test_other_failures_follow_changed_files_then_ai(tmp_path, monkeypatch, check_name, details):
    failure = {"check_name": check_name, "details": details}
    changed = dict(failure, id="changed", affected_files=["src/changed.py"])
    unchanged = dict(failure, id="unchanged", affected_files=["src/unchanged.py"])
    fake_llm = Mock(spec=_unexpected_classification, return_value='{"unchanged": "pre_existing"}')
    classifier = RepairabilityClassifier(llm=fake_llm, repo_path=tmp_path)
    monkeypatch.setattr(classifier, "_git_diff_files", lambda *_: {"src/changed.py"})

    result = classifier.classify([changed, unchanged], baseline_ref="base")

    assert result.repairable == [changed]
    assert result.pre_existing == [unchanged]
    assert result.unrepairable == []
    fake_llm.assert_called_once()


def test_per_node_environment_failure_is_rejected_before_changed_files(tmp_path, monkeypatch):
    failure = {
        "check_name": PER_NODE_CHECK,
        "details": {"failure_class": "environment_build_error"},
        "affected_files": ["src/changed.py"],
    }
    classifier = RepairabilityClassifier(llm=_unexpected_classification, repo_path=tmp_path)
    changed_files = Mock(return_value={"src/changed.py"})
    monkeypatch.setattr(classifier, "_git_diff_files", changed_files)

    result = classifier.classify([failure], baseline_ref="base")

    assert result.unrepairable == [failure]
    assert result.repairable == []
    assert result.pre_existing == []
    changed_files.assert_not_called()


@pytest.mark.parametrize("check_name", ["test_command", "typecheck_command"])
def test_command_failures_still_skip_ai_without_attribution(tmp_path, check_name):
    failure = {"check_name": check_name}
    classifier = RepairabilityClassifier(llm=_unexpected_classification, repo_path=tmp_path)

    assert classifier.classify([failure]).repairable == [failure]


def test_per_node_assertion_reaches_repair_proposal(tmp_path, monkeypatch):
    source = "src/value.py"
    message = "AssertionError: unexpected value"
    failure = VerificationFailure(
        PER_NODE_CHECK, PER_NODE_CHECK, message, {"failure_class": "assertion_failure"}
    )
    report = VerificationFailureReport(
        PER_NODE_CHECK, [], [message], {}, "t", failure_class="assertion_failure"
    )
    verify = Mock(side_effect=[
        VerificationResult(False, failures=[failure], failure=report, tests_executed=True),
        VerificationResult(True, tests_executed=True),
    ])
    initial = verify()

    engine = Mock(spec=RepairEngine)
    engine.analyze.return_value = RootCauseAnalysis("wrong value", [source], "full_file_replacement", 0.9, "t")
    engine.propose_fix.return_value = RepairProposal(
        [FilePatch(source, "full_file_replacement", "value = 1\n")], "correct value", 0.9, "t", "t"
    )
    engine.apply.return_value = ApplyResult(True, [source], [], None)
    monkeypatch.setattr(loop_module, "get_repair_engine", lambda _name: lambda **_: engine)

    fake_llm = Mock(spec=_unexpected_classification, return_value='{"verification_test_runtime": "unrepairable"}')
    config = RepairLoopConfig(
        max_attempts=1,
        approval_mode="auto",
        engine_name="stub",
        llm_client=fake_llm,
        repo_path=tmp_path,
        codd_yaml={"repair": {"allow_auto": {"require_explicit_optin": True}}},
    )
    outcome = RepairLoop(config, tmp_path).run(
        report, DAG(), verify_callable=verify, initial_verify_result=initial
    )

    assert (outcome.status, len(outcome.attempts)) == ("REPAIR_SUCCESS", 1), outcome.reason
    engine.propose_fix.assert_called_once()
    assert outcome.attempts[0].post_verify_passed is True
    fake_llm.assert_not_called()
