"""Scheduling regressions for repeated setup failures in a single suite."""

import json
from dataclasses import replace
from types import SimpleNamespace

import pytest

from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback_batch import use_real_tests
from .test_implement_test_feedback_w21b_review import (
    A, B, C, HELPER, HELPER2, REPAIR, RUNTIME, SOURCE, TEST, THIRD, fake, ref, revised, write,
)


SETUP = {"phase": "setup", "origin": HELPER, "detail": "Archive is already open"}
TASKS = [ref("archive", HELPER), ref("index", REPAIR), ref("reader", TEST), ref("writer", THIRD)]


def no_edit(root, owner, scope):
    raise RuntimeError("AI command did not produce any file changes")


def isolates(record):
    return [run["case"] for run in record["runs"] if run["purpose"] == "isolate"]


@pytest.mark.parametrize(("slow_index", "changed_phase"), [(1, ()), (17, (7, 9))])
def test_slow_duplicate_does_not_hide_other_failure_or_three_test_owners(
    tmp_path, monkeypatch, slow_index, changed_phase,
):
    totals = "checks/test_totals.py"
    other = totals + "::test_size"
    groups = [[f"{case}[{i}]" for i in range(size)] for case, size in ((A, 4), (B, 7), (C, 10))]
    cases = [case for group in groups for case in group]
    first = [group[0] for group in groups]
    slow = cases[slow_index]
    repeats = [case for case in cases[:slow_index] if case not in first]
    changed = {cases[i] for i in changed_phase}
    passes = [*first, *(case for case in repeats if case not in changed)]
    clock = 0
    before_slow = []
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if not selected:
            return dict.fromkeys([other, *cases], "failed"), dict.fromkeys(cases, SETUP)
        if selected == slow:
            before_slow.append(len(fixture.prompts))
            clock += 30
        if selected == slow or selected in changed:
            # The archive opened this time. A different failure during the
            # actual read is not a reproduction of the setup failure.
            return {selected: "failed"}, {selected: {"detail": "Invalid checksum"}}
        return {selected: "failed" if selected == other else "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, [*TASKS, ref("totals", totals)], outcomes,
                   files={totals: "def test_size():\n    assert True\n"}, edit=no_edit)
    early, last = fixture.drive(2)["rounds"]
    assert before_slow == [4, 8]
    for record in (early, last):
        assert [a["owner"] for a in record["attempts"]] == (
            ["totals", "index", "reader", "writer"] + (["archive"] if record is last else [])
        )
        assert isolates(record) == [*first, other, *repeats, slow]
        assert record["isolated_by_owner"] == {"archive": len(repeats) + 4, "totals": 1}
        assert record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
        assert record["cases_outside_isolation_budget"] == sorted(set(cases) - {*first, *repeats, slow})
        assert record["passed_in_isolation"] == len(passes)
        assert [o["case"] for o in record["unstable_observations"]] == passes
        assert [f["case"] for f in record["attempts"][0]["returned_failures"]] == [other]
        for attempt, group in zip(record["attempts"][1:4], groups, strict=True):
            # Later observations can reach the regular owner next round, but
            # only the fresh passes can support this round's shared return.
            expected = {group[0]} if record is early else set(group).intersection(passes)
            assert set(attempt["unstable_cases"]) == expected
            assert attempt["no_changes"] and not attempt["returned_failures"]
        assert not record["stop"]
    shared = last["attempts"][-1]
    assert shared["shared_setup"] and list(shared["unstable_cases"]) == first
    assert all(o["failed_in"] == "round 2 run 1 (round 2 suite)" for o in shared["unstable_cases"].values())


