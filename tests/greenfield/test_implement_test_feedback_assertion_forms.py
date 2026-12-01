from pathlib import Path
from textwrap import dedent

import pytest

from .test_implement_test_feedback_w21b_review import B, TEST, attempts, fake, ref, write


def test_y7_candidate_with_waits_and_grouped_assertions_is_accepted(tmp_path, monkeypatch):
    original = """# codd: covers vb=VB-ready
def test_subject():
    assert first().check()
    assert second().check()
    assert third().check()
"""
    candidate = """# codd: covers vb=VB-ready
def test_subject():
    a = first()
    b = second()
    c = third()
    for item in (a, b, c):
        wait_until(item, timeout=1)
        assert item.check()
"""
    runs = []

    def outcomes(root, selected):
        content = (root / TEST).read_text()
        assert content in (original, candidate)
        assert selected in ("", B)
        is_candidate = content == candidate
        runs.append((is_candidate, selected))
        return {B: "passed" if is_candidate or selected else "failed"}, {B: {"detail": "state was pending"}}

    def edit(root, owner, scope):
        assert owner == "author"
        assert scope.allows(Path(TEST))
        write(root, TEST, candidate)

    case = fake(
        tmp_path, monkeypatch, [ref("author", TEST)], outcomes,
        files={TEST: original, "codd/codd.yaml": "scan:\n  test_dirs: [checks]\n",
               "docs/test/behaviors.md": "| VB | Description | Scenario |\n"
               "| --- | --- | --- |\n| VB-ready | Ready state | Observe the state |\n"},
        edit=edit, real_audits=True,
    )
    state = case.drive(1)
    assert attempts(state) == [("author", "accepted", "unstable tests passed the suite and isolated checks")]
    assert "state was pending" in case.prompts[0][1]
    assert any("marker authenticity OK" in message for message in case.messages)
    assert runs == [(False, ""), (False, B), (True, ""), (True, ""), (True, B), (True, B), (True, B)]
    assert (case.root / TEST).read_text() == candidate


WRITTEN = dedent('''\
    def test_subject():
        assert check("a")
        assert check("b")
        assert check("c")
''')
GROUPED = dedent('''\
    def test_subject():
        for item in ("a", "b", "c"):
            assert check(item)
''')
PARAMETRIZED = dedent('''\
    import pytest

    @pytest.mark.parametrize("sample", ["a", "b", "c"])
    def test_subject(sample):
        assert check(sample)
''')
# Keep the original case ID available for the candidate's isolated check.
GROUPED_WITH_CASE_ID = PARAMETRIZED.replace('["a", "b", "c"]', '["a"]').replace(
    '    assert check(sample)\n', '    for item in (sample, "b", "c"):\n        assert check(item)\n',
)


@pytest.mark.parametrize("original, candidate, case_id, accepted", [
    pytest.param(WRITTEN, GROUPED, B, False, id="grouped"),
    pytest.param(GROUPED_WITH_CASE_ID, PARAMETRIZED, f"{B}[a]", True, id="parametrized"),
    pytest.param(WRITTEN, WRITTEN.replace('    assert check("c")\n', ''), B, False, id="deleted"),
    pytest.param(WRITTEN, GROUPED.replace('("a", "b", "c")', '("a", "b")'), B, False, id="short-loop"),
])
def test_y16_file_assertions_in_regular_feedback(
    tmp_path, monkeypatch, original, candidate, case_id, accepted,
):
    runs = []

    def outcomes(root, selected):
        content = (root / TEST).read_text()
        assert content in (original, candidate)
        assert selected in ("", case_id)
        is_candidate = content == candidate
        runs.append((is_candidate, selected))
        if is_candidate and candidate == PARAMETRIZED and not selected:
            return {f"{B}[{sample}]": "passed" for sample in ("a", "b", "c")}, {}
        return {case_id: "passed" if is_candidate else "failed"}, {}

    def edit(root, owner, scope):
        assert owner == "author" and scope.allows(Path(TEST))
        write(root, TEST, candidate)

    case = fake(tmp_path, monkeypatch, [ref("author", TEST)], outcomes, files={TEST: original}, edit=edit)
    state = case.drive(1)
    assert runs[:2] == [(False, ""), (False, case_id)]
    if accepted:
        assert attempts(state) == [("author", "accepted", "failures decreased")]
        assert runs[2:] == [(True, ""), (True, ""), (True, case_id)]
        assert (case.root / TEST).read_text() == candidate
    else:
        assert attempts(state) == [
            ("author", "rejected", f"test functions, assertions or coverage markers decreased in {TEST}"),
        ]
        assert all(not is_candidate for is_candidate, _ in runs)
        assert (case.root / TEST).read_text() == original
