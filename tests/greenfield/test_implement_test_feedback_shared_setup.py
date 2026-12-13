"""A shared setup failure can pass when each test runs on its own."""

import pytest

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
        detail = f"setup error at line {number}\n" + "x" * 13000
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
    if reason == "already-handled":
        details[C] = failure
    elif reason == "accepted":
        details[C] = {"origin": HELPER2}

    def outcomes(root, selected):
        cases = dict.fromkeys(details, "failed")
        if reason == "accepted" and revised(root, HELPER2):
            cases[C] = "passed"
        if selected:
            status = "skipped" if reason == "not-passed" and selected == other else "passed"
            return {selected: cases[C] if selected == C else status}, details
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