@pytest.mark.parametrize("timeout_at", [C, THIRD + "::test_length"])
def test_timeout_keeps_only_real_passes_and_the_full_helper_verification(tmp_path, monkeypatch, timeout_at):
    other = THIRD + "::test_length"
    direct = REPAIR + "::test_checksum"
    setup = [A, A + "[more]", B, C]
    cases = [*setup, other, direct]
    passed = [A, B] if timeout_at == C else [A, B, C]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))
    execute = engine._Feedback._execute_tests

    def run(self, case, timeout, *args, **kwargs):
        nonlocal clock
        if case == timeout_at and not revised(self.root, HELPER):
            clock += timeout
            return engine._Suite(unavailable="command exceeded budget", timed_out=True), ""
        return execute(self, case, timeout, *args, **kwargs)

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(cases, "passed" if revised(root, HELPER) else "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        if owner != "archive":
            return no_edit(root, owner, scope)
        write(root, HELPER, "# revised\n")

    monkeypatch.setattr(engine._Feedback, "_execute_tests", run)
    tasks = [ref("archive", HELPER), ref("z", REPAIR), ref("reader", TEST), ref("first", THIRD)]
    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [*passed, timeout_at]
    assert record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
    assert record["cases_outside_isolation_budget"] == sorted(set(cases) - {*passed, timeout_at})
    assert record["passed_cases"] == passed
    assert [a["owner"] for a in record["attempts"]] == (
        (["first"] if C in passed else []) + ["z", "reader", "archive"]
    )
    assert all(not a["returned_failures"] for a in record["attempts"])
    helper = record["attempts"][-1]
    assert helper["decision"] == "accepted" and list(helper["unstable_cases"]) == passed
    assert [r["case"] for r in record["runs"] if r["purpose"] == "candidate unstable isolate"] == [
        case for case in passed for _ in range(3)
    ]
    assert [r["purpose"] for r in record["runs"] if "case" not in r] == [
        "round 1 suite", "candidate suite", "suite after helper decision",
    ]


def test_remainder_keeps_the_original_window_and_is_not_assumed_to_pass(tmp_path, monkeypatch):
    extra = [f"{A}[part{i}]" for i in range(19)]
    setup = [A, *extra[:3], B, *extra[3:], C]
    direct = REPAIR + "::test_checksum"
    tasks = [ref("archive", HELPER), ref("formats", REPAIR, TEST), ref("writer", THIRD)]

    def outcomes(root, selected):
        if not selected:
            return dict.fromkeys([*setup, direct], "failed"), dict.fromkeys(setup, SETUP)
        if selected in (A, B, extra[0]):
            return {selected: "passed"}, {}
        return {selected: "failed"}, {selected: {"phase": "call", "origin": HELPER}} if selected != direct else {}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [A, B, direct, *extra[:18]]
    assert record["isolated_by_owner"] == {"archive": 20, "formats": 1}
    assert record["cases_outside_isolation_budget"] == sorted([extra[-1], C])
    assert record["passed_cases"] == [A, B, extra[0]]
    formats, archive = record["attempts"]
    assert formats["owner"] == "formats" and list(formats["unstable_cases"]) == [A, B]
    assert [f["case"] for f in formats["returned_failures"]] == [direct]
    # The later pass was never presented to its test owner for a decision.
    assert archive["shared_setup"] and list(archive["unstable_cases"]) == [A, B]
    assert not archive["returned_failures"]


@pytest.mark.parametrize("reason", [
    "one-file", "call", "teardown", "other-error", "other-fingerprint", "other-helper", "mixed-origins",
    "second-report", "test-is-origin", "unowned", "competing", "outside-test-tree",
])
def test_only_an_unambiguous_shared_setup_changes_order(tmp_path, monkeypatch, reason):
    tasks = [ref("archive", HELPER, HELPER2), ref("index", REPAIR), ref("writer", THIRD)]
    if reason != "unowned":
        tasks.append(ref("reader", TEST))
    if reason == "competing":
        tasks.append(ref("peer", TEST))
    other = {"one-file": A + "[last]", "test-is-origin": HELPER + "::test_open"}.get(reason, B)
    change = {
        "other-error": {"detail": SETUP["detail"] + " for writing"},
        "other-fingerprint": {"fingerprint": "different cause"},
        "other-helper": {"origin": HELPER2},
        "mixed-origins": {"origins": [HELPER, HELPER2]},
        "outside-test-tree": {"paths": [HELPER, "src/storage.py"]},
    }.get(reason, {})
    failure = SETUP | {"phase": reason} if reason in ("call", "teardown") else SETUP
    repeat = A + "[another]"
    details = {A: failure, repeat: failure, other: failure | change, C: {}}

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(details, "failed"), details

    if reason == "second-report":
        execute = engine._Feedback._execute_tests

        def with_teardown(self, case, *args, **kwargs):
            suite, output = execute(self, case, *args, **kwargs)
            if not case:
                suite.failures.append({**suite.failures[2], "phase": "teardown"})
            return suite, output

        monkeypatch.setattr(engine._Feedback, "_execute_tests", with_teardown)
    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == ([A, repeat, C] if reason == "outside-test-tree" else list(details))
    assert all("shared_setup" not in a for a in record["attempts"])


def test_reproducing_helper_keeps_its_single_turn_and_recheck(tmp_path, monkeypatch):
    repeat = A + "[another]"
    setup = [A, repeat, B]

    def outcomes(root, selected):
        cases = dict.fromkeys([*setup, C], "failed")
        return ({selected: "failed"} if selected else cases), dict.fromkeys(setup, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [A, B, repeat, C]
    assert [a["owner"] for a in record["attempts"]] == ["archive", "writer"]
    helper, writer = record["attempts"]
    assert [f["case"] for f in helper["returned_failures"]] == [A, B, repeat]
    assert [f["case"] for f in writer["returned_failures"]] == [C]
    assert [r["purpose"] for r in record["runs"] if "case" not in r] == [
        "round 1 suite", "suite after helper decision",
    ]
    assert not record.get("unstable_observations")


def test_reproduced_helper_fix_supersedes_other_files_earlier_pass(tmp_path, monkeypatch):
    setup = [A, A + "[more]", B]

    def outcomes(root, selected):
        cases = dict.fromkeys(setup, "passed" if revised(root, HELPER) else "failed")
        if selected == A:
            return {A: "passed"}, {}
        return ({selected: cases[selected]} if selected else cases), dict.fromkeys(setup, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [A, B, setup[1]]
    assert [o["case"] for o in record["unstable_observations"]] == [A]
    [helper] = record["attempts"]
    assert helper["owner"] == "archive" and helper["decision"] == "accepted"
    assert [f["case"] for f in helper["returned_failures"]] == [B, setup[1]]
    assert record["runs"][-1]["purpose"] == "suite after helper decision" and record["stop"]


def test_helper_owning_one_test_does_not_block_an_independent_owner(tmp_path, monkeypatch):
    repeat = A + "[more]"
    tasks = [ref("archive", HELPER, REPAIR), ref("reader", TEST), ref("writer", THIRD)]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if not selected:
            return dict.fromkeys([A, repeat, B, C], "failed"), dict.fromkeys([A, repeat, B], SETUP)
        if selected == repeat:
            clock += 30
        return {selected: "failed" if selected == C else "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [A, B, C, repeat]
    assert sorted(a["owner"] for a in record["attempts"]) == ["archive", "reader", "writer"]
    [archive] = [a for a in record["attempts"] if a["owner"] == "archive"]
    assert A in archive["unstable_cases"] and not archive.get("shared_setup")


@pytest.mark.parametrize("decision", ["accepted", "resume-accepted", "reprovision", "rejected"])
def test_new_suite_replaces_the_deferred_work(tmp_path, monkeypatch, decision):
    repeat = A + "[more]"
    accepted = decision in ("accepted", "resume-accepted")

    def provision(root):
        if not (root / RUNTIME).exists():
            write(root, RUNTIME, "new")

    def outcomes(root, selected):
        changed = revised(root, THIRD) or (root / RUNTIME).read_text() == "new"
        if changed:
            # A now fails in its own test body. Neither the setup grouping
            # nor the earlier isolated passes describe this suite.
            cases = {A: "failed", repeat: "passed", B: "passed", C: "passed"}
            return ({selected: cases[selected]} if selected else cases), {A: {"detail": "Bad index"}}
        if selected:
            return {selected: "passed" if selected in (A, B) else "failed"}, {repeat: SETUP}
        return dict.fromkeys([A, repeat, B, C], "failed"), dict.fromkeys([A, repeat, B], SETUP)

    def edit(root, owner, scope):
        if owner != "writer":
            return no_edit(root, owner, scope)
        if decision == "reprovision":
            write(root, RUNTIME, "modified")
        elif accepted:
            write(root, THIRD, (root / THIRD).read_text() + "# revised\n")
        else:
            write(root, THIRD, "# deleted test\n")

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit, provision=provision, files={RUNTIME: "old"})
    if decision == "resume-accepted":
        emit = engine._Feedback.emit

        def pause(self, message):
            emit(self, message)
            if message.startswith("writer: accepted"):
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "emit", pause)
            fixture.drive(1)
    [record] = fixture.drive(1, resume=decision == "resume-accepted")["rounds"]
    attempts = record["attempts"]
    assert attempts[0]["owner"] == "writer"
    assert attempts[0]["decision"] == ("accepted" if accepted else "rejected")
    if decision == "rejected":
        assert isolates(record) == [A, B, C, repeat]
        assert [a["owner"] for a in attempts] == ["writer", "index", "reader", "archive"]
        assert [f["case"] for f in attempts[-1]["returned_failures"]] == [repeat]
        assert "shared_setup" not in attempts[-1]
        assert "deleted test" not in (fixture.root / THIRD).read_text()
    else:
        assert isolates(record) == [A, B, C, A]
        assert [a["owner"] for a in attempts] == ["writer", "index"]
        assert [f["case"] for f in attempts[1]["returned_failures"]] == [A]
        assert "unstable_cases" not in attempts[1]


def test_claim_has_priority_over_pending_observations_and_repeats(tmp_path, monkeypatch):
    repeat = A + "[more]"
    tasks = [*TASKS[:-1], replace(TASKS[-1], dependencies=("storage",)), ref("storage", SOURCE)]

    def outcomes(root, selected):
        if selected:
            return {selected: "failed" if selected == C else "passed"}, {}
        return dict.fromkeys([A, repeat, B, C], "failed"), dict.fromkeys([A, repeat, B], SETUP)

    def edit(root, owner, scope):
        if owner == "writer":
            write(root, f"{engine.CLAIM_DIRECTORY}/1-1.json",
                  json.dumps({"case": C, "path": SOURCE, "reason": "size mismatch"}))
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert [a["owner"] for a in record["attempts"]] == ["writer", "storage", "index", "reader", "archive"]
    assert record["attempts"][1]["recipient"] == "body"
    assert isolates(record) == [A, B, C, C, repeat]


def test_resume_uses_fresh_passes_and_does_not_repeat_owners(tmp_path, monkeypatch):
    repeat = A + "[more]"
    setup = [A, repeat, B]

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    run_tests = engine._Feedback.run_tests

    def interrupt(self, record, purpose, case=None, *args, **kwargs):
        if case == repeat and purpose == "isolate":
            raise KeyboardInterrupt
        return run_tests(self, record, purpose, case, *args, **kwargs)

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "run_tests", interrupt)
        fixture.drive(1)
    assert [owner for owner, _ in fixture.prompts] == ["index", "reader"]
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert [owner for owner, _ in fixture.prompts] == ["index", "reader", "archive"]
    assert isolates(record) == [A, B, A, B, repeat]
    shared = record["attempts"][-1]
    assert list(shared["unstable_cases"]) == [A, B]
    assert all(o["failed_in"] == "round 1 run 4 (round 1 suite)" for o in shared["unstable_cases"].values())


@pytest.mark.parametrize("resume", [False, True])
def test_new_observation_reaches_an_owner_whose_earlier_failure_did_not_reproduce(tmp_path, monkeypatch, resume):
    tasks = [ref("first", HELPER2, REPAIR), ref("second", HELPER), ref("reader", TEST), ref("writer", THIRD)]
    repeat = A + "[more]"
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if not selected:
            return dict.fromkeys([C, A, repeat, B], "failed"), {
                C: {"origin": HELPER2}, A: SETUP, repeat: SETUP, B: SETUP,
            }
        if selected == C:
            return {C: "failed"}, {C: {"origin": HELPER2, "phase": "teardown"}}
        if selected == B:
            clock += 30
        return {selected: "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    if resume:
        emit = engine._Feedback.emit

        def pause(self, message):
            emit(self, message)
            if message == "isolation time budget exhausted":
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "emit", pause)
            fixture.drive(1)
    [record] = fixture.drive(1, resume=resume)["rounds"]
    assert isolates(record) == [C, A, B]
    assert record["cases_outside_isolation_budget"] == [repeat]
    # On restart there is no budget for fresh passes in the new full suite.
    expected = ["first", "reader"] if resume else ["first", "reader", "second"]
    assert [a["owner"] for a in record["attempts"]] == expected
    assert list(record["attempts"][0]["unstable_cases"]) == [A]
    if not resume:
        assert list(record["attempts"][-1]["unstable_cases"]) == [A, B]
    assert not any(a["returned_failures"] for a in record["attempts"])


def test_real_suite_accepts_owner_fix_that_releases_the_archive(tmp_path, monkeypatch):
    count = "checks/test_count.py"
    helper = """\
import pytest

opened = False
entries = ("notes", "photos")

@pytest.fixture
def archive():
    if opened:
        raise RuntimeError("Archive is already open")
    return entries
"""
    original = """\
from checks.support import helper

def test_size():
    helper.opened = True
    total = len(helper.entries[:1])
    assert total == 2
"""
    fixed = original.replace("len(helper.entries[:1])", "len(helper.entries)\n    helper.opened = False")
    read = "from checks.support.helper import archive\n\ndef test_subject(archive):\n    assert 'notes' in archive\n"
    files = {
        count: original, HELPER: helper, REPAIR: read,
        TEST: read + "\ndef test_photo(archive):\n    assert 'photos' in archive\n",
    }

    def edit(root, owner, scope):
        if owner == "counter":
            write(root, count, fixed)
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, [*TASKS, ref("counter", count)], None, files=files, edit=edit)
    use_real_tests(fixture, monkeypatch)
    [record] = fixture.drive(1)["rounds"]
    assert record["runs"][0]["failures_and_errors"] == 4
    assert isolates(record) == [B, A, count + "::test_size"]
    [attempt] = record["attempts"]
    assert (attempt["owner"], attempt["decision"]) == ("counter", "accepted")
    assert (attempt["suite_after"], attempt["isolated_after"]) == (0, 0)
    assert record["stop"] and (fixture.root / count).read_text() == fixed


def candidate_isolates(record):
    return [r["case"] for r in record["runs"] if r["purpose"] == "candidate unstable isolate"]


