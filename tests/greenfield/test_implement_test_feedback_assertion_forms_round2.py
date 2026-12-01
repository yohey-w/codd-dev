"""Y14–Y16 at the feedback boundary with a scripted pipeline and test runner."""

from pathlib import Path
from textwrap import dedent

import pytest

from .test_implement_test_feedback_assertion_forms_review import ADAPTER, preserves, source
from .test_implement_test_feedback_w21b_review import B, TEST, attempts, fake, ref, write


DECREASED = f"test functions, assertions or coverage markers decreased in {TEST}"


def check_feedback(tmp_path, monkeypatch, original, candidate, *, decision, reason, unstable=False):
    runs = []

    def outcomes(root, selected):
        content = (root / TEST).read_text()
        assert content in (original, candidate)
        revised = content == candidate
        runs.append((revised, selected))
        return {B: "passed" if revised or (unstable and selected) else "failed"}, {}

    def edit(root, owner, scope):
        assert owner == "author" and scope.allows(Path(TEST))
        write(root, TEST, candidate)

    case = fake(tmp_path, monkeypatch, [ref("author", TEST)], outcomes, files={TEST: original}, edit=edit)
    assert attempts(case.drive(1)) == [("author", decision, reason)]
    expected = [(False, ""), (False, B)]
    if decision == "accepted":
        expected.extend([(True, ""), (True, ""), (True, B)])
        if unstable:
            expected.extend([(True, B), (True, B)])
    assert runs == expected
    assert (case.root / TEST).read_text() == (candidate if decision == "accepted" else original)


@pytest.mark.parametrize("assertion", [
    pytest.param("assert (lambda observe=item: observe())()", id="lambda-default"),
    pytest.param("assert all(item() for _ in (0,))", id="comprehension-body"),
])
@pytest.mark.parametrize("unstable", [True, False], ids=["unstable-case", "regular-file"])
def test_y14_opaque_loop_reads_do_not_create_assertion_copies(tmp_path, monkeypatch, assertion, unstable):
    original = source(f'item = read("required")\n{assertion}\n{assertion}')
    candidate = source(f'for item in (read("optional"), read("alternate")):\n    {assertion}')
    reason = f"unstable test assertions changed: {B}" if unstable else DECREASED
    check_feedback(tmp_path, monkeypatch, original, candidate, decision="rejected", reason=reason,
                   unstable=unstable)


def test_y14_renamed_loop_cannot_compensate_for_a_deleted_assertion(tmp_path, monkeypatch):
    original = source(dedent('''\
        def normalize(item):
            return item

        for item in ("a", "b", "c"):
            assert present(normalize(item))
            assert healthy(normalize(item))
    '''))
    candidate = original.replace('for item in', 'for sample in').replace(
        'assert present(normalize(item))', 'assert present(normalize(sample))',
    ).replace('        assert healthy(normalize(item))\n', '')
    check_feedback(tmp_path, monkeypatch, original, candidate, decision="rejected", reason=DECREASED)


def test_residual_read_in_assignment_form_prevents_copying_the_written_form():
    original = "snapshot = item\nassert check(snapshot)\nassert check(snapshot)"
    candidate = "snapshot = item\nfor item in (a, b):\n    assert check(snapshot)"
    assert not preserves(original, candidate)


def test_opaque_inner_target_prevents_expanding_an_independent_outer_target():
    original = "assert check(a, lambda: inner())\nassert check(b, lambda: inner())"
    candidate = dedent('''\
        for outer in (a, b):
            for inner in (c, d):
                assert check(outer, lambda: inner())
    ''')
    assert not preserves(original, candidate)


@pytest.mark.parametrize("extra", [
    pytest.param("for item in cleanups:\n    clean(item)", id="separate-loop"),
    pytest.param("metadata = [item.tag for item in observations]", id="comprehension-target"),
    pytest.param("observer = lambda item: item.tag", id="lambda-parameter"),
])
def test_y15_unrelated_bindings_allow_grouping_in_both_checks(tmp_path, monkeypatch, extra):
    original = 'assert read("a").ok()\nassert read("b").ok()\n' + extra
    candidate = 'for item in (read("a"), read("b")):\n    assert item.ok()\n' + extra
    check_feedback(tmp_path, monkeypatch, source(original), source(candidate), decision="accepted",
                   reason="unstable tests passed the suite and isolated checks", unstable=True)


@pytest.mark.parametrize("candidate", [
    pytest.param(
        "for item in (a, b):\n    assert check(item)\n    for item in cleanups:\n        clean(item)",
        id="contains-loop",
    ),
    pytest.param(
        "for item in cleanups:\n    for item in (a, b):\n        assert check(item)",
        id="contained-in-loop",
    ),
])
def test_y15_nested_loops_with_the_same_target_are_not_expanded(candidate):
    assert not preserves("assert check(a)\nassert check(b)", candidate)


def test_y16_file_match_across_functions_does_not_relax_regular_feedback(tmp_path, monkeypatch):
    original = source('assert check("a")') + '\ndef helper():\n    assert check("b")\n'
    candidate = source("helper()") + (
        '\ndef helper():\n    for item in ("a", "b"):\n        assert check(item)\n'
    )
    assert ADAPTER.preserves_file_assertions(TEST, original.encode(), candidate.encode(), callable_assertions=())
    check_feedback(tmp_path, monkeypatch, original, candidate, decision="rejected", reason=DECREASED)
