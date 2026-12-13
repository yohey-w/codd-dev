"""A shared setup failure can pass when each test runs on its own."""

from pathlib import Path

import pytest

from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback_w21b_review import (
    A, B, C, HELPER, HELPER2, REPAIR, TEST, THIRD, fake, ref, revised, write,
)


def test_last_round_returns_shared_setup_once_after_test_owners(tmp_path, monkeypatch):
    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        if revised(root, HELPER):
            return {A: "passed", B: "passed"}, {}
        number = len(fixture.record["test_feedback"]["rounds"])
        detail = f"setup error at line {number}\nE   " + "x" * 3000 + "\nRuntimeError: busy\n" + "y" * 11000
        failure = {"origin": HELPER, "phase": "setup", "detail": detail}
        return {A: "failed", B: "failed"}, {A: failure, B: failure}

    def edit(root, owner, scope):
        if owner != "helper":
            raise RuntimeError("AI command did not produce any file changes")
        assert scope.names == (HELPER,)
        write(root, HELPER, "# revised\n")

    fixture = fake(tmp_path, monkeypatch, [ref("first", REPAIR), ref("second", TEST), ref("helper", HELPER)],
                   outcomes, edit=edit)
    first, last = fixture.drive(2)["rounds"]
    assert [owner for owner, _ in fixture.prompts] == ["first", "second", "first", "second", "helper"]
    assert first["runs"][0]["fingerprints"] != last["runs"][0]["fingerprints"]
    attempt = last["attempts"][-1]
    assert attempt["decision"] == "accepted" and revised(fixture.root, HELPER)
    assert list(attempt["unstable_cases"]) == [A, B] and not attempt["returned_failures"]
    assert [run["purpose"] for run in last["runs"]] == (
        ["round 2 suite", "isolate", "isolate", "candidate suite"]
        + ["candidate unstable isolate"] * 6 + ["suite after helper decision"]
    )
    assert [run["case"] for run in last["runs"] if run["purpose"] == "candidate unstable isolate"] == (
        [A] * 3 + [B] * 3
    )
    prompt = fixture.prompts[-1][1]
    assert "setup error at line 2" in prompt[:2000]
    assert "RuntimeError: busy" in prompt[:2000]
    assert prompt.count("[Full failure evidence:") == 2
    assert attempt["unstable_cases"][A]["output"].splitlines()[-1] in prompt
    assert prompt.endswith("\n\n".join(
        f"{case}\nPassed in {obs['passed_in']}. Failed in {obs['failed_in']}."
        for case, obs in attempt["unstable_cases"].items()
    ))


@pytest.mark.parametrize("reason", [
    "one-file", "call", "teardown", "other-error", "other-helper", "mixed-origins", "competing",
    "unowned", "not-passed", "already-handled", "interrupted", "stale", "wrong-owner", "accepted",
    "rejected-edit",
])
def test_ineligible_shared_setup_is_not_returned(tmp_path, monkeypatch, reason):
    other = f"{REPAIR}::test_other" if reason == "one-file" else B
    tasks = [ref("first", REPAIR), ref("second", TEST), ref("third", THIRD)]
    if reason == "accepted":
        tasks.extend([ref("earlier", HELPER2), ref("helper", HELPER)])
    elif reason != "unowned":
        tasks.append(ref("helper", HELPER, HELPER2))
    if reason == "competing":
        tasks.append(ref("peer", HELPER))
    failure = {"origin": HELPER, "phase": "setup"}
    change = {
        "call": {"phase": "call"}, "teardown": {"phase": "teardown"},
        "other-error": {"detail": "different failure"}, "other-helper": {"origin": HELPER2},
        "mixed-origins": {"origins": [HELPER, HELPER2]},
    }.get(reason, {})
    details = {A: failure, other: failure | change}
    own_case = f"{HELPER2}::test_other"
    if reason == "already-handled":
        # Give the helper owner a reproducible failure in its own file. A
        # helper-origin failure would rerun the suite and stale both passes.
        details[own_case] = {"origin": HELPER2}
    elif reason == "accepted":
        details[C] = {"origin": HELPER2}

    def outcomes(root, selected):
        cases = dict.fromkeys(details, "failed")
        if reason == "accepted" and revised(root, HELPER2):
            cases[C] = "passed"
        if selected:
            status = "skipped" if reason == "not-passed" and selected == other else "passed"
            return {selected: cases[selected] if selected in (C, own_case) else status}, details
        return cases, details

    def edit(root, owner, scope):
        if owner == "earlier" or (reason == "rejected-edit" and owner == "first"):
            [path] = scope.names
            write(root, path, (root / path).read_text() + "# revised\n")
            return
        if reason in ("stale", "wrong-owner"):
            observation = fixture.record["test_feedback"]["rounds"][-1]["unstable_observations"][-1]
            observation.update({"failed_in": "previous suite"} if reason == "stale" else {"failure_owner": "third"})
        raise RuntimeError("AI command did not produce any file changes")

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    if reason == "interrupted":
        fixture.record["test_feedback"]["rounds"].append({
            "number": 1, "done": True, "stop": False,
            "attempts": [{"owner": "helper", "decision": "rejected", "interrupted": True}],
        })
    record = fixture.drive(2 if reason == "interrupted" else 1)["rounds"][-1]
    if reason == "accepted":
        assert record["attempts"][0]["decision"] == "accepted"
    assert [a["owner"] for a in record["attempts"] if a["owner"] == "helper"] == (
        ["helper"] if reason == "already-handled" else []
    )