@pytest.mark.parametrize("multiple_files", [False, True])
@pytest.mark.parametrize("proposal", ["weaker", "suite", "third-isolate", "complete"])
def test_test_owner_verifies_later_passes_on_the_proposed_tree(tmp_path, monkeypatch, multiple_files, proposal):
    late = REPAIR + "::test_price"
    direct = REPAIR + "::test_quantity"
    original = (
        "def test_subject():\n    assert True\n\n"
        "def test_price():\n    assert price == 5\n\n"
        "def test_quantity():\n    assert quantity == 2\n"
    )
    candidate = original + "# revised\n"
    if proposal == "weaker":
        candidate = candidate.replace("price == 5", "price in (4, 5)")
    tasks = [ref("orders", REPAIR, TEST)] if multiple_files else [ref("orders", REPAIR), ref("sales", TEST)]
    setup = [A, late, B]
    cases = [*setup, direct] if multiple_files else setup
    original_runs, proposed_runs = [], []

    def outcomes(root, selected):
        if revised(root, REPAIR):
            if selected:
                proposed_runs.append(selected)
                fails = proposal == "third-isolate" and selected == late and proposed_runs.count(late) == 3
                return {selected: "failed" if fails else "passed"}, {}
            results = dict.fromkeys(cases, "passed")
            if proposal == "suite":
                results[late] = "failed"
            return results, {}
        if selected:
            original_runs.append(selected)
            return {selected: "failed" if selected == direct else "passed"}, {}
        return dict.fromkeys(cases, "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        if owner != "orders":
            return no_edit(root, owner, scope)
        write(root, REPAIR, candidate)

    fixture = fake(tmp_path, monkeypatch, [ref("archive", HELPER), *tasks], outcomes,
                   files={REPAIR: original}, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    attempt = record["attempts"][0]
    assert attempt["owner"] == "orders"
    assert list(attempt["unstable_cases"]) == ([A, B] if multiple_files else [A])
    assert [f["case"] for f in attempt["returned_failures"]] == ([direct] if multiple_files else [])
    assert attempt["decision"] == ("accepted" if proposal == "complete" else "rejected")
    assert (fixture.root / REPAIR).read_text() == (candidate if proposal == "complete" else original)
    assert original_runs == isolates(record) == [A, B, *([direct] if multiple_files else []), late]
    assert candidate_isolates(record) == [c for c in proposed_runs if c != direct]
    if proposal == "complete":
        expected = setup if multiple_files else [A, late]
        assert candidate_isolates(record) == [case for case in expected for _ in range(3)]
        assert attempt["before"] == attempt["isolated_before"] == int(multiple_files)
        assert attempt["after"] == attempt["isolated_after"] == 0
        assert record["stop"]
    else:
        reason = "unstable test assertions changed" if proposal == "weaker" else "unstable test still fails"
        assert attempt["reason"] == f"{reason}: {late}"
        assert proposed_runs.count(late) == (3 if proposal == "third-isolate" else 0)
        assert "kept_attempt" not in record
        assert not any(a.get("shared_setup") for a in record["attempts"])


@pytest.mark.parametrize("proposal", ["partial", "isolation", "complete"])
def test_real_shared_repair_must_fix_every_observed_field(tmp_path, monkeypatch, proposal):
    helper = """\
import pytest

reserved = False

@pytest.fixture
def label():
    if reserved:
        raise RuntimeError("printer already reserved")
    return {"sku": 1, "weight": 2, "zone": 3}
"""
    reader = """\
from checks.support import helper
from checks.support.helper import label

def test_reserve():
    helper.reserved = True

def test_sku(label):
    assert label["sku"] == 1

def test_weight(label):
    assert label["weight"] == 2

def test_zone(label):
    assert label["zone"] == 3
"""
    change = {"partial": 'if reserved:\n        return {"sku": 1}',
              "isolation": 'if not reserved:\n        return {"sku": 1}', "complete": ""}[proposal]
    fixed = helper.replace('if reserved:\n        raise RuntimeError("printer already reserved")', change)
    paths = [TEST, REPAIR, THIRD]
    files = {**dict.fromkeys(paths, reader), HELPER: helper}

    def edit(root, owner, scope):
        if owner != "archive":
            return no_edit(root, owner, scope)
        write(root, HELPER, fixed)

    fixture = fake(tmp_path, monkeypatch, TASKS, None, files=files, edit=edit)
    use_real_tests(fixture, monkeypatch)
    state = fixture.drive(1)
    [record] = state["rounds"]
    first = [f"{path}::test_sku" for path in paths]
    all_cases = [f"{path}::test_{field}" for path in paths for field in ("sku", "weight", "zone")]
    assert not record.get("skipped")
    assert isolates(record) == first + [c for c in all_cases if c not in first]
    assert record["passed_in_isolation"] == record["isolated"] == 9
    assert [a["owner"] for a in record["attempts"]] == ["index", "reader", "writer", "archive"]
    attempt = record["attempts"][-1]
    assert attempt["shared_setup"] and list(attempt["unstable_cases"]) == first
    assert attempt["decision"] == ("accepted" if proposal == "complete" else "rejected")
    assert (fixture.root / HELPER).read_text() == (fixed if proposal == "complete" else helper)
    assert all((fixture.root / path).read_text() == reader for path in paths)
    suites = [r for r in record["runs"] if "case" not in r]
    assert [r["purpose"] for r in suites] == ["round 1 suite", "candidate suite", "suite after helper decision"]
    assert [r["failures_and_errors"] for r in suites] == [
        9, 6 if proposal == "partial" else 0, 0 if proposal == "complete" else 9,
    ]
    if proposal == "complete":
        assert candidate_isolates(record) == [case for case in all_cases for _ in range(3)]
        assert record["stop"] and not state["pending_unstable"]
    else:
        assert attempt["reason"] == f"unstable test still fails: {all_cases[1]}"
        assert candidate_isolates(record) == ([] if proposal == "partial" else [first[0]] * 3 + [all_cases[1]])
        assert "kept_attempt" not in record


@pytest.mark.parametrize("pause", ["before", "after"])
@pytest.mark.parametrize("regression", [False, True])
def test_last_shared_suite_rechecks_the_later_pass_across_resume(tmp_path, monkeypatch, pause, regression):
    late = A + "[delivery]"
    cases = [A, late, B]
    changed_suites = 0

    def outcomes(root, selected):
        nonlocal changed_suites
        if selected:
            return {selected: "passed"}, {}
        if not revised(root, HELPER):
            return dict.fromkeys(cases, "failed"), dict.fromkeys(cases, SETUP)
        changed_suites += 1
        result = dict.fromkeys(cases, "passed")
        if regression and changed_suites == 2:
            result[late] = "failed"
        return result, {}

    def edit(root, owner, scope):
        if owner != "archive":
            return no_edit(root, owner, scope)
        write(root, HELPER, "# revised\n")

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit)
    rerun = engine._Feedback.after_helper_decision

    def interrupt(self, record, **kwargs):
        if pause == "after":
            rerun(self, record, **kwargs)
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "after_helper_decision", interrupt)
        fixture.drive(1)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert [owner for owner, _ in fixture.prompts] == ["index", "reader", "archive"]
    attempt = record["attempts"][-1]
    assert attempt["decision"] == ("rejected" if regression else "accepted")
    if regression:
        assert attempt["reason"] == f"unstable test still fails: {late}"
    assert revised(fixture.root, HELPER) == (not regression)
    assert ("kept_attempt" in record) == (not regression)
    assert candidate_isolates(record) == [case for case in cases for _ in range(3)]
    assert sum(r["purpose"] == "suite after helper decision" for r in record["runs"]) == 1


def test_dual_owner_can_claim_a_later_reproduction_before_its_turn_is_used(tmp_path, monkeypatch):
    late = A + "[refund]"
    setup = [A, late, B]
    tasks = [replace(ref("archive", HELPER, REPAIR), dependencies=("storage",)),
             ref("storage", SOURCE), ref("reader", TEST)]

    def outcomes(root, selected):
        if selected:
            return {selected: "failed" if selected == late else "passed"}, {late: SETUP}
        return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        if owner == "archive":
            write(root, f"{engine.CLAIM_DIRECTORY}/1-1.json",
                  json.dumps({"case": late, "path": SOURCE, "reason": "storage lock"}))
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert [a["owner"] for a in record["attempts"]] == ["archive", "storage", "reader"]
    helper, body, reader = record["attempts"]
    assert helper["decision"] == "declined" and list(helper["unstable_cases"]) == [A]
    assert body["recipient"] == "body" and list(reader["unstable_cases"]) == [B]
    for attempt in (helper, body):
        assert [f["case"] for f in attempt["returned_failures"]] == [late]
    assert isolates(record) == [A, B, late, late]
    assert [r["purpose"] for r in record["runs"] if "case" not in r] == [
        "round 1 suite", "suite after helper decision",
    ]


@pytest.mark.parametrize("dual_owner", [False, True])
def test_other_helper_recheck_neither_repeats_nor_loses_screening(tmp_path, monkeypatch, dual_owner):
    cases = [A, *(f"{A}[{i}]" for i in range(18)), B]
    details = dict.fromkeys(cases, SETUP) | {C: {"origin": HELPER2, "detail": "connection lost"}}
    owners = ([ref("archive", HELPER, REPAIR), ref("reader", TEST)] if dual_owner
              else [ref("archive", HELPER), ref("reader", REPAIR, TEST)])

    def outcomes(root, selected):
        if selected:
            return {selected: "failed" if selected == C else "passed"}, details
        return dict.fromkeys(details, "failed"), details

    fixture = fake(tmp_path, monkeypatch, [*owners, ref("network", HELPER2), ref("writer", THIRD)],
                   outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert record["isolated_by_owner"] == {"archive": 20, "network": 1}
    assert sorted(isolates(record)) == sorted(details) and not record["over_isolation_budget"]
    assert [a["owner"] for a in record["attempts"]] == (
        ["archive", "network", "reader"] if dual_owner else ["network", "reader"]
    )
    assert len(record["attempts"][-1]["unstable_cases"]) == (1 if dual_owner else 20)
    assert sum(r["purpose"] == "suite after helper decision" for r in record["runs"]) == 1


@pytest.mark.parametrize("other_edit", [False, True])
def test_previous_late_pass_does_not_mask_a_current_reproduction(tmp_path, monkeypatch, other_edit):
    late = A + "[tax]"
    setup = [A, late, B]
    tasks = [ref("archive", HELPER), ref("orders", REPAIR, TEST), ref("counter", THIRD)]

    def outcomes(root, selected):
        if len(fixture.record["test_feedback"]["rounds"]) == 1:
            if selected:
                return {selected: "passed"}, {}
            return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)
        cases = {late: "failed"}
        if other_edit:
            cases[C] = "passed" if revised(root, THIRD) else "failed"
        return ({selected: cases[selected]} if selected else cases), {late: {"detail": "tax not applied"}}

    def edit(root, owner, scope):
        if owner == "counter":
            write(root, THIRD, (root / THIRD).read_text() + "# revised\n")
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    first, second = fixture.drive(2)["rounds"]
    assert isolates(first) == [A, B, late] and first["passed_cases"] == [A, B, late]
    if other_edit:
        assert second["attempts"][0]["decision"] == "accepted"
    current = second["attempts"][-1]
    assert current["owner"] == "orders" and "unstable_cases" not in current
    assert [(f["case"], f["phase"]) for f in current["returned_failures"]] == [(late, "call")]


