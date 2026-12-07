"""Handoff from a test helper to the owner of the failing test file."""

import json

import pytest

from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback_batch import CLAIM, use_real_tests
from .test_implement_test_feedback_w21b_review import B, HELPER, TEST, THIRD, fake, ref, revised, write


HELPER_FAILURE = {B: {"origin": HELPER, "paths": [TEST, HELPER]}}


def decline(root, path):
    write(root, CLAIM, json.dumps({"case": B, "path": str(path), "reason": "wrong input in the caller"}))


def decisions(record):
    return [(a["owner"], a["recipient"], a["decision"]) for a in record["attempts"]]


def test_decline_reaches_test_owner_in_same_round(tmp_path, monkeypatch):
    original = (
        "from checks.support.helper import lookup\n\n"
        "INDEX = 2\n\n"
        "def test_subject():\n"
        "    assert lookup(INDEX) == 'blue'\n\n"
        "def test_other():\n"
        "    assert lookup(INDEX) == 'blue'\n\n"
        "def test_passing():\n"
        "    assert lookup(0) == 'red'\n"
    )
    fixed = original.replace("INDEX = 2", "INDEX = 1")

    def edit(root, owner, scope):
        if owner == "helper":
            decline(root, root / TEST)
        else:
            assert scope.names == (TEST,)
            write(root, TEST, fixed)

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], None, edit=edit,
                   files={TEST: original, HELPER: "def lookup(index):\n    return ('red', 'blue')[index]\n"})
    use_real_tests(fixture, monkeypatch)
    [record] = fixture.drive(1)["rounds"]
    suites = [run for run in record["runs"] if "case" not in run]
    assert (decisions(record), suites[-1]["cases"][B]) == (
        [("helper", "test", "declined"), ("author", "test", "accepted")], "passed",
    )
    helper, author = record["attempts"]
    assert {f["origin"] for f in helper["returned_failures"]} == {HELPER}
    assert {f["case"] for f in helper["returned_failures"]} == {f"{TEST}::test_other", B}
    assert [f["case"] for f in author["returned_failures"]] == [B]
    assert (author["before"], author["after"], author["suite_after"]) == (2, 0, 0)
    assert suites[-1]["cases"][f"{TEST}::test_passing"] == "passed"
    assert [run["purpose"] for run in suites] == ["round 1 suite", "suite after helper decision", "candidate suite"]
    [route] = record["claims"]
    assert route == {"owner": "author", "recipient": "test", "case": B,
                     "fingerprint": author["returned_failures"][0]["fingerprint"],
                     "paths": [str(fixture.root / TEST)]}
    assert f"[implement test feedback] redirecting declined case {B} to test owner author" in fixture.messages
    assert (fixture.root / TEST).read_text() == fixed


@pytest.mark.parametrize("kind", ["other-test", "unrelated-path", "ambiguous", "self", "unowned"])
def test_decline_does_not_route_an_ineligible_path(tmp_path, monkeypatch, kind):
    tasks = [ref("helper", HELPER), ref("author", TEST), ref("other", THIRD)]
    path = {"other-test": THIRD, "unrelated-path": "notes.txt"}.get(kind, TEST)
    if kind == "ambiguous":
        tasks.append(ref("overlap", "checks/test_observer*.py"))
    elif kind == "self":
        tasks[:2] = [ref("helper", HELPER, TEST)]
    elif kind == "unowned":
        tasks.pop(1)

    fixture = fake(tmp_path, monkeypatch, tasks, lambda *_: ({B: "failed"}, HELPER_FAILURE),
                   edit=lambda root, owner, scope: decline(root, path), files={"notes.txt": "note"})
    [record] = fixture.drive(1)["rounds"]
    assert decisions(record) == [("helper", "test", "declined")]
    assert record["claims"] == []
    assert record["runs"][-1]["cases"][B] == "failed"


