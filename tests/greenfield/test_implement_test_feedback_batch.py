"""Sequential candidate judgments and handoff to source owners."""

import json
import os
import subprocess
import sys
from dataclasses import replace

import pytest

from codd import ai_invoke
from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback import APP, TEST_FILE, feedback, project_factory
from .test_implement_test_feedback_w21b_review import (
    A, B, C, HELPER, REPAIR, RUNTIME, SOURCE, TEST, THIRD, attempts, fake, ref, revised, write,
)


REGRESSION = TEST + "::test_passing"
CLAIM = ".codd/implement-test-feedback/claims/1-1.json"


def three_owners(tmp_path, monkeypatch, *, fixed=None, regression=None, regression_case=REGRESSION,
                 skip_after_removal=False):
    fixed = fixed or (lambda a, b, c: (a, b, c))

    def outcomes(root, selected):
        a, b, c = (revised(root, name) for name in (REPAIR, TEST, THIRD))
        fixed_a, fixed_b, fixed_c = fixed(a, b, c)
        cases = {
            A: "passed" if fixed_a else "failed",
            B: "passed" if fixed_b else "failed",
            C: "passed" if fixed_c else "failed",
            regression_case: "failed" if regression and regression(a, b) else "passed",
        }
        if skip_after_removal:
            cases[B + "_runtime"] = "skipped" if b and not a and not selected else "passed"
        return ({selected: cases[selected]} if selected else cases), {}

    return fake(tmp_path, monkeypatch, [
        ref("a", REPAIR), ref("b", TEST), ref("c", THIRD),
    ], outcomes)


def test_each_owner_is_judged_before_the_next_owner_edits(tmp_path, monkeypatch):
    fixture = three_owners(tmp_path, monkeypatch, fixed=lambda a, b, c: (False, b, False))
    [record] = fixture.drive(1)["rounds"]
    assert [owner for owner, _ in fixture.prompts] == ["a", "b", "c"]
    assert [(run["purpose"], run["failures_and_errors"])
            for run in record["runs"] if "case" not in run] == [
        ("round 1 suite", 3), ("candidate suite", 3), ("candidate suite", 2), ("candidate suite", 2),
    ]
    timeline = [message.removeprefix("[implement test feedback] ") for message in fixture.messages]
    assert [message.split(":", 1)[0].split(" to ")[-1] for message in timeline
            if message.startswith("returning ") or message.startswith("candidate suite: fake-runner")] == [
        "a", "candidate suite", "b", "candidate suite", "c", "candidate suite",
    ]
    assert [attempt["decision"] for attempt in record["attempts"]] == ["rejected", "accepted", "rejected"]
    assert [revised(fixture.root, name) for name in (REPAIR, TEST, THIRD)] == [False, True, False]


def test_candidate_suite_does_not_count_a_new_failure_phase_as_a_fix(tmp_path, monkeypatch):
    def outcomes(root, selected):
        return {B: "failed"}, {B: {"phase": "teardown" if revised(root, TEST) else "call"}}

    fixture = fake(tmp_path, monkeypatch, [ref("test", TEST)], outcomes)
    [record] = fixture.drive(1)["rounds"]
    assert record["attempts"][0]["decision"] == "rejected"
    assert [run["purpose"] for run in record["runs"] if "case" not in run] == [
        "round 1 suite", "candidate suite",
    ]


@pytest.mark.parametrize("masked", ["unchanged failure", "regression"])
def test_y2_individual_suite_exposes_what_another_owner_masks(tmp_path, monkeypatch, masked):
    if masked == "unchanged failure":
        fixture = three_owners(tmp_path, monkeypatch, fixed=lambda a, b, c: (b, b, c))
        reason = "owner's failures and errors did not decrease"
    else:
        fixture = three_owners(tmp_path, monkeypatch, regression=lambda a, b: a and not b)
        reason = f"previously passing test now fails in isolation: {REGRESSION}"
    [record] = fixture.drive(1)["rounds"]
    assert [revised(fixture.root, name) for name in (REPAIR, TEST, THIRD)] == [False, True, True]
    first, second, third = record["attempts"]
    assert first["decision"] == "rejected" and first["reason"] == reason
    assert [second["decision"], third["decision"]] == ["accepted", "accepted"]
    assert first["suite_after"] == 3