def test_resume_with_no_time_accounts_for_newly_failed_case(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        changed = revised(root, THIRD)
        if selected:
            if not changed:
                clock += 30
            return {selected: "passed" if changed else "failed"}, {}
        return {C: "passed" if changed else "failed", B: "failed" if changed else "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message.startswith("writer: accepted"):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert isolates(record) == [C] and record["isolation_time_exhausted"]
    assert record["over_isolation_budget"] == 1 and record["cases_outside_isolation_budget"] == [B]
    assert [a["owner"] for a in record["attempts"]] == ["writer"]


def test_call_failure_without_shared_setup_stops_at_the_normal_deadline(tmp_path, monkeypatch):
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if selected:
            clock += 30
            return {selected: "passed"}, {}
        return {A: "failed"}, {A: {"origin": HELPER, "phase": "call"}}

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    state = fixture.drive(1)
    [record] = state["rounds"]
    assert isolates(record) == [A] and record["isolation_time_exhausted"]
    assert record["attempts"] == [] and list(state["pending_unstable"]) == [A]


def test_deadline_during_candidate_screening_keeps_only_completed_observations(tmp_path, monkeypatch):
    late, unrun, other = A + "[weight]", A + "[carton]", B + "[tag]"
    setup = [A, late, unrun, B, other]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if revised(root, REPAIR):
            return ({selected: "passed"} if selected else dict.fromkeys(setup, "passed")), {}
        if not selected:
            return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)
        if selected == late:
            clock += 30
        return {selected: "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes)
    [record] = fixture.drive(1)["rounds"]
    [attempt] = record["attempts"]
    assert attempt["owner"] == "index" and attempt["decision"] == "accepted"
    assert isolates(record) == [A, B, late]
    assert candidate_isolates(record) == [A] * 3 + [late] * 3
    assert record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
    assert record["cases_outside_isolation_budget"] == sorted([unrun, other])


def test_late_reproduction_found_while_assessing_a_rejected_edit_keeps_helper_priority(tmp_path, monkeypatch):
    late = A + "[outer]"
    setup = [A, late, B]

    def outcomes(root, selected):
        if selected:
            return {selected: "failed" if selected == late else "passed"}, {late: SETUP}
        return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        if owner == "index":
            write(root, REPAIR, (root / REPAIR).read_text() + "# revised\n")
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert [a["owner"] for a in record["attempts"]] == ["index", "archive", "reader"]
    assert not revised(fixture.root, REPAIR) and isolates(record) == [A, B, late]
    assert [f["case"] for f in record["attempts"][1]["returned_failures"]] == [late]
    assert sum(r["purpose"] == "suite after helper decision" for r in record["runs"]) == 1


def test_direct_passes_do_not_displace_the_original_twenty_setup_checks(tmp_path, monkeypatch):
    setup = [A, *(f"{A}[{i}]" for i in range(18)), B]
    direct = REPAIR + "::test_balance"
    tasks = [ref("archive", HELPER), ref("orders", REPAIR, TEST)]

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys([*setup, direct], "passed" if revised(root, REPAIR) else "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        write(root, REPAIR, (root / REPAIR).read_text() + "# revised\n")

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    first, second = fixture.drive(2)["rounds"]
    assert first["isolated_by_owner"] == {"archive": 20, "orders": 1}
    assert set(first["attempts"][0]["unstable_cases"]) == set(setup)
    assert candidate_isolates(first) == [case for case in setup for _ in range(3)]
    assert list(second["attempts"][0]["unstable_cases"]) == [direct]
    assert candidate_isolates(second) == [direct] * 3


@pytest.mark.parametrize("change", [{"origin": HELPER2}, {"detail": "index unavailable"}])
def test_resume_does_not_transfer_a_decline_to_a_different_setup(tmp_path, monkeypatch, change):
    setup = [A, A + "[discount]", B]
    tasks = [ref("archive", HELPER, HELPER2), ref("index", REPAIR), ref("reader", TEST)]
    failure = SETUP

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, failure)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message.startswith("reader: rejected"):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    failure = SETUP | change
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert isolates(record) == [A, B, A, B, setup[1]]
    assert [owner for owner, _ in fixture.prompts] == ["index", "reader"]


def test_resume_at_group_deadline_counts_new_work_without_repeating_probes(tmp_path, monkeypatch):
    late = A + "[name]"
    setup = [A, late, B]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if selected:
            if selected == B:
                clock += 30
            return {selected: "passed"}, {}
        return dict.fromkeys([*setup, C] if clock else setup, "failed"), dict.fromkeys(setup, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    emit = engine._Feedback.emit

    def pause(self, message):
        emit(self, message)
        if message == "isolation time budget exhausted":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", pause)
        fixture.drive(1)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert isolates(record) == [A, B]
    assert [a["owner"] for a in record["attempts"]] == ["index", "reader"]
    assert record["cases_outside_isolation_budget"] == sorted([late, C])
    assert record["over_isolation_budget"] == 2


def test_shared_verification_excludes_other_causes_and_rejected_edits(tmp_path, monkeypatch):
    late = A + "[label]"
    rejected = C + "[code]"
    other = [A + "[sheet]", A + "[lot]", B + "[sheet]"]
    primary = [A, late, B, C, rejected]
    details = dict.fromkeys(primary, SETUP) | dict.fromkeys(other, SETUP | {"detail": "page missing"})

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(details, "passed" if revised(root, HELPER) else "failed"), details

    def edit(root, owner, scope):
        if owner in ("archive", "writer"):
            [name] = scope.names
            write(root, name, (root / name).read_text() + "# revised\n")
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert sorted(isolates(record)) == sorted(details)
    writer, helper = record["attempts"][-2:]
    assert writer["decision"] == "rejected" and not writer.get("no_changes")
    assert helper["decision"] == "accepted" and list(helper["unstable_cases"]) == [A, B]
    assert candidate_isolates(record) == [c for c in (A, late, B) for _ in range(3)]
    assert revised(fixture.root, HELPER) and not revised(fixture.root, THIRD)
    assert record["stop"]


def test_interruption_during_baseline_isolation_does_not_keep_the_proposal(tmp_path, monkeypatch):
    late = A + "[item]"
    setup = [A, late, B]
    observed = []

    def outcomes(root, selected):
        if not selected:
            return dict.fromkeys(setup, "failed"), dict.fromkeys(setup, SETUP)
        if selected == late:
            observed.append(revised(root, REPAIR))
        return {selected: "passed"}, {}

    def edit(root, owner, scope):
        if owner == "index" and not observed:
            write(root, REPAIR, (root / REPAIR).read_text() + "# revised\n")
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit)
    emit = engine._Feedback.emit

    def pause(self, message):
        emit(self, message)
        if observed:
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", pause)
        fixture.drive(1)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert observed == [False, False]
    assert record["attempts"][0]["interrupted"]
    assert not revised(fixture.root, REPAIR) and "kept_attempt" not in record
    assert not any(a.get("shared_setup") for a in record["attempts"])
    assert [owner for owner, _ in fixture.prompts] == ["index", "index", "reader"]
    assert isolates(record) == [A, B, late, A, B, late]


def test_current_representative_supersedes_its_earlier_deferred_pass(tmp_path, monkeypatch):
    late = A + "[total]"

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        first = len(fixture.record["test_feedback"]["rounds"]) == 1
        cases = [A, late, B] if first else [late, A, B]
        return dict.fromkeys(cases, "failed"), dict.fromkeys(cases, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    first, last = fixture.drive(2)["rounds"]
    assert isolates(first) == [A, B, late] and isolates(last) == [late, B, A]
    assert [a["owner"] for a in last["attempts"]] == ["index", "reader", "archive"]
    assert list(last["attempts"][-1]["unstable_cases"]) == [late, B]
    assert last["attempts"][0]["unstable_cases"][late]["failed_in"] == "round 2 run 1 (round 2 suite)"


@pytest.mark.parametrize("proposal", ["weaker", "suite", "alone", "regression", "complete"])
def test_real_test_owner_preserves_later_assertions_and_prior_passes(tmp_path, monkeypatch, proposal):
    helper = """\
import pytest

busy = False

@pytest.fixture
def scan():
    if busy:
        raise RuntimeError("scanner in use")
    return "AX"
"""
    original = """\
from checks.support import helper
from checks.support.helper import scan

started = False

def test_start():
    global started
    started = True
    helper.busy = True

def test_subject(scan):
    assert scan[0] == "A"

def test_end(scan):
    code = scan[1]
    assert code == "X"

def test_formats():
    supported = True
    assert supported
"""
    reader = 'from checks.support.helper import scan\n\ndef test_subject(scan):\n    assert len(scan) == 2\n'
    edit_text = original.replace("helper.busy = True", "helper.busy = False")
    if proposal == "weaker":
        edit_text = edit_text.replace('code == "X"', 'code in ("X", "A")')
    elif proposal in ("suite", "alone"):
        condition = "started" if proposal == "suite" else "not started"
        edit_text = edit_text.replace("code = scan[1]", f"code = scan[0] if {condition} else scan[1]")
    elif proposal == "regression":
        edit_text = edit_text.replace("supported = True", "supported = False")

    def edit(root, owner, scope):
        if owner == "codes":
            write(root, TEST, edit_text)
        else:
            no_edit(root, owner, scope)

    files = {HELPER: helper, TEST: original, REPAIR: reader, THIRD: ""}
    fixture = fake(tmp_path, monkeypatch, [ref("scanner", HELPER), ref("codes", TEST, REPAIR)],
                   None, files=files, edit=edit)
    use_real_tests(fixture, monkeypatch)
    [record] = fixture.drive(1)["rounds"]
    [attempt] = record["attempts"]
    late, prior = TEST + "::test_end", TEST + "::test_formats"
    assert not record.get("skipped") and isolates(record) == [B, A, late]
    assert attempt["owner"] == "codes" and list(attempt["unstable_cases"]) == [B, A]
    assert attempt["decision"] == ("accepted" if proposal == "complete" else "rejected")
    assert (fixture.root / TEST).read_text() == (edit_text if proposal == "complete" else original)
    assert (fixture.root / REPAIR).read_text() == reader and (fixture.root / HELPER).read_text() == helper
    if proposal == "weaker":
        assert attempt["reason"] == f"unstable test assertions changed: {late}"
        assert not any(r["purpose"] == "candidate suite" for r in record["runs"])
    elif proposal in ("suite", "alone"):
        assert attempt["reason"] == f"unstable test still fails: {late}"
        assert candidate_isolates(record) == ([] if proposal == "suite" else [B] * 3 + [late])
        assert late in attempt["candidate_failures_by_case"]
    else:
        assert candidate_isolates(record) == [c for c in (B, late, A) for _ in range(3)]
        if proposal == "regression":
            assert attempt["reason"] == f"previously passing test now fails in isolation: {prior}"
            assert [r["purpose"] for r in record["runs"] if r.get("case") == prior] == (
                ["candidate isolate"] * 2 + ["baseline isolate"] * 3
            )
        else:
            assert attempt["suite_after"] == 0 and record["stop"]


@pytest.mark.parametrize("pause", ["dispatch", "last-pass"])
def test_interrupted_owner_gets_observed_passes_even_if_the_unchanged_suite_now_passes(
    tmp_path, monkeypatch, pause,
):
    late = A + "[reserve]"
    cases = [A, late, B]
    tasks = [ref("archive", HELPER), ref("orders", REPAIR, TEST)]
    resumed = False

    def outcomes(root, selected):
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(cases, "passed" if resumed else "failed"), dict.fromkeys(cases, SETUP)

    def edit(root, owner, scope):
        assert owner == "orders" and not revised(root, REPAIR)
        write(root, REPAIR, (root / REPAIR).read_text() + "# revised\n")
        if not resumed and pause == "dispatch":
            raise KeyboardInterrupt

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message.startswith(f"{late} passed in isolation"):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    resumed = True
    state = fixture.drive(1, resume=True)
    [record] = state["rounds"]
    aborted, retried = record["attempts"]
    assert aborted["interrupted"] and set(aborted["unstable_cases"]) == {A, B}
    observed = {A, B} if pause == "dispatch" else set(cases)
    assert set(isolates(record)) == set(retried["unstable_cases"]) == observed
    assert [owner for owner, _ in fixture.prompts] == ["orders", "orders"]
    assert retried["decision"] == "accepted" and revised(fixture.root, REPAIR)
    assert sorted(candidate_isolates(record)) == sorted(list(observed) * 3)
    assert state["pending_unstable"] == {} and record["stop"]


def test_resume_after_early_returns_counts_only_unexamined_failures_at_deadline(tmp_path, monkeypatch):
    late = A + "[cancel]"
    setup = [A, late, B]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if selected == late:
            clock += 30
            return {selected: "failed"}, {selected: {"detail": "unexpected receipt"}}
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys([*setup, C] if clock else setup, "failed"), dict.fromkeys(setup, SETUP)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=no_edit)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message == "isolation time budget exhausted":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    assert fixture.record["test_feedback"]["pending_unstable"] == {}
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert isolates(record) == [A, B, late]
    assert [owner for owner, _ in fixture.prompts] == ["index", "reader"]
    assert record["cases_outside_isolation_budget"] == [C] and record["over_isolation_budget"] == 1


def check_mixed_setup_passes(tmp_path, monkeypatch, owners, direct, middle, proposal):
    files = [REPAIR, TEST, THIRD]
    paths = {}
    for owner, path in zip(owners, files, strict=True):
        paths.setdefault(owner, []).append(path)
    tasks = [ref("archive", HELPER), *(ref(owner, *owned) for owner, owned in paths.items())]
    setup = [case for head in (A, B, C) for case in (head, head + "[second]")]
    first, *variable, last = setup
    passes = [first, *(case for i, case in enumerate(variable) if middle & (1 << i)), last]
    extra = THIRD + "::test_count"
    cases = setup + ([extra] if direct else [])
    proposed = []

    def outcomes(root, selected):
        if revised(root, HELPER):
            if selected:
                proposed.append(selected)
                broken = proposal == "alone" and selected == last and proposed.count(last) == 3
                return {selected: "failed" if broken else "passed"}, {}
            results = dict.fromkeys(cases, "passed")
            if proposal == "suite":
                results[last] = "failed"
            return results, {}
        if selected:
            # Some cases get through setup but then fail in their own body.
            return {selected: "passed" if selected in passes else "failed"}, {}
        return dict.fromkeys(cases, "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        if owner != "archive":
            no_edit(root, owner, scope)
        write(root, HELPER, "# revised\n")

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=edit)
    state = fixture.drive(1)
    [record] = state["rounds"]
    assert sorted(isolates(record)) == sorted(cases)
    assert set(record["passed_cases"]) == set(passes)
    ordinary, helper = record["attempts"][:-1], record["attempts"][-1]
    assert helper.get("shared_setup") and helper["owner"] == "archive"
    sent = {case for a in ordinary if a.get("no_changes") for case in a["unstable_cases"]}
    assert set(helper["unstable_cases"]) <= sent <= set(passes)
    assert len({o["file"] for o in helper["unstable_cases"].values()}) >= 2
    assert len(ordinary) == len({a["owner"] for a in ordinary})
    assert helper["decision"] == ("accepted" if proposal == "complete" else "rejected")
    assert revised(fixture.root, HELPER) == (proposal == "complete")
    assert candidate_isolates(record) == proposed == (
        [] if proposal == "suite" else [case for case in passes for _ in range(3)]
    )
    if proposal == "complete":
        assert state["pending_unstable"] == {} and record["stop"]
    else:
        assert helper["reason"] == f"unstable test still fails: {last}"
        assert "kept_attempt" not in record


@pytest.mark.parametrize("owners", ["abc", "abb", "aaa"])
@pytest.mark.parametrize("direct", [False, True])
@pytest.mark.parametrize("middle", range(16))
def test_mixed_file_ownership_preserves_all_measured_passes(tmp_path, monkeypatch, owners, direct, middle):
    check_mixed_setup_passes(tmp_path, monkeypatch, owners, direct, middle, "complete")


@pytest.mark.parametrize("proposal", ["suite", "alone"])
def test_shared_candidate_cannot_omit_a_file_whose_owner_also_got_a_direct_failure(
    tmp_path, monkeypatch, proposal,
):
    check_mixed_setup_passes(tmp_path, monkeypatch, "abc", True, 2, proposal)


def test_dispatch_waits_only_for_the_first_real_pass_per_setup_and_file(tmp_path, monkeypatch):
    failed, ready, slow = (B + f"[{item}]" for item in ("draft", "paid", "copied"))
    setup = [A, B, failed, ready, slow]
    tasks = [ref("archive", HELPER), ref("orders", TEST, REPAIR), ref("writer", THIRD)]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))
    before_slow = []

    def outcomes(root, selected):
        nonlocal clock
        if not selected:
            return dict.fromkeys([*setup, C], "failed"), dict.fromkeys(setup, SETUP)
        if selected == slow:
            before_slow.extend(owner for owner, _ in fixture.prompts)
            clock += 30
        return {selected: "passed" if selected in (A, ready) else "failed"}, {}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    [record] = fixture.drive(1)["rounds"]
    assert isolates(record) == [A, B, C, failed, ready, slow]
    assert before_slow == ["writer", "orders"]
    writer, orders, helper = record["attempts"]
    assert writer["returned_failures"][0]["case"] == C
    assert orders["no_changes"] and list(orders["unstable_cases"]) == [A, ready]
    assert helper["shared_setup"] and list(helper["unstable_cases"]) == [A, ready]
    assert record["isolation_time_exhausted"] and not record["over_isolation_budget"]


