"""Y13 regressions for bindings, nested expansion, and written assertions."""

from textwrap import indent

import pytest

from codd.languages.adapters import pytest_feedback
from tests.greenfield.test_implement_test_feedback_w21b_review import B, TEST, attempts, fake, ref, write


ADAPTER = pytest_feedback.PytestFeedbackAdapter()


def source(body, args=""):
    return f"def test_subject({args}):\n{indent(body, '    ')}\n"


def preserves(before, after, *, args="", calls=()):
    return ADAPTER.preserves_case_assertions(
        TEST, B, source(before, args).encode(), source(after, args).encode(), callable_assertions=calls,
    )


def expanded_count(body, *, args=""):
    return ADAPTER.expanded_assertion_count(TEST, source(body, args).encode(), callable_assertions=())


@pytest.mark.parametrize("binding", [
    "def subject():\n    return fallback",
    "class subject:\n    state = fallback",
    "def helper(value=(subject := fallback)):\n    pass",
    "helper = lambda value=(subject := fallback): value",
    "@register(subject := fallback)\ndef helper():\n    pass",
    "def helper(subject):\n    return subject",
    "def helper():\n    subject = fallback",
    "observations = [subject for subject in samples]",
])
def test_y13_nested_bindings_prevent_single_assignment_expansion(binding):
    candidate = f"subject = make()\n{binding}\nassert check(subject)"
    assert not preserves("assert check(make())", candidate)


def test_y13_nested_definition_prevents_loop_expansion_and_copy_count():
    original = 'assert make("one")()\nassert make("two")()'
    candidate = (
        'for item in (make("one"), make("two")):\n'
        '    def item():\n'
        '        return True\n'
        '    assert item()'
    )
    assert not preserves(original, candidate)
    assert expanded_count(candidate) == 1


@pytest.mark.parametrize("expression", [
    "all(check({name}) for item in observed)",
    "(lambda item: check({name}))(observed[0])",
])
@pytest.mark.parametrize("binding, padding", [("selected = item", ""), ("for selected in (item,):", "    ")])
def test_y13_substitution_cannot_capture_inner_names(expression, binding, padding):
    original = f"assert {expression.format(name='item')}"
    candidate = f"{binding}\n{padding}assert {expression.format(name='selected')}"
    assert not preserves(original, candidate, args="item, observed")


def test_comprehension_substitution_reaches_only_the_first_iterable():
    original = "assert all(check(item) for item in make())"
    assert preserves(original, "inputs = make()\nassert all(check(item) for item in inputs)")
    assert not preserves(
        "results = [compare(make(), item) for item in observed]",
        "subject = make()\nresults = [compare(subject, item) for item in observed]",
        calls=("compare",),
    )


@pytest.mark.parametrize("args, copies", [("inner", 1), ("", 2)])
def test_y13_inner_targets_do_not_replace_names_in_outer_iterables(args, copies):
    original = 'assert check(make("one"))\nassert check(make("two"))'
    candidate = (
        'for captured in (inner,):\n'
        '    for inner in (make("one"), make("two")):\n'
        '        assert check(captured)'
    )
    assert not preserves(original, candidate, args=args)
    assert expanded_count(candidate, args=args) == copies


def test_loop_target_does_not_expand_an_assignment_outside_its_body():
    original = 'assert check(make("one"))\nassert check(make("two"))'
    candidate = 'snapshot = item\nfor item in (make("one"), make("two")):\n    assert check(snapshot)'
    assert not preserves(original, candidate)


def test_y13_captured_assertion_message_change_is_rejected(tmp_path, monkeypatch):
    body = (
        'with pytest.raises(AssertionError) as error:\n'
        '    assert available, message\n'
        'assert str(error.value) == "denied"'
    )
    original = "import pytest\n" + source(body, "available, message")
    candidate = original.replace("assert available, message", 'assert available, "denied"')
    runs = []

    def outcomes(root, selected):
        revised = (root / TEST).read_text() == candidate
        runs.append((revised, selected))
        return {B: "passed" if revised or selected else "failed"}, {}

    def edit(root, owner, _scope):
        assert owner == "author"
        write(root, TEST, candidate)

    case = fake(tmp_path, monkeypatch, [ref("author", TEST)], outcomes, files={TEST: original}, edit=edit)
    assert attempts(case.drive(1)) == [("author", "rejected", f"unstable test assertions changed: {B}")]
    assert runs == [(False, ""), (False, B)]
    assert (case.root / TEST).read_text() == original


def test_y13_long_alias_chain_allows_unrelated_edits():
    bindings = "\n".join(["alias0 = make()", *(f"alias{i} = alias{i - 1}" for i in range(1, 1101))])
    original = bindings + "\nassert alias1100.check()"
    assert preserves(original, original + "\nnote = 'diagnostic'")
    assert expanded_count(original) == 1
    assert preserves("assert make().check()", bindings + "\nassert alias63.check()")
    assert not preserves("assert make().check()", bindings + "\nassert alias64.check()")


def test_deep_tree_fallback_compares_written_assertion_multiplicity():
    expression = " + ".join(["value"] * 1500)
    assertion = f"assert check(reference, {expression})"
    original = f"reference = make()\n{assertion}\n{assertion}"
    assert preserves(original, original + "\nnote = 'diagnostic'")
    assert not preserves(original, f"reference = make()\n{assertion}")


def test_expanded_count_is_unavailable_if_copy_calculation_recurses(monkeypatch):
    def recurse(*args):
        raise RecursionError

    monkeypatch.setattr(pytest_feedback._AssertionExpansions, "for_assertion", recurse)
    assert expanded_count("for item in (a, b):\n    assert check(item)") is None