def test_individual_suite_detects_skip_hidden_while_another_candidate_is_present(tmp_path, monkeypatch):
    fixture = three_owners(tmp_path, monkeypatch, regression=lambda a, b: a, skip_after_removal=True)
    state = fixture.drive(1)
    assert [revised(fixture.root, name) for name in (REPAIR, TEST, THIRD)] == [False, False, True]
    assert attempts(state) == [
        ("a", "rejected", f"previously passing test now fails in isolation: {REGRESSION}"),
        ("b", "rejected", "runtime skip/xfail increased"),
        ("c", "accepted", "failures decreased"),
    ]


@pytest.mark.parametrize("interaction", [False, True])
def test_individual_suites_compare_against_only_the_earlier_accepted_changes(tmp_path, monkeypatch, interaction):
    regression_case = "checks/test_existing.py::test_passing"

    def regression(a, b):
        return a and b if interaction else a or b

    fixture = three_owners(tmp_path, monkeypatch, regression=regression, regression_case=regression_case)
    [record] = fixture.drive(1)["rounds"]
    assert [revised(fixture.root, name) for name in (REPAIR, TEST, THIRD)] == [interaction, False, True]
    assert [a["owner"] for a in record["attempts"] if a["reason"].endswith(regression_case)] == (
        ["b"] if interaction else ["a", "b"]
    )
    assert sum(run["purpose"] == "candidate suite" for run in record["runs"]) == 3


def test_earlier_candidate_can_expose_instability_for_the_same_round(tmp_path, monkeypatch):
    def outcomes(root, selected):
        a, b = (revised(root, name) for name in (REPAIR, TEST))
        cases = {A: "passed" if a else "failed", B: "failed" if a and not b and not selected else "passed"}
        return ({selected: cases[selected]} if selected else cases), {}

    fixture = fake(tmp_path, monkeypatch, [ref("a", REPAIR), ref("b", TEST)], outcomes)
    [record] = fixture.drive(1)["rounds"]
    first, attempt = record["attempts"]
    assert (first["owner"], first["decision"]) == ("a", "accepted")
    assert (attempt["owner"], attempt["decision"]) == ("b", "accepted")
    assert list(attempt["unstable_cases"]) == [B]
    assert sum(run["purpose"] == "candidate unstable isolate" for run in record["runs"]) == 3


@pytest.mark.parametrize("interrupted", ["a", "b"])
def test_resume_discards_the_interrupted_candidate_and_keeps_earlier_acceptances(tmp_path, monkeypatch, interrupted):
    fixture = three_owners(tmp_path, monkeypatch)
    run_tests = engine._Feedback.run_tests

    def interrupt(self, record, purpose, case=None, timeout=None, *, target=None):
        if purpose == "candidate suite" and record["attempts"][-1]["owner"] == interrupted:
            self.snapshot.restore(target)
            raise KeyboardInterrupt
        return run_tests(self, record, purpose, case, timeout, target=target)

    with monkeypatch.context() as patch:
        patch.setattr(engine._Feedback, "run_tests", interrupt)
        with pytest.raises(KeyboardInterrupt):
            fixture.drive(1)
    [unfinished] = fixture.record["test_feedback"]["rounds"]
    assert [(a["owner"], a["decision"]) for a in unfinished["attempts"]] == (
        [("a", "started")] if interrupted == "a" else [("a", "accepted"), ("b", "started")]
    )
    [record] = fixture.drive(1, resume=True)["rounds"]
    assert [a["decision"] for a in record["attempts"]] == [
        "rejected" if owner == interrupted else "accepted" for owner in ("a", "b", "c")
    ]
    assert [revised(fixture.root, name) for name in (REPAIR, TEST, THIRD)] == [
        interrupted != "a", interrupted != "b", True,
    ]
    assert [owner for owner, _ in fixture.prompts] == ["a", "b", "c"]
    assert not list((fixture.root / engine.STATE_DIRECTORY).glob("pending-*.zip"))