def test_pre_suite_rejection_reports_the_owner_count_after_late_isolation(tmp_path, monkeypatch):
    late = REPAIR + "::test_balance"
    direct = REPAIR + "::test_currency"
    setup = [A, late, B]
    tasks = [ref("archive", HELPER), ref("account", REPAIR, TEST)]
    original = (
        "def test_subject():\n    assert True\n"
        "def test_balance():\n    assert balance == 3\n"
        "def test_currency():\n    assert currency == 'EUR'\n"
    )

    def outcomes(root, selected):
        if selected:
            return {selected: "failed" if selected == direct else "passed"}, {}
        return dict.fromkeys([*setup, direct], "failed"), dict.fromkeys(setup, SETUP)

    def edit(root, owner, scope):
        assert owner == "account"
        write(root, REPAIR, original.replace("balance == 3", "balance >= 3"))

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, files={REPAIR: original}, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    [attempt] = record["attempts"]
    assert attempt["decision"] == "rejected" and attempt["reason"] == f"unstable test assertions changed: {late}"
    assert attempt["suite_before"] == 4 and attempt["suite_after"] is None
    assert record["passed_in_isolation"] == 3
    assert attempt["before"] == attempt["isolated_before"] == 1
    assert any("account: rejected" in line and "owner 1 →" in line for line in fixture.messages)
    assert (fixture.root / REPAIR).read_text() == original