@pytest.mark.parametrize("reason", [
    "limit", "previous-acceptance", "already-returned", "interrupted", "recipient-interrupted",
    "competing", "unowned", "undeclared", "different-owner",
])
def test_shared_setup_selection_with_observed_cases(tmp_path, reason):
    # Start with evidence already delivered to both test owners. Otherwise
    # e.g. competing helper claims prevent screening before selection runs.
    cases = [A, *(f"{B}[{i}]" for i in range(20))]
    suite = engine._Suite(dict.fromkeys(cases, "failed"), run_label="current suite")
    attempts = []
    for owner, path, group in (("first", REPAIR, cases[:1]), ("second", TEST, cases[1:])):
        observations = {}
        for case in group:
            suite.failures.append(dict(case=case, file=path, origin=HELPER, phase="setup", detail="busy"))
            observations[case] = dict(case=case, file=path, failure_owner="helper",
                                      failed_in=suite.run_label, passed_in="run (isolate)")
        attempts.append(dict(owner=owner, decision="rejected", no_changes=True, unstable_cases=observations))
    prior, current = {"attempts": []}, {"attempts": attempts}
    state = {"rounds": [prior, current], "ignored": [], "environment_paths": []}
    feedback = engine._Feedback(None, tmp_path, [], state, {}, {}, None, (Path("checks"),), [], ())
    feedback.declared = {owner: engine.DeclaredOutputs(tmp_path, [path]) for owner, path in (
        ("first", REPAIR), ("second", TEST), ("helper", HELPER),
    )}
    feedback.outputs = feedback.declared.copy()
    interrupted = set()
    if reason == "already-returned":
        prior["attempts"].append(dict(owner="helper", decision="rejected", shared_setup="busy"))
    elif reason == "previous-acceptance":
        prior["attempts"].append(dict(owner="helper", decision="accepted"))
    elif reason == "interrupted":
        interrupted.add("helper")
    elif reason == "recipient-interrupted":
        interrupted.add("first")
    elif reason == "competing":
        feedback.outputs["peer"] = feedback.outputs["helper"]
    elif reason == "unowned":
        del feedback.outputs["helper"]
    elif reason == "undeclared":
        feedback.declared["helper"] = engine.DeclaredOutputs(tmp_path, [HELPER2])
    elif reason == "different-owner":
        feedback.declared["peer"] = feedback.outputs["peer"] = feedback.outputs.pop("helper")
    selection = feedback.shared_setup_failure(current, suite, interrupted)
    if reason in ("limit", "previous-acceptance"):
        assert selection and selection[0] == "helper" and list(selection[2]) == cases[:20]
    else:
        assert selection is None


def shared_project(tmp_path, monkeypatch, changed, *, before="", after="# revised\n", extra=None,
                   baseline=None):
    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        if revised(root, HELPER):
            return changed(), {}
        cases = baseline or {A: "failed", B: "failed"}
        return cases, dict.fromkeys(cases, {"phase": "setup", "origin": HELPER})

    def edit(root, owner, scope):
        if owner != "helper" or after is None:
            raise RuntimeError("AI command did not produce any file changes")
        write(root, HELPER, after)
        if extra:
            extra(root, scope)

    tasks = [ref("first", REPAIR), ref("second", TEST), ref("helper", HELPER)]
    return fake(tmp_path, monkeypatch, tasks, outcomes, files={HELPER: before}, edit=edit)


@pytest.mark.parametrize("status", [None, "skipped"])
@pytest.mark.parametrize("on_rerun", [False, True])
def test_shared_setup_keeps_cases_outside_isolation_budget(tmp_path, monkeypatch, status, on_rerun):
    cases = [A, *(f"{B}[{i}]" for i in range(20))]
    original = {**dict.fromkeys(cases, "failed"), C: "skipped"}
    passed = dict.fromkeys(original, "passed")
    changed = passed.copy()
    if status is None:
        del changed[cases[-1]]
        changed[C + "[new]"] = "passed"  # unchanged count, different identity
    else:
        changed[cases[-1]] = status  # unchanged number of skips
    suites = iter([passed, changed] if on_rerun else [changed])
    fixture = shared_project(tmp_path, monkeypatch, lambda: next(suites, changed), baseline=original)
    [record] = fixture.drive(1)["rounds"]
    assert record["cases_outside_isolation_budget"] == [cases[-1]]
    attempt = record["attempts"][-1]
    assert attempt["decision"] == "rejected" and cases[-1] in attempt["reason"]
    assert cases[-1] not in attempt["unstable_cases"]
    assert not revised(fixture.root, HELPER) and not record["stop"]