def test_reprovisioning_preserves_earlier_accepted_output(tmp_path, monkeypatch):
    provisions = 0

    def provision(root):
        nonlocal provisions
        provisions += 1
        write(root, RUNTIME, "old environment" if provisions == 1 else "new environment")

    def outcomes(root, selected):
        new_environment = (root / RUNTIME).read_text() == "new environment"
        cases = {
            A: "passed" if revised(root, REPAIR) or (selected == A and new_environment) else "failed",
            B: "passed" if new_environment else "failed",
        }
        return ({selected: cases[selected]} if selected else cases), {}

    def edit(root, owner, scope):
        if owner == "b":
            write(root, RUNTIME, "environment changed by the candidate")
        else:
            write(root, REPAIR, (root / REPAIR).read_text() + "# revised\n")

    fixture = fake(tmp_path, monkeypatch, [ref("a", REPAIR), ref("b", TEST)], outcomes,
                   edit=edit, provision=provision)
    state = fixture.drive(1)
    first, second = state["rounds"][0]["attempts"]
    assert first["decision"] == "accepted"
    assert "discarding and reprovisioning" in second["reason"]
    assert provisions == 2 and revised(fixture.root, REPAIR)


@pytest.mark.parametrize("source_is_origin", [False, True])
def test_d3_returns_stalled_and_source_origin_failures(tmp_path, monkeypatch, source_is_origin):
    def outcomes(root, selected):
        failed = not revised(root, SOURCE)
        origin = SOURCE if source_is_origin else TEST
        frames = [TEST, SOURCE] if source_is_origin or revised(root, TEST) else [TEST]
        return {B: "failed" if failed else "passed"}, {
            B: {"origin": origin, "paths": frames, "detail": "ValueError: Invalid state"},
        }

    author = replace(ref("author", TEST), dependencies=("application",))
    fixture = fake(tmp_path, monkeypatch, [author, ref("application", SOURCE)], outcomes)
    rounds = fixture.drive(2)["rounds"]
    if source_is_origin:
        assert len(rounds) == 1
    else:
        first = rounds[0]["attempts"][0]
        assert (first["owner"], first["verdict"]) == ("author", "stalled")
    [body] = rounds[-1]["attempts"]
    assert (body["owner"], body["recipient"], body["verdict"]) == ("application", "body", "fixed")
    assert revised(fixture.root, SOURCE) and not revised(fixture.root, TEST)


def test_j4_case_with_two_source_owners_is_not_handed_off(tmp_path, monkeypatch):
    second_source = "src/cleanup.py"
    author = replace(ref("author", TEST), dependencies=("application", "cleanup"))
    fixture = fake(tmp_path, monkeypatch, [
        author, ref("application", SOURCE), ref("cleanup", second_source),
    ], None, files={
        TEST: (
            "import pytest\n"
            "from src import cleanup, subject\n\n"
            "@pytest.fixture\n"
            "def resource():\n"
            "    yield\n"
            "    cleanup.release()\n\n"
            "def test_subject(resource):\n"
            "    subject.run()\n"
        ),
        SOURCE: "def run():\n    raise ValueError('call failed')\n",
        second_source: "def release():\n    raise RuntimeError('cleanup failed')\n",
    })
    monkeypatch.setattr(engine, "subprocess", subprocess)
    monkeypatch.setattr(engine.VerifyRunner, "feedback_test_command", lambda *_: (
        [sys.executable, "-m", "pytest", "-q", "checks"],
        fixture.root, {**os.environ, "PYTHONPATH": str(fixture.root), "PYTEST_DISABLE_PLUGIN_AUTOLOAD": "1"}, 30,
    ))
    [record] = fixture.drive(1)["rounds"]
    [suite] = record["runs"]
    assert suite["cases"][B] == "failed" and len(suite["fingerprints"][B]) == 2
    assert record["attempts"] == [] and fixture.prompts == []