@pytest.mark.parametrize("change", ["suite", "isolation"])
@pytest.mark.parametrize("proposal", ["weaker", "full", "third", "correct"])
def test_current_passes_keep_their_places_when_the_previous_window_changes(
    tmp_path, monkeypatch, change, proposal,
):
    pages = [f"{B}[{n}]" for n in range(20)]
    stale = pages[1]
    total = REPAIR + "::test_distance"
    original = "def test_subject():\n    assert True\n\ndef test_distance():\n    assert distance == 5\n"
    candidate = original + "# revised\n"
    if proposal == "weaker":
        candidate = candidate.replace("distance == 5", "distance > 0")
    checks = []

    def outcomes(root, selected):
        first = len(fixture.record["test_feedback"]["rounds"]) == 1
        shared = pages + [total] if change == "suite" else [*pages[:-1], A]
        cases = dict.fromkeys([*shared, total], "failed")
        if revised(root, REPAIR):
            if selected:
                checks.append(selected)
                failed = proposal == "third" and selected == total and checks.count(total) == 3
                return {selected: "failed" if failed else "passed"}, {}
            return dict.fromkeys(cases, "passed") | {total: "failed" if proposal == "full" else "passed"}, {}
        if not selected:
            if change == "suite":
                cases[pages[-1] if first else stale] = "passed"
            return cases, dict.fromkeys(shared, SETUP)
        if change == "isolation" and selected == (total if first else stale):
            return {selected: "failed"}, {selected: {"phase": "teardown"}}
        return {selected: "passed"}, {}

    def edit(root, owner, scope):
        if owner == "routes" and len(fixture.record["test_feedback"]["rounds"]) == 2:
            write(root, REPAIR, candidate)
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, [ref("archive", HELPER), ref("routes", TEST, REPAIR)],
                   outcomes, files={REPAIR: original}, edit=edit)
    first, last = fixture.drive(2)["rounds"]
    for record in (first, last):
        assert not record.get("skipped") and not record["over_isolation_budget"]
        assert record["isolated_by_owner"] == ({"archive": 20} | ({"routes": 1} if change == "isolation" else {}))
        assert sorted(isolates(record)) == sorted(c for c, s in record["runs"][0]["cases"].items() if s == "failed")
    assert stale in first["passed_cases"]
    assert (total if change == "isolation" else pages[-1]) not in first["passed_cases"]
    expected = [c for c in last["runs"][0]["cases"] if c != stale]
    assert len(expected) == 20 and set(expected) == set(last["passed_cases"])
    attempt = last["attempts"][0]
    assert attempt["owner"] == "routes"
    assert attempt["decision"] == ("accepted" if proposal == "correct" else "rejected")
    assert (fixture.root / REPAIR).read_text() == (candidate if proposal == "correct" else original)
    assert ("kept_attempt" in last) == (proposal == "correct")
    assert set(attempt["unstable_cases"]) <= set(expected)
    assert list(attempt.get("unstable_checks", attempt["unstable_cases"])) == expected
    assert checks == candidate_isolates(last) == (
        [c for c in expected for _ in range(3)] if proposal in ("correct", "third") else []
    )
    if proposal != "correct":
        reason = "unstable test assertions changed" if proposal == "weaker" else "unstable test still fails"
        assert attempt["reason"] == f"{reason}: {total}"


@pytest.mark.parametrize("pause", ["before-tail", "after-tail"])
@pytest.mark.parametrize("proposal", [
    "full", "third", "after", "missing", "correct", "one-file", "new-cause", "representative-passes",
])
def test_resumed_helper_uses_declines_for_dispatch_and_fresh_passes_for_checks(
    tmp_path, monkeypatch, pause, proposal,
):
    late = A + "[shipping]"
    cases = [A, late, B, C]
    resumed = False
    checks, suites = [], []

    def outcomes(root, selected):
        if revised(root, HELPER):
            if selected:
                checks.append(selected)
                broken = proposal == "third" and selected == late and checks.count(late) == 3
                return {selected: "failed" if broken else "passed"}, {}
            statuses = dict.fromkeys(cases, "passed")
            if proposal == "full" or (proposal == "after" and suites):
                statuses[late] = "failed"
            if proposal == "missing":
                del statuses[late]
            suites.append(statuses)
            return statuses, {}
        if selected:
            different_phase = resumed and (selected == A or (proposal == "one-file" and selected == B))
            return {selected: "failed" if different_phase else "passed"}, {}
        statuses = dict.fromkeys(cases, "failed")
        details = dict.fromkeys(cases, SETUP)
        if resumed and proposal == "new-cause":
            details[late] = SETUP | {"detail": "Missing shipment"}
        if resumed and proposal == "representative-passes":
            statuses[A] = "passed"
        return statuses, details

    def edit(root, owner, scope):
        if owner == "archive":
            write(root, HELPER, "# revised\n")
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, edit=edit)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message.startswith("writer: rejected"):
            raise KeyboardInterrupt

    def before_shared_return(*args, **kwargs):
        raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        if pause == "before-tail":
            patch.setattr(engine._Feedback, "emit", interrupt)
        else:
            patch.setattr(engine._Feedback, "shared_setup_failure", before_shared_return)
        fixture.drive(1)
    resumed = True
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert not record.get("skipped") and not record["over_isolation_budget"]
    current = cases[1:] if proposal == "representative-passes" else cases
    assert len(isolates(record)) == (3 if pause == "before-tail" else 4) + len(current)
    assert sorted(isolates(record)[-len(current):]) == sorted(current)
    assert [owner for owner, _ in fixture.prompts[:3]] == ["index", "reader", "writer"]
    if proposal == "one-file":
        assert len(fixture.prompts) == 3 and not revised(fixture.root, HELPER)
        assert not checks and not suites
        return
    assert len(fixture.prompts) == 4 and fixture.prompts[-1][0] == "archive"
    helper = record["attempts"][-1]
    assert helper["shared_setup"] and list(helper["unstable_cases"]) == [B, C]
    keep = proposal in ("correct", "new-cause", "representative-passes")
    assert helper["decision"] == ("accepted" if keep else "rejected")
    assert revised(fixture.root, HELPER) == ("kept_attempt" in record) == (helper["decision"] == "accepted")
    assert [run["purpose"] for run in record["runs"] if "case" not in run] == [
        "round 1 suite", "round 1 suite", "candidate suite", "suite after helper decision",
    ]
    expected = [] if proposal in ("full", "missing") else [late, B, C]
    if proposal == "third":
        expected = [late]
    if proposal == "new-cause":
        expected = [B, C]
    assert candidate_isolates(record) == checks == [case for case in expected for _ in range(3)]
    if helper["decision"] == "rejected":
        assert helper["reason"] == f"unstable test still fails: {late}"
        assert (fixture.root / HELPER).read_text() == ""


@pytest.mark.parametrize(("expires", "proposal"), [
    (limit, change) for limit in ("next-file", "finished") for change in ("weaker", "full", "third", "correct")
] + [("repeat", "correct"), ("test-dependency", "correct")])
def test_overlapping_owner_preserves_the_original_cases_at_the_deadline(
    tmp_path, monkeypatch, proposal, expires,
):
    late = REPAIR + "::test_tare"
    cases = [A, late, B]
    original = "def test_subject():\n    assert True\n\ndef test_tare():\n    assert tare == 3\n"
    candidate = original + "# revised\n"
    if proposal == "weaker":
        candidate = candidate.replace("tare == 3", "tare >= 0")
    clock = 0
    checks = []
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))
    execute = engine._Feedback._execute_tests

    def run(self, case, timeout, *args, **kwargs):
        nonlocal clock
        if case == (late if expires == "repeat" else B) and not revised(self.root, REPAIR):
            clock += timeout
            if expires != "finished":
                return engine._Suite(timed_out=True, unavailable="isolation timed out"), ""
        return execute(self, case, timeout, *args, **kwargs)

    def outcomes(root, selected):
        if revised(root, REPAIR):
            if selected:
                checks.append(selected)
                broken = proposal == "third" and selected == late and checks.count(late) == 3
                return {selected: "failed" if broken else "passed"}, {}
            return dict.fromkeys(cases, "passed") | {late: "failed" if proposal == "full" else "passed"}, {}
        if selected:
            return {selected: "passed"}, {}
        return dict.fromkeys(cases, "failed"), dict.fromkeys(cases, SETUP)

    def edit(root, owner, scope):
        if owner == "scale":
            write(root, REPAIR, candidate)
        else:
            no_edit(root, owner, scope)

    monkeypatch.setattr(engine._Feedback, "_execute_tests", run)
    tasks = [ref("scale", HELPER, REPAIR), ref("reader", TEST)]
    if expires == "test-dependency":
        tasks[0] = replace(tasks[0], dependencies=("reader",))
    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, files={REPAIR: original}, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert not record.get("skipped") and record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
    attempt = record["attempts"][0]
    measured = expires != "repeat"
    keep = proposal == "correct"
    assert attempt["owner"] == "scale" and attempt["decision"] == ("accepted" if keep else "rejected")
    assert (fixture.root / REPAIR).read_text() == (candidate if keep else original)
    assert ("kept_attempt" in record) == keep
    assert isolates(record) == (cases if measured else cases[:2])
    assert record.get("cases_outside_isolation_budget", []) == ([] if measured else [B])
    expected = [A, late] if measured else [A]
    assert record["passed_cases"] == (cases if expires == "finished" else expected)
    assert list(attempt["unstable_cases"]) == expected
    if expires == "finished" and not keep:
        assert [a["owner"] for a in record["attempts"]] == ["scale", "reader"]
        assert list(record["attempts"][-1]["unstable_cases"]) == [B]
    if proposal in ("weaker", "full"):
        expected = []
    assert candidate_isolates(record) == checks == [case for case in expected for _ in range(3)]
    if not keep:
        assert attempt["reason"].endswith(late)


