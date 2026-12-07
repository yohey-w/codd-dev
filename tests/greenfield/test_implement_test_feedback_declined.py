"""Handoff from a test helper to the owner of the failing test file."""

import json
from types import SimpleNamespace

import pytest

from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback_batch import CLAIM, use_real_tests
from .test_implement_test_feedback_w21b_review import B, C, HELPER, HELPER2, TEST, THIRD, fake, ref, revised, write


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


def write_decline(root, attempt, case, path):
    write(root, f".codd/implement-test-feedback/claims/1-{attempt}.json",
          json.dumps({"case": case, "path": path, "reason": "look in the reported caller"}))


def test_equal_fingerprints_do_not_redirect_another_origin_or_phase(tmp_path, monkeypatch):
    def edit(root, owner, scope):
        if owner == "a_helper":
            decline(root, TEST)
        elif owner == "b_teardown":
            write(root, HELPER2, "# revised\n")
        else:
            raise RuntimeError("AI command did not produce any file changes")

    fixture = fake(tmp_path, monkeypatch, [ref("a_helper", HELPER), ref("b_teardown", HELPER2),
                                          ref("author", TEST)],
                   lambda *_: ({B: "failed"}, HELPER_FAILURE), edit=edit)
    execute = engine._Feedback._execute_tests

    def with_teardown(self, *args, **kwargs):
        result, output = execute(self, *args, **kwargs)
        if not revised(fixture.root, HELPER2):
            [failure] = result.failures
            result.failures.append({**failure, "origin": HELPER2, "paths": [TEST, HELPER2],
                                    "phase": "teardown"})
        return result, output

    monkeypatch.setattr(engine._Feedback, "_execute_tests", with_teardown)
    [record] = fixture.drive(1)["rounds"]
    left, right = record["runs"][0]["fingerprints"][B]
    assert left == right
    assert decisions(record) == [("a_helper", "test", "declined"), ("b_teardown", "test", "accepted"),
                                 ("author", "test", "rejected")]
    assert [[(f["origin"], f["phase"]) for f in a["returned_failures"]] for a in record["attempts"]] == [
        [(HELPER, "call")], [(HELPER2, "teardown")], [(HELPER, "call")],
    ]


def test_late_ordinary_failure_keeps_its_turn(tmp_path, monkeypatch):
    direct = TEST + "::test_direct"
    late = False

    def outcomes(root, selected):
        cases = {B: "failed", C: "failed", direct: "failed" if late and not revised(root, TEST) else "passed"}
        return ({selected: cases[selected]} if selected else cases), {**HELPER_FAILURE, C: {"origin": HELPER2}}

    def edit(root, owner, scope):
        nonlocal late
        if owner == "a_helper":
            decline(root, TEST)
        elif owner == "b_helper":
            late = True
            write_decline(root, 2, C, "notes.txt")
        elif not revised(root, TEST) and late:
            write(root, TEST, (root / TEST).read_text() + "# revised\n")
        else:
            raise RuntimeError("AI command did not produce any file changes")

    fixture = fake(tmp_path, monkeypatch, [ref("a_helper", HELPER), ref("b_helper", HELPER2),
                                          ref("author", TEST)], outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert decisions(record) == [("a_helper", "test", "declined"), ("b_helper", "test", "declined"),
                                 ("author", "test", "accepted"), ("author", "test", "rejected")]
    _, _, ordinary, handoff = record["attempts"]
    assert [f["case"] for f in ordinary["returned_failures"]] == [direct]
    assert [f["case"] for f in handoff["returned_failures"]] == [B]
    assert revised(fixture.root, TEST)


def test_carried_decline_keeps_suite_after_helper_decision(tmp_path, monkeypatch):
    round_no = 0
    late = False

    def provision(root):
        nonlocal round_no
        round_no += 1

    def outcomes(root, selected):
        cases = {B: "failed", C: "failed" if late and not revised(root, THIRD) else "passed"}
        return ({selected: cases[selected]} if selected else cases), HELPER_FAILURE

    def edit(root, owner, scope):
        nonlocal late
        if owner == "helper":
            decline(root, TEST)
        elif owner == "author":
            late = round_no == 2
            raise RuntimeError("AI command did not produce any file changes")
        else:
            write(root, THIRD, (root / THIRD).read_text() + "# revised\n")

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST), ref("observer", THIRD)],
                   outcomes, provision=provision, edit=edit)
    _, second = fixture.drive(2)["rounds"]
    assert decisions(second) == [("author", "test", "rejected"), ("observer", "test", "accepted")]
    assert [(r["purpose"], r["cases"][C]) for r in second["runs"] if "case" not in r] == [
        ("round 2 suite", "passed"), ("suite after helper decision", "failed"), ("candidate suite", "passed"),
    ]


def test_interrupted_handoff_leaves_the_helper_route_open(tmp_path, monkeypatch):
    def outcomes(root, selected):
        return {B: "passed" if revised(root, HELPER) else "failed"}, HELPER_FAILURE

    def edit(root, owner, scope):
        if owner == "author":
            write(root, TEST, "unfinished edit\n")
            raise KeyboardInterrupt
        if (root / CLAIM).exists():
            write(root, HELPER, "# revised\n")
        else:
            decline(root, TEST)

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], outcomes, edit=edit)
    original_test = (fixture.root / TEST).read_text()
    with pytest.raises(KeyboardInterrupt):
        fixture.drive(3)
    assert (fixture.root / TEST).read_text() == "unfinished edit\n"
    first, second = fixture.drive(3, resume=True)["rounds"]
    assert first["attempts"][-1]["interrupted"]
    assert decisions(second) == [("helper", "test", "accepted")]
    assert second["stop"]
    assert (fixture.root / TEST).read_text() == original_test


