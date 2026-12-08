"""Feedback ignores new empty directories when checking output scope."""

from pathlib import Path
from textwrap import indent

import pytest

from codd.greenfield import implement_test_feedback as engine

from .test_implement_test_feedback import FIXED, TEST_FILE, feedback, project_factory
from .test_implement_test_feedback_runtime_products import _file_writer


def _project(project_factory, mutation, *, capture="text"):
    fix = {"direct": {TEST_FILE: "# codd: covers vb=VB-observe\n" + FIXED}}
    if capture == "text":
        fix = {"files": {TEST_FILE: FIXED}}
    pipeline, root, trace, _ = project_factory(rounds=1, fixes={"case": fix})
    script = trace.with_name("ai.py")
    with script.open("a", encoding="utf-8") as stream:
        stream.write('\nif part == "feedback":\n' + indent(mutation, "    ") + "\n")
    return pipeline, root


def _attempt(root):
    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    return attempt


@pytest.mark.parametrize("capture", ["file-writing", "text"])
def test_accepts_fix_with_new_empty_directories(project_factory, monkeypatch, capture):
    pipeline, root = _project(
        project_factory,
        'Path("extra-a").mkdir()\nPath("extra-b").mkdir()\nPath("extra-c/nested/leaf").mkdir(parents=True)',
        capture=capture,
    )
    existing = root / "keep-dir"
    existing.mkdir()
    if capture == "file-writing":
        _file_writer(pipeline, root, monkeypatch)

    result = pipeline.run(root)

    attempt = _attempt(root)
    assert attempt["decision"] == "accepted", attempt["reason"]
    assert attempt["suite_before"] == 1
    assert attempt["suite_after"] == 0
    assert result.status == "success", result.error
    assert not list(root.glob("extra-*"))
    assert existing.is_dir() and not list(existing.iterdir())


@pytest.mark.parametrize(
    ("mutation", "outside"),
    [
        pytest.param('Path("extra").touch()', "extra", id="empty-file"),
        pytest.param('Path("extra").symlink_to("keep-dir")', "extra", id="link"),
        pytest.param(
            'Path("extra/nested").mkdir(parents=True)\nPath("extra/nested/file").write_text("data")',
            "extra, extra/nested, extra/nested/file", id="tree-with-file",
        ),
        pytest.param(
            'Path("extra").mkdir()\nPath("extra/link").symlink_to("missing")',
            "extra, extra/link", id="tree-with-link",
        ),
        pytest.param('Path("keep-file").write_text("changed")', "keep-file", id="modified-file"),
        pytest.param('Path("keep-file").unlink()', "keep-file", id="deleted-file"),
        pytest.param('Path("keep-dir").rmdir()', "keep-dir", id="deleted-directory"),
    ],
)
def test_rejects_other_undeclared_changes(project_factory, mutation, outside):
    pipeline, root = _project(project_factory, mutation)
    (root / "keep-file").write_text("original", encoding="utf-8")
    (root / "keep-dir").mkdir()

    pipeline.run(root)

    attempt = _attempt(root)
    assert (attempt["decision"], attempt["reason"]) == ("rejected", f"write outside declared outputs: {outside}")
    assert not (root / "extra").exists() and not (root / "extra").is_symlink()
    assert (root / "keep-file").read_text(encoding="utf-8") == "original"
    assert (root / "keep-dir").is_dir()


def test_empty_directory_is_gone_before_the_candidate_tests_run(project_factory, monkeypatch):
    candidate = "from pathlib import Path\n\n" + FIXED.replace(
        "assert actual == 7", 'assert actual == 7 and not Path("extra-a").exists()'
    )
    assert candidate.count('Path("extra-a")') == 1
    pipeline, root, trace, _ = project_factory(rounds=1, fixes={"case": {"files": {TEST_FILE: candidate}}})
    with trace.with_name("ai.py").open("a", encoding="utf-8") as stream:
        stream.write('\nif part == "feedback":\n    Path("extra-a/nested").mkdir(parents=True)\n')
    seen = []
    execute = engine._Feedback._execute_tests

    def launch(self, *args, **kwargs):
        seen.append((root / "extra-a").exists())
        return execute(self, *args, **kwargs)

    monkeypatch.setattr(engine._Feedback, "_execute_tests", launch)

    result = pipeline.run(root)

    attempt = _attempt(root)
    assert attempt["decision"] == "accepted", attempt["reason"]
    assert result.status == "success", result.error
    assert len(seen) > 1 and not any(seen)
    assert not (root / "extra-a").exists()


def test_rejects_directory_holding_an_entry_the_snapshot_omits(project_factory):
    pipeline, root = _project(
        project_factory, 'Path("extra-a/__pycache__").mkdir(parents=True)\nPath("extra-a/__pycache__/m.pyc").write_bytes(b"")',
    )

    pipeline.run(root)

    attempt = _attempt(root)
    assert (attempt["decision"], attempt["reason"]) == ("rejected", "write outside declared outputs: extra-a")
    assert not (root / "extra-a").exists()


@pytest.mark.parametrize("capture", ["file-writing", "text"])
@pytest.mark.parametrize("parent_exists", [False, True])
def test_leaves_a_link_swapped_in_after_the_snapshot_to_the_scope_check(
    project_factory, tmp_path, monkeypatch, capture, parent_exists,
):
    from codd.greenfield import implement_test_feedback as engine

    pipeline, root = _project(project_factory, 'Path("probe/nested").mkdir(parents=True)', capture=capture)
    if parent_exists:
        (root / "probe").mkdir()
    if capture == "file-writing":
        _file_writer(pipeline, root, monkeypatch)
    outside = tmp_path / "non-project"
    victim = outside / "nested"
    victim.mkdir(parents=True)
    displaced = tmp_path / "previous-project-directory"
    original_capture = engine._Snapshot.capture
    swaps = []

    def capture_then_swap(self, **kwargs):
        entries = original_capture(self, **kwargs)
        if self.root == root and "probe/nested" in entries and not swaps:
            (root / "probe").rename(displaced)
            (root / "probe").symlink_to(outside, target_is_directory=True)
            swaps.append(True)
        return entries

    monkeypatch.setattr(engine._Snapshot, "capture", capture_then_swap)
    pipeline.run(root)

    assert swaps
    attempt = _attempt(root)
    assert attempt["decision"] == "rejected"
    assert "write outside declared outputs" in attempt["reason"]
    assert victim.is_dir()
    assert (displaced / "nested").is_dir()