@pytest.mark.parametrize("history", ["declined", "rejected", "resume"])
@pytest.mark.parametrize("proposal", ["partial", "complete", "other-origin", "no-change"])
def test_current_setup_reproduction_precedes_ordinary_changes_and_keeps_its_claim(
    tmp_path, monkeypatch, proposal, history,
):
    late = A + "[expired]"
    group = [A, late, B]
    tasks = [replace(ref("archive", HELPER, HELPER2), dependencies=("storage",)),
             replace(ref("records", REPAIR, TEST), dependencies=("storage",)), ref("storage", SOURCE)]
    original = "def test_subject():\n    assert True\n"
    candidate = original + "# revised\n"

    def outcomes(root, selected):
        if revised(root, REPAIR):
            passed = dict.fromkeys(group, "passed")
            if proposal == "partial":
                passed[late] = "failed"
            return ({selected: passed[selected]} if selected else passed), {late: SETUP}
        if not selected:
            return dict.fromkeys(group, "failed"), dict.fromkeys(group, SETUP)
        if len(fixture.record["test_feedback"]["rounds"]) == 2 and selected == late:
            detail = SETUP | {"origin": HELPER2} if proposal == "other-origin" else SETUP
            return {late: "failed"}, {late: detail}
        return {selected: "passed"}, {}

    def edit(root, owner, scope):
        record = fixture.record["test_feedback"]["rounds"][-1]
        if record["number"] == 1 and history == "rejected" and owner == "records":
            write(root, REPAIR, original + "# ineffective\n")
            return
        if record["number"] == 1 or owner == "storage" or (proposal == "no-change" and owner == "records"):
            no_edit(root, owner, scope)
        if owner == "archive":
            write(root, f"{engine.CLAIM_DIRECTORY}/2-{len(record['attempts'])}.json",
                  json.dumps({"case": late, "path": SOURCE, "reason": "record expired"}))
        else:
            write(root, REPAIR, candidate)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, files={REPAIR: original}, edit=edit)
    if history == "resume":
        emit = engine._Feedback.emit

        def interrupt(self, message):
            emit(self, message)
            if len(self.state["rounds"]) == 2 and message.startswith(f"{A} passed in isolation"):
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "emit", interrupt)
            fixture.drive(2)
    first, last = fixture.drive(2, resume=history == "resume")["rounds"]
    expected = [*group, A] if history == "resume" else group
    assert first["attempts"][0]["decision"] == "rejected"
    assert bool(first["attempts"][0].get("no_changes")) == (history != "rejected")
    assert not any(r.get("skipped") or r["over_isolation_budget"] for r in (first, last))
    assert late in first["passed_cases"] and late not in last["passed_cases"]
    assert first["runs"][0]["fingerprints"] == last["runs"][0]["fingerprints"]
    ordinary = last["attempts"][-1]
    assert ordinary["owner"] == "records" and set(ordinary["unstable_cases"]) == {A, B}
    assert all(o["failed_in"].startswith("round 2 ") for o in ordinary["unstable_cases"].values())
    keep = proposal != "no-change"
    assert ordinary["decision"] == ("accepted" if keep else "rejected")
    assert candidate_isolates(last) == ([A] * 3 + [B] * 3 if keep else [])
    assert (fixture.root / REPAIR).read_text() == (candidate if keep else original)
    assert (fixture.root / SOURCE).read_text() == (fixture.root / HELPER).read_text() == ""
    if proposal == "other-origin":
        assert len(last["attempts"]) == 1 and not last.get("claims")
        assert sorted(isolates(last)) == sorted(expected)
    else:
        helper, body, _ = last["attempts"]
        assert (helper["owner"], helper["decision"]) == ("archive", "declined")
        assert (body["owner"], body["recipient"]) == ("storage", "body")
        assert [(claim["owner"], claim["case"]) for claim in last["claims"]] == [("storage", late)]
        for attempt in (helper, body):
            [failure] = attempt["returned_failures"]
            assert (failure["case"], failure["origin"], failure["phase"]) == (late, HELPER, "setup")
        assert sorted(isolates(last)) == sorted([*expected, late])
        assert sum(r["purpose"] == "suite after helper decision" for r in last["runs"]) == 1


@pytest.mark.parametrize("size", [3, 20, 21])
@pytest.mark.parametrize("first", ["ordinary", "dual", "reproduces"])
@pytest.mark.parametrize("at_limit", [None, "last", "second-origin", "restart"])
def test_second_origin_in_isolation_does_not_reopen_the_previous_helper_window(
    tmp_path, monkeypatch, size, first, at_limit,
):
    group = [A, B, *(f"{B}[{n}]" for n in range(size - 2))]
    tasks = {
        "ordinary": [ref("archive", HELPER), ref("index", REPAIR), ref("reader", TEST)],
        "dual": [ref("archive", HELPER, REPAIR), ref("index", TEST)],
        "reproduces": [ref("archive", HELPER), ref("index", REPAIR, TEST)],
    }[first]
    tasks.append(ref("events", THIRD, HELPER2))
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if not selected:
            return dict.fromkeys([*group, C], "failed"), dict.fromkeys(group, SETUP)
        if at_limit and selected == (C if at_limit == "second-origin" else group[:20][-1]):
            clock += 30
        if selected == C:
            return {C: "failed"}, {C: {"origins": [THIRD, HELPER2]}}
        if first == "reproduces" and selected == group[2]:
            return {selected: "failed"}, {selected: SETUP}
        return {selected: "passed"}, {}

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, edit=no_edit)
    if at_limit == "restart":
        emit = engine._Feedback.emit

        def interrupt(self, message):
            emit(self, message)
            if message.startswith("suite after helper decision") and fixture.prompts[-1][0] == "events":
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "emit", interrupt)
            fixture.drive(1)
    [record] = fixture.drive(1, resume=at_limit == "restart")["rounds"]
    assert not record.get("skipped")
    window = group[:2] if at_limit == "second-origin" else group[:20]
    reproduces = first == "reproduces" and group[2] in window
    assert record["isolated_by_owner"] == {"archive": len(window), "events": 1}
    assert bool(record.get("isolation_time_exhausted")) == bool(at_limit)
    assert sorted(isolates(record)) == sorted([*window, C])
    assert record.get("cases_outside_isolation_budget", []) == sorted(group[len(window):])
    owners = (["archive"] if first == "dual" or reproduces else []) + ["events", "index"]
    if first == "ordinary":
        owners.append("reader")
    assert [a["owner"] for a in record["attempts"]] == owners
    attempts = {a["owner"]: a for a in record["attempts"]}
    assert attempts["events"]["returned_failures"][0]["origins"] == [THIRD, HELPER2]
    expected = set(window)
    if first == "ordinary":
        assert set(attempts["reader"]["unstable_cases"]) == expected - {A}
        expected = {A}
    elif first == "dual":
        assert list(attempts["archive"]["unstable_cases"]) == [A]
        expected.remove(A)
    elif reproduces:
        [failure] = record["attempts"][0]["returned_failures"]
        assert failure["case"] == group[2]
        expected.remove(group[2])
    assert set(attempts["index"]["unstable_cases"]) == expected
    assert [r["purpose"] for r in record["runs"] if "case" not in r] == (
        ["round 1 suite"] + ["suite after helper decision"] * (2 if reproduces else 1)
        + (["round 1 suite"] if at_limit == "restart" else [])
    )


@pytest.mark.parametrize("changed", [A, B])
def test_same_id_after_acceptance_is_unscreened_on_resume_at_the_deadline(tmp_path, monkeypatch, changed):
    group = [A, A + "[extra]", B]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if revised(root, HELPER):
            cases = dict.fromkeys(group, "passed") | {changed: "failed"}
            return ({selected: cases[selected]} if selected else cases), {
                changed: {"phase": "teardown", "origin": HELPER2, "detail": "catalog cleanup"},
            }
        if selected:
            clock += 30 / len(group)
            return {selected: "failed" if selected == B else "passed"}, {B: SETUP}
        return dict.fromkeys(group, "failed"), dict.fromkeys(group, SETUP)

    fixture = fake(tmp_path, monkeypatch, [*TASKS, ref("cleanup", HELPER2)], outcomes)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message.startswith("archive: accepted"):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert not record.get("skipped") and record["isolation_time_exhausted"] and record["isolated_seconds"] == 30
    [attempt] = record["attempts"]
    assert attempt["decision"] == "accepted" and revised(fixture.root, HELPER)
    assert sorted(isolates(record)) == sorted(group) and record["runs"][-1]["cases"][changed] == "failed"
    assert record["over_isolation_budget"] == 1 and record["cases_outside_isolation_budget"] == [changed]


