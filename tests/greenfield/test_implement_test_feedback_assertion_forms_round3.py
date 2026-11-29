"""Y17–Y18 using the assertion adapter and a fake pipeline and test runner."""

from pathlib import Path
from textwrap import dedent

import pytest

from codd.languages.adapters import pytest_feedback

from .test_implement_test_feedback_assertion_forms_review import preserves, preserves_file, source
from .test_implement_test_feedback_assertion_forms_round2 import DECREASED, check_feedback
from .test_implement_test_feedback_w21b_review import A, B, REPAIR, TEST, attempts, fake, ref, write


UNSTABLE_CHANGED = f"unstable test assertions changed: {B}"
UNSTABLE_ACCEPTED = "unstable tests passed the suite and isolated checks"


@pytest.mark.parametrize("observation", [
    pytest.param("lambda: verify()", id="lambda"),
    pytest.param("all(verify() for _ in observations)", id="comprehension"),
])
@pytest.mark.parametrize("unstable", [False, True], ids=["regular", "unstable"])
def test_y17_unexpanded_loop_target_cannot_match_an_external_name(tmp_path, monkeypatch, observation, unstable):
    original = f'assert check("left", {observation})\nassert check("right", {observation})'
    candidate = dedent(f'''\
        for sample in ("left", "right"):
            for verify in (fallback, alternate):
                assert check(sample, {observation})
    ''')
    assert not preserves(original, candidate)
    assert not preserves_file(original, candidate)
    check_feedback(
        tmp_path, monkeypatch, source(original), source(candidate), decision="rejected",
        reason=UNSTABLE_CHANGED if unstable else DECREASED, unstable=unstable,
    )


@pytest.mark.parametrize("expected", [
    pytest.param("[item.label for item in expected_rows]", id="comprehension"),
    pytest.param("(lambda item: item.label)(expected_rows[0])", id="lambda"),
])
@pytest.mark.parametrize("unstable", [False, True], ids=["regular", "unstable"])
def test_y17_inner_names_allow_grouping_with_waits(tmp_path, monkeypatch, expected, unstable):
    original = f'assert read("left").match({expected})\nassert read("right").match({expected})'
    candidate = dedent(f'''\
        for item in (read("left"), read("right")):
            wait_until(item, timeout=1)
            assert item.match({expected})
    ''')
    assert preserves(original, candidate)
    assert preserves_file(original, candidate)
    check_feedback(
        tmp_path, monkeypatch, source(original), source(candidate), unstable=unstable,
        decision="accepted" if unstable else "rejected", reason=UNSTABLE_ACCEPTED if unstable else DECREASED,
    )


def test_y17_comprehension_first_iterable_reads_the_outer_name():
    original = "assert [item.label for item in a]\nassert [item.label for item in b]"
    candidate = "for item in (a, b):\n    assert [item.label for item in item]"
    assert preserves(original, candidate)
    assert preserves_file(original, candidate)


def test_y17_branching_aliases_fall_back_without_building_the_full_tree(monkeypatch):
    assignments = "alias0 = value\n" + "".join(
        f"alias{i} = (alias{i - 1}, alias{i - 1})\n" for i in range(1, 25)
    )
    kept = assignments + "assert check(alias24)"
    original = kept + "\nassert verified()"
    tuple_visits = 0

    def visit_tuple(transformer, node):
        nonlocal tuple_visits
        tuple_visits += 1
        assert tuple_visits <= 2_000
        return transformer.generic_visit(node)

    monkeypatch.setattr(pytest_feedback._SubstituteNames, "visit_Tuple", visit_tuple, raising=False)
    assert preserves(original, original + "\nnote = 'diagnostic'")
    assert 0 < tuple_visits <= 2_000
    tuple_visits = 0
    assert not preserves(original, kept)
    assert 0 < tuple_visits <= 2_000
    tuple_visits = 0
    assert not preserves_file(original, original)
    assert 0 < tuple_visits <= 2_000


@pytest.mark.parametrize("elements, preserved", [(1_994, True), (1_995, False)])
def test_y17_expansion_node_limit_counts_the_resulting_shape(elements, preserved):
    literal = "(" + ", ".join("0" for _ in range(elements)) + ")"
    # Assert, Call, Name, Load, Tuple and Load account for six more nodes.
    assert preserves(f"assert check({literal})", f"data = {literal}\nassert check(data)") is preserved


WRITTEN = source('assert check("left")\nassert check("right")')
GROUPED = source('for sample in ("left", "right"):\n    assert check(sample)')


@pytest.mark.parametrize("unstable", [False, True], ids=["regular", "unstable"])
def test_y18_identical_grouping_is_accepted_only_for_unstable_feedback(tmp_path, monkeypatch, unstable):
    check_feedback(
        tmp_path, monkeypatch, WRITTEN, GROUPED, unstable=unstable,
        decision="accepted" if unstable else "rejected", reason=UNSTABLE_ACCEPTED if unstable else DECREASED,
    )


def test_y18_unstable_file_does_not_relax_the_other_file_in_the_same_attempt(tmp_path, monkeypatch):
    runs = []

    def outcomes(root, selected):
        runs.append(selected)
        assert (root / TEST).read_text() == (root / REPAIR).read_text() == WRITTEN
        if selected:
            return {selected: "passed" if selected == B else "failed"}, {}
        return {B: "failed", A: "failed"}, {}

    def edit(root, owner, scope):
        assert owner == "author"
        for path in (TEST, REPAIR):
            assert scope.allows(Path(path))
            write(root, path, GROUPED)

    case = fake(
        tmp_path, monkeypatch, [ref("author", TEST, REPAIR)], outcomes,
        files={TEST: WRITTEN, REPAIR: WRITTEN}, edit=edit,
    )
    state = case.drive(1)
    assert attempts(state) == [
        ("author", "rejected", f"test functions, assertions or coverage markers decreased in {REPAIR}"),
    ]
    [attempt] = state["rounds"][0]["attempts"]
    assert set(attempt["unstable_cases"]) == {B}
    assert runs == ["", B, A]
    assert (case.root / TEST).read_text() == (case.root / REPAIR).read_text() == WRITTEN