def setup_claim_project(project_factory, *, write_test=False, stale_stdout=False):
    tests = """\
from stub_app import subject

def test_subject():
    actual = subject.value()
    assert actual is not None, "blocked before the comparison"
    assert actual == 7, "reached the comparison"
"""
    source = "def value():\n    return None\n"
    body_fix = {APP: "def value():\n    return 8\n"}
    body_outputs = (APP,)
    if write_test:
        body_fix["checks/test_body_owned.py"] = "def test_body_owned():\n    assert True\n"
        body_outputs += ("checks/test_body_owned.py",)
    claim = json.dumps({"case": f"{TEST_FILE}::test_subject",
                        "path": APP, "reason": "value returns no result before the comparison"})
    pipeline, root, trace, _ = project_factory(
        rounds=1 if write_test else 2,
        initial={"case": {TEST_FILE: tests}, "application": {APP: source}},
        owned={"case": (TEST_FILE,), "application": body_outputs},
        fixes={"case": {"direct": {CLAIM: claim}}, "application": {"files": body_fix}},
    )
    if stale_stdout:
        stale = json.dumps({"case": f"{TEST_FILE}::test_subject",
                            "path": "src/obsolete.py", "reason": "stale report"})
        script = trace.with_name("ai.py")
        script.write_text(script.read_text() + (
            '\nif part == "feedback" and owner == "case" and "AssertionError: blocked before the comparison" in prompt:\n'
            '    print("paths: []")\n'
            f'    print({("CODD_TEST_FEEDBACK_CLAIM " + stale)!r})\n'
        ))
    lister = pipeline.task_lister
    pipeline.task_lister = lambda project: [
        replace(task, dependencies=("application",)) if task.task_id == "case" else task
        for task in lister(project)
    ]
    return pipeline, root, trace


def test_y3_claim_returns_to_dependency_and_retains_progress(project_factory, monkeypatch):
    pipeline, root, _ = setup_claim_project(project_factory)
    rerun = pipeline._reimplement_tasks
    observed = []

    def remember(project, tasks, prompt, config, **kwargs):
        observed.append((tasks[0].task_id, prompt, (root / TEST_FILE).read_bytes()))
        return rerun(project, tasks, prompt, config, **kwargs)

    monkeypatch.setattr(pipeline, "_reimplement_tasks", remember)
    pipeline.run(root)
    first, second = feedback(root)["rounds"]
    assert [(a["owner"], a["decision"]) for a in first["attempts"]] == [
        ("case", "declined"), ("application", "accepted"),
    ]
    assert first["attempts"][1]["verdict"] == "progressed"
    assert first["attempts"][1]["recipient"] == "body"
    assert "return 8" in (root / APP).read_text()
    assert all(content == (root / TEST_FILE).read_bytes() for _, _, content in observed)
    assert [owner for owner, _, _ in observed] == ["case", "application", "case"]
    assert CLAIM in observed[0][1] and '{"case":' in observed[0][1]
    assert "CODD_TEST_FEEDBACK_CLAIM" not in observed[0][1]
    assert "AssertionError: reached the comparison" in observed[-1][1]
    assert second["reused_suites"][0]["purpose"] == "round 2 suite"


def test_y4_body_turn_rejects_writes_even_to_its_own_test(project_factory):
    pipeline, root, _ = setup_claim_project(project_factory, write_test=True)
    pipeline.run(root)
    [record] = feedback(root)["rounds"]
    _, body = record["attempts"]
    assert body["decision"] == "rejected"
    assert "write outside declared outputs" in body["reason"]
    assert "return None" in (root / APP).read_text()
    assert not (root / "checks/test_body_owned.py").exists()


def test_j3_file_writer_uses_json_despite_stale_stdout_and_usage_logging(project_factory, monkeypatch):
    pipeline, root, _ = setup_claim_project(project_factory, stale_stdout=True)
    monkeypatch.setenv("CODD_AI_USAGE_LOG", "usage/ai.jsonl")
    monkeypatch.setenv("GIT_CONFIG_GLOBAL", os.devnull)
    monkeypatch.setenv("GIT_CONFIG_NOSYSTEM", "1")
    subprocess.run(["git", "init", "-q", "--template="], cwd=root, check=True)
    rerun = pipeline._reimplement_tasks

    def with_capture(*args, **kwargs):
        with monkeypatch.context() as patch:
            patch.setattr(ai_invoke, "is_file_writing_agent", lambda argv: argv[0] == sys.executable)
            return rerun(*args, **kwargs)

    monkeypatch.setattr(pipeline, "_reimplement_tasks", with_capture)
    pipeline.run(root)
    first, _ = feedback(root)["rounds"]
    assert [a["decision"] for a in first["attempts"]] == ["declined", "accepted"]
    assert first["attempts"][0]["claim"]["path"] == APP
    assert (root / "usage/ai.jsonl").is_file()