@pytest.mark.parametrize("resume", [False, True])
@pytest.mark.parametrize("ownership", ["separate", "overlapping", "dependent"])
@pytest.mark.parametrize("last_probe", ["representative", "other", "other-origin"])
@pytest.mark.parametrize("proposal", ["weaker", "full"])
def test_displaced_setup_diagnosis_cannot_authorize_an_edit(
    tmp_path, monkeypatch, resume, ownership, last_probe, proposal,
):
    late = REPAIR + "::test_height"
    setup = [A, late, B]
    original = "def test_subject():\n    assert True\n\ndef test_height():\n    assert height == 9\n"
    candidate = original + "# revised\n"
    if proposal == "weaker":
        candidate = candidate.replace("height == 9", "height > 0")
    author = "index" if ownership == "separate" else "archive"
    tasks = TASKS if ownership == "separate" else [
        ref("archive", HELPER, REPAIR), ref("reader", TEST), ref("writer", THIRD),
    ]
    if ownership == "dependent":
        tasks = [replace(tasks[0], dependencies=("storage",)), *tasks[1:], ref("storage", SOURCE)]
    if last_probe == "other-origin":
        tasks = [ref("writer", THIRD, HELPER2) if t.task_id == "writer" else t for t in tasks]
    cases = [*setup, C]
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if revised(root, REPAIR):
            result = dict.fromkeys(cases, "passed") | {late: "failed" if proposal == "full" else "passed"}
            return ({selected: result[selected]} if selected else result), {}
        if not selected:
            return dict.fromkeys(cases, "failed"), dict.fromkeys(setup, SETUP)
        if selected == (B if last_probe == "representative" else C):
            clock += 30
        if selected == C and last_probe == "other-origin":
            return {C: "failed"}, {C: {"origins": [THIRD, HELPER2]}}
        return {selected: "failed" if selected == C else "passed"}, {}

    def edit(root, owner, scope):
        if owner == author:
            write(root, REPAIR, candidate)
        else:
            no_edit(root, owner, scope)

    fixture = fake(tmp_path, monkeypatch, tasks, outcomes, files={REPAIR: original}, edit=edit)
    if resume:
        emit = engine._Feedback.emit

        def interrupt(self, message):
            emit(self, message)
            if message == "isolation time budget exhausted":
                raise KeyboardInterrupt

        with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
            patch.setattr(engine._Feedback, "emit", interrupt)
            fixture.drive(1)
    [record] = fixture.drive(1, resume=resume)["rounds"]
    assert not record.get("skipped") and record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
    [attempt] = [a for a in record["attempts"] if a["owner"] == author]
    assert attempt["decision"] == "rejected" and "kept_attempt" not in record
    assert (fixture.root / REPAIR).read_text() == original
    assert isolates(record) == ([A, B] if last_probe == "representative" else [A, B, C])
    assert list(attempt["unstable_cases"]) == [A] and not attempt["returned_failures"]
    assert late not in record["passed_cases"] and late not in candidate_isolates(record)
    assert record["cases_outside_isolation_budget"] == sorted(set(cases) - set(isolates(record)))
    assert record["over_isolation_budget"] == len(cases) - len(isolates(record))


@pytest.mark.parametrize("proposal", ["full", "correct"])
def test_shifted_case_outside_the_window_does_not_take_a_current_verification_slot(
    tmp_path, monkeypatch, proposal,
):
    batch = [f"{B}[{i}]" for i in range(19)]
    old = batch[1]
    original = [*batch, A]
    current = [batch[0], *batch[2:], B, A, old]
    files = {REPAIR: "def test_subject():\n    assert count == 7\n"}

    def outcomes(root, selected):
        if revised(root, REPAIR):
            status = dict.fromkeys(current, "passed")
            if proposal == "full":
                status[A] = "failed"
            return ({selected: status[selected]} if selected else status), {}
        if selected:
            return {selected: "passed"}, {}
        cases = original if len(fixture.record["test_feedback"]["rounds"]) == 1 else current
        return dict.fromkeys(cases, "failed"), dict.fromkeys(cases, SETUP)

    def edit(root, owner, scope):
        if owner != "inventory" or len(fixture.record["test_feedback"]["rounds"]) == 1:
            no_edit(root, owner, scope)
        write(root, REPAIR, files[REPAIR] + "# revised\n")

    fixture = fake(tmp_path, monkeypatch, [ref("archive", HELPER), ref("inventory", TEST, REPAIR)],
                   outcomes, files=files, edit=edit)
    first, last = fixture.drive(2)["rounds"]
    assert old in first["passed_cases"] and old not in last["passed_cases"]
    assert last["cases_outside_isolation_budget"] == [old] and last["isolated_by_owner"] == {"archive": 20}
    attempt = last["attempts"][0]
    assert attempt["decision"] == ("accepted" if proposal == "correct" else "rejected")
    assert old not in attempt["unstable_cases"] and not last.get("skipped")
    assert revised(fixture.root, REPAIR) == ("kept_attempt" in last) == (proposal == "correct")
    if proposal == "correct":
        assert candidate_isolates(last) == [case for case in current[:20] for _ in range(3)]
    else:
        assert attempt["reason"] == f"unstable test still fails: {A}"
        assert candidate_isolates(last) == []


@pytest.mark.parametrize("cause", ["same", "phase", "origin", "environment"])
def test_same_id_at_deadline_is_discounted_only_for_unchanged_diagnoses(tmp_path, monkeypatch, cause):
    late = A + "[postage]"
    cases = [A, late, B]
    clock = 0
    resumed = False
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def provision(root):
        if resumed and cause == "environment":
            write(root, RUNTIME, "updated")

    def outcomes(root, selected):
        nonlocal clock
        if selected:
            if selected == B:
                clock += 30
            return {selected: "passed"}, {}
        details = dict.fromkeys(cases, SETUP)
        if resumed and cause == "phase":
            details[A] = SETUP | {"phase": "teardown"}
        if resumed and cause == "origin":
            details[A] = SETUP | {"origin": HELPER2}
        return dict.fromkeys(cases, "failed"), details

    fixture = fake(tmp_path, monkeypatch, [*TASKS, ref("metadata", HELPER2)], outcomes,
                   files={RUNTIME: "initial"}, provision=provision, edit=no_edit)
    emit = engine._Feedback.emit

    def interrupt(self, message):
        emit(self, message)
        if message == "isolation time budget exhausted":
            raise KeyboardInterrupt

    with monkeypatch.context() as patch, pytest.raises(KeyboardInterrupt):
        patch.setattr(engine._Feedback, "emit", interrupt)
        fixture.drive(1)
    resumed = True
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert isolates(record) == [A, B] and not record.get("skipped")
    assert record["isolated_seconds"] == 30 and record["isolation_time_exhausted"]
    outside = {"same": [late], "environment": cases}.get(cause, [A, late])
    assert record["cases_outside_isolation_budget"] == sorted(outside)
    assert record["over_isolation_budget"] == len(outside)
    assert not any(a.get("shared_setup") for a in record["attempts"])
    if cause == "environment":
        assert record["attempts"] == []


@pytest.mark.parametrize("scenario", ["reordered", "peer-passes", "helper-rerun", "already-last", "different-setup"])
def test_deadline_keeps_the_original_setup_window_across_restarts(tmp_path, monkeypatch, scenario):
    late = REPAIR + "::test_depth"
    before, after = [A, late, B], [A, B, late]
    if scenario == "already-last":
        before, after = after, before
    rerun = scenario == "helper-rerun"
    keep = scenario in ("already-last", "different-setup")
    original = "def test_subject():\n    assert True\n\ndef test_depth():\n    assert depth == 8\n"
    proposal = original + "# revised\n"
    if not keep:
        proposal = proposal.replace("depth == 8", "depth in (8, 9)")
    clock = 0
    monkeypatch.setattr(engine, "time", SimpleNamespace(monotonic=lambda: clock))

    def outcomes(root, selected):
        nonlocal clock
        if revised(root, REPAIR):
            return ({selected: "passed"} if selected else dict.fromkeys(after, "passed")), {}
        if selected:
            if selected == B:
                clock += 30
                if rerun:
                    return {B: "failed"}, {B: SETUP}
            return {selected: "passed"}, {}
        cases = dict.fromkeys(after if clock else before, "failed")
        details = dict.fromkeys(cases, SETUP)
        if clock and scenario == "peer-passes":
            cases[B] = "passed"
        if clock and scenario == "different-setup":
            details[late] = SETUP | {"detail": "Index missing"}
        return cases, details

    def edit(root, owner, scope):
        if owner != "index":
            return no_edit(root, owner, scope)
        write(root, REPAIR, proposal)

    fixture = fake(tmp_path, monkeypatch, TASKS, outcomes, files={REPAIR: original}, edit=edit)
    emit = engine._Feedback.emit
    pause = "suite after helper decision:" if rerun else "isolation time budget exhausted"

    def interrupt(self, message):
        emit(self, message)
        if message.startswith(pause) or (clock and message.startswith("round 1 suite:")):
            raise KeyboardInterrupt

    with monkeypatch.context() as patch:
        patch.setattr(engine._Feedback, "emit", interrupt)
        for resume in (False, True):
            with pytest.raises(KeyboardInterrupt):
                fixture.drive(1, resume=resume)
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert not record.get("skipped") and record["isolated_seconds"] == 30
    assert isolates(record) == [A, B] and record["passed_cases"] == ([A] if rerun else [A, B])
    assert record["over_isolation_budget"] == 1 and record["cases_outside_isolation_budget"] == [late]
    [attempt] = [a for a in record["attempts"] if a["owner"] == "index"]
    assert list(attempt["unstable_cases"]) == [A]
    assert attempt["decision"] == ("accepted" if keep else "rejected")
    assert (fixture.root / REPAIR).read_text() == (proposal if keep else original)
    assert candidate_isolates(record) == ([A] * 3 if keep else [])
    assert [r["purpose"] for r in record["runs"] if "case" not in r] == (
        ["round 1 suite"] + (["suite after helper decision"] if rerun else [])
        + ["round 1 suite"] * 2 + (["candidate suite"] if keep else [])
    )
