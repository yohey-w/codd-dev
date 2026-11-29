from textwrap import indent

import pytest

from codd.languages.adapters.pytest_feedback import PytestFeedbackAdapter


PATH = "checks/test_observer.py"
CASE = f"{PATH}::test_subject"
ADAPTER = PytestFeedbackAdapter()


def source(body, args=""):
    return f"def test_subject({args}):\n{indent(body, '    ')}\n".encode()


def preserves(before, after, *, args="", callable_assertions=()):
    return ADAPTER.preserves_case_assertions(
        PATH, CASE, source(before, args), source(after, args), callable_assertions=callable_assertions,
    )


THREE_ASSERTIONS = "assert first().check()\nassert second().check()\nassert third().check()"
THREE_SUBJECTS = "a = first()\nb = second()\nc = third()\n"


def test_y1_extract_subject_and_wait():
    assert preserves(
        "assert make().check()",
        "subject = make()\nwait_until(subject, timeout=1)\nassert subject.check()",
    )


@pytest.mark.parametrize("setup, subjects", [("", "(a, b, c)"), ("subjects = (a, b, c)\n", "subjects")])
def test_y2_group_assertions_in_a_literal_loop(setup, subjects):
    candidate = THREE_SUBJECTS + setup + (
        f"for item in {subjects}:\n    wait_until(item, timeout=1)\n    assert item.check()"
    )
    assert preserves(THREE_ASSERTIONS, candidate)
    assert preserves(candidate, THREE_ASSERTIONS)


def test_y3_written_and_expanded_forms_can_match_in_the_same_test():
    before = (
        "result = old_helper()\nsecond = make_second()\n"
        "assert result.status == 200\nassert make_second().count() == 0"
    )
    after = (
        "result = new_helper()\nsecond = make_second()\n"
        "assert result.status == 200\nassert second.count() == 0"
    )
    assert preserves(before, after)
    assert preserves(after, before)


def test_matching_can_reassign_a_candidate_to_another_assertion():
    before = "target = other()\nassert target.check()\nassert make().check()"
    after = "target = make()\nassert make().check()\nassert target.check()"
    assert preserves(before, after)


@pytest.mark.parametrize(
    "before, after",
    [
        ('assert state() == "ready"', 'assert state() in ("ready", "pending")'),
        ("assert make(exact=True).check()", "subject = make()\nassert subject.check()"),
        (THREE_ASSERTIONS, THREE_SUBJECTS + "for item in (a, b):\n    assert item.check()"),
        ("assert make().check()\nassert make().check()", "assert make().check()"),
        (THREE_ASSERTIONS, THREE_SUBJECTS + "assert all(item.check() for item in (a, b, c))"),
        (
            THREE_ASSERTIONS,
            THREE_SUBJECTS + "for item in (a, b, c):\n    item = widen(item)\n    assert item.check()",
        ),
    ],
    ids=["values", "extracted-expression", "missing-element", "duplicate", "all", "rebound-target"],
)
def test_y4_reject_weakened_or_removed_assertions(before, after):
    assert not preserves(before, after)


def nested_loop(rows, columns):
    outer = ", ".join(["first()"] * rows)
    inner = ", ".join(["second()"] * columns)
    return f"for x in [{outer}]:\n    for y in [{inner}]:\n        assert check(x, y)"


def test_y5_arguments_cycles_and_expansion_limit():
    shadowed = "subject = make()\nassert subject.check()"
    assert not preserves("assert make().check()", shadowed, args="subject")
    assert preserves("assert step(subject).check()", "subject = step(subject)\nassert subject.check()")
    assert preserves(
        "assert step(other(subject)).check()",
        "subject = step(peer)\npeer = other(subject)\nassert subject.check()",
    )
    assert preserves("assert check(x, y)", nested_loop(17, 16))
    assert preserves("assert check(first(), second())", nested_loop(16, 16))
    assert not preserves("assert check(first(), second())", nested_loop(17, 16))


@pytest.mark.parametrize(
    "rebind",
    [
        "subject = other()", "subject, _ = other()", "subject += other()", "subject: Object = other()",
        "for subject in others():\n    pass", "with other() as subject:\n    pass",
        "try:\n    call()\nexcept Error as subject:\n    pass", "(subject := other())",
        "global subject", "nonlocal subject", "import other as subject", "from other import subject",
        "match other():\n    case [subject]:\n        pass",
    ],
)
def test_other_bindings_prevent_expansion(rebind):
    assert not preserves(
        "assert make().check()", f"{rebind}\nsubject = make()\nassert subject.check()",
    )


def test_y6_comprehension_only_shadows_reads_in_its_scope():
    before = "assert [item.check() for item in make()] == expected"
    after = "item = make()\nassert [item.check() for item in item] == expected"
    assert preserves(after, after)
    assert preserves(before, after)
    assert not preserves(after, after.replace("item.check()", "widen(item).check()"))
    assert not preserves(before.replace("item.check()", "make().check()"), after)


def test_lambda_default_uses_external_binding_but_body_uses_parameter():
    # Names inside the lambda, including its default expression, are not replaced (G5).
    assert not preserves(
        "assert evaluate(lambda item=make(): item.check())",
        "item = make()\nassert evaluate(lambda item=item: item.check())",
    )