@pytest.mark.parametrize("ordinary_count", [19, 20])
def test_multiple_declines_share_the_ordinary_isolation_limit(tmp_path, monkeypatch, ordinary_count):
    direct = [TEST + f"::test_direct_{number:02d}" for number in range(ordinary_count)]
    other = TEST + "::test_other_helper"

    def outcomes(root, selected):
        cases = dict.fromkeys([B, other, *direct], "failed")
        return ({selected: cases[selected]} if selected else cases), {**HELPER_FAILURE, other: {"origin": HELPER2}}

    def edit(root, owner, scope):
        if owner == "a_helper":
            decline(root, TEST)
        elif owner == "b_helper":
            write_decline(root, 2, other, TEST)
        else:
            raise RuntimeError("AI command did not produce any file changes")

    fixture = fake(tmp_path, monkeypatch, [ref("a_helper", HELPER), ref("b_helper", HELPER2),
                                          ref("author", TEST)], outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert len(record["claims"]) == 2
    assert record["isolated_by_owner"] == {"a_helper": 1, "b_helper": 1, "author": 20}
    author = [a for a in record["attempts"] if a["owner"] == "author"]
    assert [[f["case"] for f in a["returned_failures"]] for a in author] == (
        [direct, [B]] if ordinary_count == 19 else [direct]
    )
    assert not record.get("cases_outside_isolation_budget")


def test_decline_leaves_the_last_second_for_ordinary_screening(tmp_path, monkeypatch):
    clock = 0

    def outcomes(root, selected):
        nonlocal clock
        cases = {B: "failed", C: "failed"}
        if selected:
            clock += 29 if selected == B else 1
        return ({selected: cases[selected]} if selected else cases), HELPER_FAILURE

    def edit(root, owner, scope):
        if owner == "helper":
            decline(root, TEST)
        else:
            raise RuntimeError("AI command did not produce any file changes")

    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))
    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST), ref("observer", THIRD)],
                   outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert decisions(record) == [("helper", "test", "declined"), ("observer", "test", "rejected")]
    assert record["isolated_seconds"] == 30
    assert not record.get("cases_outside_isolation_budget")


def test_unreproduced_decline_does_not_create_an_unstable_test_request(tmp_path, monkeypatch):
    def outcomes(root, selected):
        status = "passed" if selected and (root / CLAIM).exists() else "failed"
        return {B: status}, HELPER_FAILURE

    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], outcomes,
                   edit=lambda root, owner, scope: decline(root, TEST))
    [record] = fixture.drive(1)["rounds"]
    assert decisions(record) == [("helper", "test", "declined")]
    assert record["isolated_by_owner"] == {"helper": 1, "author": 1}
    assert not record.get("unstable_observations")


def test_accepted_carried_decline_keeps_already_screened_helper_failure(tmp_path, monkeypatch):
    extra_case = TEST + "::test_other"
    round_no = 0

    def provision(root):
        nonlocal round_no
        round_no += 1

    def outcomes(root, selected):
        cases = {
            B: "passed" if revised(root, TEST) else "failed",
            extra_case: "passed" if revised(root, HELPER) else "failed",
        }
        return ({selected: cases[selected]} if selected else cases), {**HELPER_FAILURE, extra_case: {"origin": HELPER}}

    def edit(root, owner, scope):
        if owner == "helper" and round_no == 1:
            decline(root, TEST)
        elif owner == "author" and round_no == 1:
            raise RuntimeError("AI command did not produce any file changes")
        else:
            [path] = scope.names
            write(root, path, (root / path).read_text() + "\n# revised\n")

    run_tests = engine._Feedback.run_tests

    def exhaust_budget_after_screening(self, record, purpose, case=None, *args, **kwargs):
        result = run_tests(self, record, purpose, case, *args, **kwargs)
        if round_no == 2 and purpose == "isolate" and case == extra_case:
            record["isolated_seconds"] = self.timeout
        return result

    monkeypatch.setattr(engine._Feedback, "run_tests", exhaust_budget_after_screening)
    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], outcomes,
                   provision=provision, edit=edit)
    _, second = fixture.drive(2)["rounds"]
    assert decisions(second) == [("author", "test", "accepted"), ("helper", "test", "accepted")]
    assert [f["case"] for f in second["attempts"][1]["returned_failures"]] == [extra_case]
    assert second["isolated_by_owner"] == {"helper": 2}
    assert second["stop"]


def test_carried_decline_preserves_ordinary_detailed_replay(tmp_path, monkeypatch):
    direct = TEST + "::test_direct"
    round_no = 0
    replays = []

    def provision(root):
        nonlocal round_no
        round_no += 1

    def outcomes(root, selected):
        cases = {B: "failed", direct: "failed" if round_no == 2 else "passed"}
        return ({selected: cases[selected]} if selected else cases), HELPER_FAILURE

    def edit(root, owner, scope):
        if owner == "helper":
            decline(root, TEST)
        else:
            raise RuntimeError("AI command did not produce any file changes")

    def replay(self, record, failures):
        replays.append((record["number"], [f["case"] for f in failures]))
        return []

    monkeypatch.setattr(engine._Feedback, "replay_failure_details", replay)
    fixture = fake(tmp_path, monkeypatch, [ref("helper", HELPER), ref("author", TEST)], outcomes,
                   provision=provision, edit=edit)
    _, second = fixture.drive(2)["rounds"]
    assert decisions(second) == [("author", "test", "rejected"), ("author", "test", "rejected")]
    assert replays == [(2, [direct])]