@pytest.mark.parametrize("resume", [False, True])
def test_decline_survives_subsequent_rounds(tmp_path, monkeypatch, resume):
    author_calls = 0

    def edit(root, owner, scope):
        nonlocal author_calls
        if owner == "helper":
            decline(root, TEST)
        else:
            author_calls += 1
            change = "# revised" if author_calls == 3 else "# does not fix the input"
            write(root, TEST, (root / TEST).read_text() + change + "\n")

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)],
                   lambda root, _: ({B: "passed" if revised(root, TEST) else "failed"}, HELPER_FAILURE), edit=edit)
    if resume:
        def interrupt_after_decline(self, record, purpose, *args, **kwargs):
            assert purpose != "candidate suite"
            if purpose == "suite after helper decision":
                raise KeyboardInterrupt
            return run_tests(self, record, purpose, *args, **kwargs)

        run_tests = engine._Feedback.run_tests
        with monkeypatch.context() as patch:
            patch.setattr(engine._Feedback, "run_tests", interrupt_after_decline)
            with pytest.raises(KeyboardInterrupt):
                fixture.drive(3)
        saved = json.loads((fixture.root / ".codd/review-session.json").read_text())
        assert [route["owner"] for route in saved["test_feedback"]["rounds"][0]["claims"]] == ["author"]

    first, second, third = fixture.drive(3, resume=resume)["rounds"]
    assert decisions(first) == [("helper", "test", "declined"), ("author", "test", "rejected")]
    assert decisions(second) == [("author", "test", "rejected")]
    assert decisions(third) == [("author", "test", "accepted")]
    assert first["claims"] == second["claims"] == third["claims"]
    assert second["attempts"][0]["reason"] == "owner's failures and errors did not decrease"
    assert revised(fixture.root, TEST)


@pytest.mark.parametrize("change", ["fingerprint", "ownership"])
def test_decline_reselects_owner_when_route_is_stale(tmp_path, monkeypatch, change):
    tasks = [ref("helper", HELPER), ref("author", TEST)]
    helper_calls = 0

    def edit(root, owner, scope):
        nonlocal helper_calls
        if owner == "helper":
            helper_calls += 1
            if helper_calls == 1:
                decline(root, TEST)

    def outcomes(root, selected):
        detail = "different failure" if change == "fingerprint" and (root / "new-run").exists() else "original failure"
        return {B: "failed"}, {B: {**HELPER_FAILURE[B], "detail": detail}}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    fixture.drive(1)
    if change == "fingerprint":
        write(fixture.root, "new-run", "")
    else:
        tasks.append(ref("overlap", TEST))
    first, second = fixture.drive(2, resume=True)["rounds"]
    assert decisions(first) == [("helper", "test", "declined"), ("author", "test", "rejected")]
    assert decisions(second) == [("helper", "test", "rejected")]
    assert not second.get("claims")


@pytest.mark.parametrize("change", ["suite-passes", "suite-fingerprint", "isolation-fingerprint"])
def test_decline_requires_the_same_failure_in_suite_and_isolation(tmp_path, monkeypatch, change):
    def outcomes(root, selected):
        after_decline = (root / CLAIM).exists()
        if after_decline and not selected and change == "suite-passes":
            return {B: "passed"}, {}
        changed = after_decline and change == ("isolation-fingerprint" if selected else "suite-fingerprint")
        detail = "different error" if changed else "original failure"
        return {B: "failed"}, {B: {**HELPER_FAILURE[B], "detail": detail}}

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], outcomes,
                   edit=lambda root, owner, scope: decline(root, TEST))
    [record] = fixture.drive(1)["rounds"]
    assert decisions(record) == [("helper", "test", "declined")]
    assert [route["owner"] for route in record["claims"]] == ["author"]
    isolated = {"helper": 1, "author": 1} if change == "isolation-fingerprint" else {"helper": 1}
    assert record["isolated_by_owner"] == isolated
    assert not any("redirecting declined case" in message for message in fixture.messages)


def test_repeated_case_only_returns_the_unclaimed_failure_to_helper(tmp_path, monkeypatch):
    def edit(root, owner, scope):
        if owner == "helper" and not (root / CLAIM).exists():
            decline(root, TEST)

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)],
                   lambda *_: ({B: "failed"}, HELPER_FAILURE), edit=edit)
    [first] = fixture.drive(1)["rounds"]
    [claim] = first["claims"]
    execute = engine._Feedback._execute_tests

    def with_another_report(self, *args, **kwargs):
        result, output = execute(self, *args, **kwargs)
        [failure] = result.failures
        result.failures.append({**failure, "detail": "another failure from the same frame"})
        return result, output

    monkeypatch.setattr(engine._Feedback, "_execute_tests", with_another_report)
    _, second = fixture.drive(2)["rounds"]
    author, helper = second["attempts"]
    assert (author["owner"], helper["owner"]) == ("author", "helper")
    assert [f["fingerprint"] for f in author["returned_failures"]] == [claim["fingerprint"]]
    fingerprints = set(second["runs"][0]["fingerprints"][B]) - {claim["fingerprint"]}
    assert len(fingerprints) == len(helper["returned_failures"]) == 1
    assert {f["fingerprint"] for f in helper["returned_failures"]} == fingerprints