def test_nested_loop_values_use_outer_targets():
    assert preserves(
        "assert check(first(), pair(first()))\nassert check(second(), pair(second()))",
        "for outer in (first(), second()):\n    for inner in [pair(outer)]:\n        assert check(outer, inner)",
    )


def written_metrics(body, *, callable_assertions=()):
    content = b"@mark.skip\n" + source(body) + b"\ndef helper():\n    mark.xfail()\n"
    return ADAPTER.test_metrics(PATH, content, callable_assertions=callable_assertions)


def preserves_file(before, after, *, callable_assertions=()):
    return ADAPTER.preserves_file_assertions(
        PATH, source(before), source(after), callable_assertions=callable_assertions,
    )


@pytest.mark.parametrize("setup, subjects", [("", "(a, b, c)"), ("subjects = [a, b, c]\n", "subjects")])
def test_y9_file_assertions_survive_grouping(setup, subjects):
    bundled = THREE_SUBJECTS + setup + f"for item in {subjects}:\n    assert item.check()"
    assert written_metrics(THREE_ASSERTIONS) == (1, 3, 2)
    assert written_metrics(bundled) == (1, 1, 2)
    assert preserves_file(THREE_ASSERTIONS, bundled)
    assert preserves_file(bundled, THREE_ASSERTIONS)


@pytest.mark.parametrize(
    "body, assertion",
    [
        ("for item in (a, b):\n    item = widen(item)\n    assert item.check()", "assert item.check()"),
        ("for item in make_items():\n    assert item.check()", "assert item.check()"),
        ("for item in (a, b):\n    assert item.check()\nelse:\n    pass", "assert item.check()"),
        ("for item in (a, *others):\n    assert item.check()", "assert item.check()"),
        ("for left, right in [(a, b), (c, d)]:\n    assert check(left, right)", "assert check(left, right)"),
        ("items = (a, b)\nitems = (c, d)\nfor item in items:\n    assert item.check()", "assert item.check()"),
        (nested_loop(17, 16), "assert check(x, y)"),
    ],
)
def test_y9_ineligible_loops_match_as_written(body, assertion):
    assert written_metrics(body) == (1, 1, 2)
    assert preserves_file(assertion, body)
    assert not preserves_file(f"{assertion}\n{assertion}", body)


def test_y9_nested_loop_copies_and_configured_assertions():
    body = "for x in [a, b]:\n    for y in [c, d, e]:\n        compare(x, y)"
    unrolled = "\n".join(f"compare({x}, {y})" for x in "ab" for y in "cde")
    assert written_metrics(body, callable_assertions=("compare",)) == (1, 1, 2)
    assert written_metrics(body) == (1, 0, 2)
    assert preserves_file(unrolled, body, callable_assertions=("compare",))
    assert not preserves_file(f"{unrolled}\ncompare(a, c)", body, callable_assertions=("compare",))

    capped = nested_loop(16, 16)
    assert written_metrics(capped) == (1, 1, 2)
    assert preserves_file("assert check(first(), second())\n" * 256, capped)
    assert not preserves_file("assert check(first(), second())\n" * 257, capped)

    empty = "for item in []:\n    assert item.check()"
    assert written_metrics(empty) == (1, 1, 2)
    assert preserves_file(empty, "pass")
    assert not preserves_file("assert item.check()", empty)


def test_y9_assertions_keep_their_own_function_scope():
    body = """items = [a, b]
for item in items:
    def helper():
        item = other()
        assert item.check()
    assert item.check()
"""
    # The nested function also binds `item`, so the loop is not expanded (G4).
    assert written_metrics(body) == (1, 2, 2)
    assert preserves_file("assert item.check()\n" * 2, body)
    assert not preserves_file("assert item.check()\n" * 3, body)
    assert not preserves(body, "assert a.check()\nassert b.check()")


def test_file_matching_rejects_unreadable_or_unsupported_files():
    valid = source("assert ok()")
    invalid = b"def test_subject("
    assert not ADAPTER.preserves_file_assertions(PATH, valid, invalid, callable_assertions=())
    assert not ADAPTER.preserves_file_assertions(PATH, invalid, valid, callable_assertions=())
    assert not ADAPTER.preserves_file_assertions("checks/observer.txt", valid, valid, callable_assertions=())


def test_y10_expand_local_assignment_through_loop_target():
    before = 'assert r("a").cell().ok()\nassert r("b").cell().ok()'
    after = (
        'for row in (r("a"), r("b")):\n'
        '    cell = row.cell()\n'
        '    wait_until(cell, timeout=1)\n'
        '    assert cell.ok()'
    )
    assert preserves(before, after)


@pytest.mark.parametrize(
    "before, after",
    [
        ('assert ready(), "old"', 'assert ready(), "new"'),
        ('assert ready()', 'assert ready(), "new"'),
        ('assert ready(), "old"', 'assert ready()'),
    ],
    ids=["changed", "added", "removed"],
)
def test_y12_reject_message_only_changes(before, after):
    assert not preserves(before, after)


def test_y12_reject_weakened_expression_with_unchanged_message():
    assert not preserves('assert ready(), "state"', 'assert ready() or pending(), "state"')