@pytest.mark.parametrize("depends_on_body", [False, True])
def test_h2_claim_is_scoped_to_one_case_and_uses_the_test_files_dependencies(
    tmp_path, monkeypatch, depends_on_body,
):
    other = f"{TEST}::test_other"

    def outcomes(root, selected):
        cases = {B: "passed" if revised(root, SOURCE) else "failed", other: "failed"}
        return ({selected: cases[selected]} if selected else cases), {
            B: {"origin": HELPER, "paths": [TEST, HELPER]},
            other: {"origin": HELPER, "paths": [TEST, HELPER]},
        }

    def edit(root, owner, scope):
        if owner == "helper":
            write(root, f"{engine.STATE_DIRECTORY}/claims/1-1.json", json.dumps({
                "case": B, "path": SOURCE, "reason": "source implementation causes the helper error",
            }))
        else:
            write(root, SOURCE, "# revised\n")

    # An opposite dependency on the helper exposes both mistaken directions.
    test = replace(ref("test", TEST), dependencies=("body",) if depends_on_body else ())
    helper = replace(ref("helper", HELPER), dependencies=() if depends_on_body else ("body",))
    fixture = fake(tmp_path, monkeypatch, [test, helper, ref("body", SOURCE)], outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert record["attempts"][0]["decision"] == "declined"
    if depends_on_body:
        _, body = record["attempts"]
        assert body["decision"] == "accepted"
        assert [failure["case"] for failure in body["returned_failures"]] == [B]
    else:
        assert [owner for owner, _ in fixture.prompts] == ["helper"]


def test_h3_claim_can_follow_codd_usage_appends_to_a_new_directory(tmp_path, monkeypatch):
    from codd.ai_usage import usage_session, usage_trial

    monkeypatch.setenv("CODD_AI_USAGE_LOG", "usage/log.jsonl")

    def outcomes(root, selected):
        return {B: "passed" if revised(root, SOURCE) else "failed"}, {}

    def edit(root, owner, scope):
        if owner == "body":
            write(root, SOURCE, "# revised\n")
            return
        with usage_session(project_root=root), usage_trial("prompt", "stub", ["stub"]):
            write(root, f"{engine.STATE_DIRECTORY}/claims/1-1.json", json.dumps({
                "case": B, "path": SOURCE, "reason": "source defect",
            }))
        assert (root / "usage/log.jsonl").is_file()
        raise RuntimeError("AI command did not produce any file changes")

    test = replace(ref("test", TEST), dependencies=("body",))
    fixture = fake(tmp_path, monkeypatch, [test, ref("body", SOURCE)], outcomes, edit=edit)
    [record] = fixture.drive(1)["rounds"]
    assert [attempt["decision"] for attempt in record["attempts"]] == ["declined", "accepted"]


def test_h4_fingerprint_matches_full_evidence_masking():
    def signature(first, function="parse", code=401):
        return engine._failure_fingerprint({
            "detail": f"{first}\n    in {function}\nFinal exception: status {code}",
        })

    first = "Invalid key 123456 0xeeeeaaaa address at 0xf0"
    assert signature(first) == signature("Invalid key 999999 0xffffaaaa address at 0x12")
    assert signature(first) != signature("Missing key 123456 0xeeeeaaaa address at 0xf0")
    assert signature(first) != signature(first, function="validate")
    assert signature(first) != signature(first, code=403)


def test_h5_body_turn_does_not_overwrite_rejected_test_diagnostics(tmp_path, monkeypatch):
    def outcomes(root, selected):
        cases = {A: "failed", B: "passed" if revised(root, SOURCE) else "failed"}
        details = {
            A: {"detail": "rejected candidate evidence" if revised(root, REPAIR) else "initial failure"},
            B: {"origin": SOURCE, "paths": [TEST, SOURCE]},
        }
        return ({selected: cases[selected]} if selected else cases), details

    def edit(root, owner, scope):
        assert owner == "mixed"
        path = REPAIR if scope.allows(root / REPAIR) else SOURCE
        write(root, path, (root / path).read_text() + "\n# revised\n")

    foreign = replace(ref("foreign", TEST), dependencies=("mixed",))
    fixture = fake(tmp_path, monkeypatch, [foreign, ref("mixed", REPAIR, SOURCE)], outcomes, edit=edit)
    first, second = fixture.drive(2)["rounds"]
    assert [(a["recipient"], a["decision"]) for a in first["attempts"]] == [
        ("test", "rejected"), ("body", "accepted"),
    ]
    assert second["attempts"][0]["recipient"] == "test"
    assert "After your previous change" in fixture.prompts[-1][1]
    assert "rejected candidate evidence" in fixture.prompts[-1][1]


@pytest.mark.parametrize("same_failure", [False, True])
def test_y5_rejected_candidate_failure_is_delivered_on_retry(tmp_path, monkeypatch, same_failure):
    def outcomes(root, selected):
        detail = "candidate encounters a later comparison" if revised(root, TEST) and not same_failure else "initial failure"
        return {B: "failed"}, {B: {"detail": detail}}

    fixture = fake(tmp_path, monkeypatch, [ref("test", TEST)], outcomes)
    first, second = fixture.drive(2)["rounds"]
    original, retry = first["attempts"][0], second["attempts"][0]
    assert original["decision"] == retry["decision"] == "rejected"
    assert not revised(fixture.root, TEST)
    assert original["reason"] == "owner's failures and errors did not decrease"
    assert "After your previous change" in fixture.prompts[1][1]
    assert ("initial failure" if same_failure else "candidate encounters a later comparison") in original["candidate_failure"]
    assert (fixture.root / original["candidate_failure_path"]).is_file()


def test_y5_retry_includes_failures_seen_only_in_candidate_isolation(tmp_path, monkeypatch):
    def outcomes(root, selected):
        candidate = revised(root, TEST)
        details = {B: {"detail": "candidate isolation fails" if candidate else "initial failure"}}
        return {B: "passed" if candidate and not selected else "failed"}, details

    fixture = fake(tmp_path, monkeypatch, [ref("test", TEST)], outcomes)
    first, _ = fixture.drive(2)["rounds"]
    [attempt] = first["attempts"]
    assert attempt["suite_after"] == 0 and attempt["isolated_after"] == 1
    assert attempt["reason"] == "isolated failures and errors did not decrease"
    assert "candidate isolation fails" in fixture.prompts[1][1]
    assert "candidate isolation fails" in (fixture.root / attempt["candidate_failure_path"]).read_text()


@pytest.mark.parametrize("resume", [False, True])
def test_y6_reuses_previous_rounds_final_suite(tmp_path, monkeypatch, resume):
    second_case = TEST + "::test_remaining"

    def outcomes(root, selected):
        cases = {B: "passed" if revised(root, TEST) else "failed", second_case: "failed"}
        return ({selected: cases[selected]} if selected else cases), {}

    def edit(root, owner, outputs):
        write(root, TEST, (root / TEST).read_text() + "# revised\n")

    fixture = fake(tmp_path, monkeypatch, [ref("test", TEST)], outcomes, edit=edit)
    if resume:
        fixture.drive(1)
    first, second = fixture.drive(2, resume=resume)["rounds"]
    assert first["attempts"][0]["decision"] == "accepted"
    assert second["attempts"][0]["decision"] == "rejected"
    assert all(run["purpose"] != "round 2 suite" for run in second["runs"])
    assert second["reused_suites"][0]["from"].endswith("(candidate suite)")


def test_y6_reruns_when_the_final_suite_used_a_rejected_tree(tmp_path, monkeypatch):
    fixture = fake(tmp_path, monkeypatch, [ref("test", TEST)], lambda *_: ({B: "failed"}, {}))
    first, second = fixture.drive(2)["rounds"]
    assert first["attempts"][0]["decision"] == "rejected"
    assert second["runs"][0]["purpose"] == "round 2 suite"
    assert "reused_suites" not in second