def test_shared_setup_accepts_a_test_that_was_already_skipped(tmp_path, monkeypatch):
    original = {A: "failed", B: "failed", C: "skipped"}
    fixed = {A: "passed", B: "passed", C: "skipped"}
    fixture = shared_project(tmp_path, monkeypatch, lambda: fixed, baseline=original)
    [record] = fixture.drive(1)["rounds"]
    attempt = record["attempts"][-1]
    assert attempt["owner"] == "helper" and attempt["decision"] == "accepted"
    assert revised(fixture.root, HELPER)


@pytest.mark.parametrize("replacement", [
    "assert active is not None", "if not active:\n    assert not active",
    "try:\n    assert not active\nexcept AssertionError:\n    pass", "lost-call",
])
def test_shared_setup_checks_changed_helper(tmp_path, monkeypatch, replacement):
    original = "assert not active\nobserver.assert_complete()\n"
    after = original.replace("observer.assert_complete()", "") if replacement == "lost-call" else (
        original.replace("assert not active", replacement)
    )
    fixture = shared_project(tmp_path, monkeypatch, lambda: {A: "passed", B: "passed"},
                             before=original, after=after + "# revised\n")
    [record] = fixture.drive(1)["rounds"]
    attempt = record["attempts"][-1]
    assert attempt["decision"] == "rejected" and "assertions changed" in attempt["reason"]
    assert (fixture.root / HELPER).read_text() == original


@pytest.mark.parametrize("pause", [None, "before", "after"])
@pytest.mark.parametrize("repeats", [False, True])
def test_shared_setup_rolls_back_repeated_suite_regression(tmp_path, monkeypatch, repeats, pause):
    original = {A: "failed", B: "failed", C: "passed"}
    candidate = {A: "passed", B: "passed", C: "failed"}
    passed = dict.fromkeys(original, "passed")
    suites = iter([candidate, candidate if repeats else passed])
    fixture = shared_project(tmp_path, monkeypatch, lambda: next(suites, passed), baseline=original)
    if pause:
        rerun = engine._Feedback.after_helper_decision

        def interrupt(self, record, **kwargs):
            if pause == "after":
                rerun(self, record, **kwargs)
            raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "after_helper_decision", interrupt)
            fixture.drive(1)
    [record] = fixture.drive(1, resume=bool(pause))["rounds"]
    attempt = record["attempts"][-1]
    assert [run["case"] for run in record["runs"] if run["purpose"] == "candidate isolate"] == [C]
    assert sum(run["purpose"] == "suite after helper decision" for run in record["runs"]) == 1
    assert [owner for owner, _ in fixture.prompts] == ["first", "second", "helper"]
    assert attempt["decision"] == ("rejected" if repeats else "accepted")
    assert revised(fixture.root, HELPER) == (not repeats)
    assert ("kept_attempt" in record) == (not repeats)
    if repeats:
        assert C in attempt["reason"]


@pytest.mark.parametrize("pause", ["after-owners", "before-dispatch", "after-rejection"])
def test_shared_setup_resumes_once(tmp_path, monkeypatch, pause):
    after = None if pause == "after-rejection" else "# revised\n"
    fixture = shared_project(tmp_path, monkeypatch, lambda: {A: "passed", B: "passed"}, after=after)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        attempts = self.state["rounds"][-1]["attempts"]
        decision = "started" if pause == "before-dispatch" else "rejected"
        if len(attempts) == (2 if pause == "after-owners" else 3) and attempts[-1]["decision"] == decision:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    state = fixture.drive(2 if pause == "after-rejection" else 1, resume=True)
    assert [owner for owner, _ in fixture.prompts].count("helper") == 1
    [attempt] = [a for record in state["rounds"] for a in record["attempts"] if a.get("shared_setup")]
    assert attempt["decision"] == ("rejected" if after is None else "accepted")
    assert revised(fixture.root, HELPER) == (after is not None)
    if pause == "after-owners":
        assert not state["pending_unstable"]
        assert all(o["failed_in"] == "round 1 run 4 (round 1 suite)" for o in attempt["unstable_cases"].values())


def test_shared_setup_cannot_edit_a_previous_undeclared_write(tmp_path, monkeypatch):
    monkeypatch.setattr(engine, "recorded_test_writers", lambda *args, **kwargs: {THIRD: "helper"})
    scopes = []

    def extra(root, scope):
        scopes.append((scope.names, scope.allows(Path(THIRD))))
        write(root, THIRD, "# revised\n")

    fixture = shared_project(tmp_path, monkeypatch, lambda: {A: "passed", B: "passed"}, extra=extra)
    [record] = fixture.drive(1)["rounds"]
    assert scopes == [((HELPER,), False)]
    attempt = record["attempts"][-1]
    assert attempt["decision"] == "rejected" and "outside declared outputs" in attempt["reason"]
    assert not revised(fixture.root, THIRD) and not revised(fixture.root, HELPER)
