from pathlib import Path

import pytest
import yaml

from codd.greenfield.pipeline import (
    GreenfieldPipeline,
    ImplementTaskRef,
    StageError,
    _enforce_stage_coverage_gate,
    format_greenfield_result,
    load_session,
    new_session,
    save_session,
)
from codd.greenfield.written_files import collect_task_writes, record_task_writes


VB = "VB-READ-STATUS"
REASON = "only_a_person_can_confirm"
MARKER = f"# codd: blocked vb={VB} reason={REASON}\n"
COVERING_TEST = (
    "from src.status import read_status\n\n"
    f"# codd: covers vb={VB}\n"
    "def test_read_status():\n"
    "    assert read_status() == 'ready'\n"
)


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project(root):
    config = {
        "project": {"name": "status", "language": "python"},
        "scan": {"test_dirs": ["tests/"], "source_dirs": ["src/"]},
        "ai_command": "in-process-fake-engine",
    }
    _write(root, "codd/codd.yaml", yaml.safe_dump(config))
    design = "docs/test/test_strategy.md"
    _write(root, design, f"# Test Strategy\n\n| VB | Behavior |\n| --- | --- |\n| {VB} | Read status |\n")
    _write(root, "src/status.py", "def read_status():\n    return 'ready'\n")
    return config, design


def _assert_authoring_guidance(text):
    assert "CoDD prepares the project's test environment, including dependencies and any required browser" in text
    assert "and runs the tests" in text
    assert "An authoring environment limitation is not a blocker" in text
    assert "still write the tests using the method specified by the test strategy" in text
    assert "Do not substitute a check at a lower layer" in text
    assert "no execution of the project's tests can observe it" in text
    assert "A blocked marker records an unverified behavior" in text
    assert "its reason in the completion report" in text


@pytest.mark.parametrize("replace_blocker", [True, False], ids=["covers", "still-blocked"])
def test_blocked_only_reasks_test_writer_once_across_resume(tmp_path, monkeypatch, replace_blocker):
    config, design = _project(tmp_path)
    path = _write(tmp_path, "tests/test_status.py", MARKER)
    source = tmp_path / "src/status.py"
    # The mixed owner wrote this test even though only its source output was
    # declared. A different task tied to the canonical VB doc owns another test.
    source_design = "docs/design/status.md"
    _write(tmp_path, source_design, "# Status\nRead the current status.\n")
    writer = ImplementTaskRef("status", source_design, expected_outputs=("src/status.py",))
    other = ImplementTaskRef("other", design, expected_outputs=("tests/test_other.py",))

    session = new_session({})
    for stage in session["stages"].values():
        stage["status"] = "done"
    record = session["stages"]["implement"]
    record.update(status="failed", units={writer.task_id: "done", other.task_id: "done"})
    record_task_writes(record, writer, collect_task_writes(tmp_path, [path]), config)
    save_session(tmp_path, session)

    prompts = []

    def fake_engine(command, prompt, **kwargs):
        prompts.append(prompt)
        response = COVERING_TEST if replace_blocker else MARKER
        return f"=== FILE: tests/test_status.py ===\n{response}"

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake_engine)
    messages = []
    oracle_calls = []

    def resume():
        pipe = GreenfieldPipeline(task_lister=lambda _: [writer, other], echo=messages.append)
        monkeypatch.setattr(pipe, "_ensure_test_runner", lambda _: None)
        monkeypatch.setattr(pipe, "_enforce_implement_oracle_gate", lambda *_: oracle_calls.append(True))
        return pipe.run(tmp_path, resume=True)

    result = resume()
    assert result.status == "success", format_greenfield_result(result, "text")
    assert len(prompts) == 1
    assert oracle_calls == [True, True]
    prompt = prompts[0]
    assert "Reconsider the following verifiable behaviors" in prompt
    assert f"{VB} (reason={REASON})" in prompt
    _assert_authoring_guidance(prompt)
    assert source.read_text() == "def read_status():\n    return 'ready'\n"
    if replace_blocker:
        assert f"# codd: covers vb={VB}" in path.read_text()
        assert "1 covered / 0 blocked / 1 verifiable behavior(s) — OK" in "\n".join(messages)
        assert "remain unverified" not in format_greenfield_result(result, "text")
    else:
        detail = f"1 blocked verifiable behavior(s) remain unverified — {VB} (reason={REASON})"
        assert f"Test coverage gate: {detail}" in messages
        assert format_greenfield_result(result, "text").splitlines()[0].endswith(detail)
        assert result.to_dict()["blocked_vb_summary"] == detail

    # Resume at implement again, with units already done and the checkpoint
    # carrying the first request. Also exercise the verdict-only candidate gate.
    session = load_session(tmp_path)
    session["stages"]["implement"]["status"] = "failed"
    save_session(tmp_path, session)
    assert resume().status == "success"
    _enforce_stage_coverage_gate(tmp_path, coverage_gate=True, echo=messages.append)
    assert len(prompts) == 1


@pytest.mark.parametrize(
    "markers, coverage_lines",
    [
        (COVERING_TEST, ["Test coverage gate: 1 covered / 0 blocked / 1 verifiable behavior(s) — OK"]),
        (
            MARKER + COVERING_TEST,
            [
                "Test coverage gate: 1 covers/blocked marker conflict(s) (project-wide, counted as blocked).",
                f"  {VB} — covers: tests/test_status.py; blocked: tests/test_status.py. "
                "Remove stale blocked markers if the covering tests prove this behavior. "
                "Otherwise, correct the covers markers to match what the tests prove.",
                "Test coverage gate: 0 covered / 1 blocked / 1 verifiable behavior(s) — OK",
            ],
        ),
    ],
    ids=["all-covers", "conflict"],
)
def test_covering_marker_leaves_gate_and_reruns_unchanged(tmp_path, markers, coverage_lines):
    _project(tmp_path)
    _write(tmp_path, "tests/test_status.py", markers)
    messages, requests = [], []
    _enforce_stage_coverage_gate(
        tmp_path, coverage_gate=True, echo=messages.append,
        scope_resolver=lambda _: None, rerun=lambda *args: requests.append(args),
        authenticity_profile=GreenfieldPipeline()._resolve_layout_profile(tmp_path),
    )
    assert requests == []
    assert messages == coverage_lines + [
        "Test coverage gate: `covers` markers span 1 test file(s) (most-marked: tests/test_status.py×1).",
        "Test coverage gate: marker authenticity OK (0 file(s) stage-1-only).",
    ]


def test_uncovered_gate_explains_when_to_record_a_blocker(tmp_path):
    _project(tmp_path)
    messages = []
    with pytest.raises(StageError, match="coverage gate failed"):
        _enforce_stage_coverage_gate(tmp_path, coverage_gate=True, echo=messages.append)
    guidance = next(line for line in messages if "reason=..." in line)
    _assert_authoring_guidance(guidance)
    assert "only when the project's test run cannot observe it" in guidance
    assert "or opt out" not in guidance


def test_authenticity_rework_reasks_a_new_blocker_once(tmp_path):
    _project(tmp_path)
    path = _write(
        tmp_path, "tests/test_status.py",
        f"# codd: covers vb={VB}\ndef test_read_status():\n    pass\n",
    )
    requests, messages = [], []

    def fake_rerun(feedback, _scope, rows):
        requests.append(feedback)
        if rows is None:
            path.write_text(MARKER, encoding="utf-8")

    _enforce_stage_coverage_gate(
        tmp_path, coverage_gate=True, echo=messages.append,
        scope_resolver=lambda _: None, rerun=fake_rerun,
        authenticity_profile=GreenfieldPipeline()._resolve_layout_profile(tmp_path),
    )
    assert len(requests) == 2
    assert "marker-authenticity gate" in requests[0]
    assert f"{VB} (reason={REASON})" in requests[1]
    assert f"Test coverage gate: 1 blocked verifiable behavior(s) remain unverified — {VB} (reason={REASON})" in messages


def test_empty_vb_registry_keeps_existing_gate_verdicts(tmp_path):
    messages = []
    _enforce_stage_coverage_gate(tmp_path, coverage_gate=True, echo=messages.append)
    assert messages == [
        "Test coverage gate: no VB table found in test documents — nothing to audit.",
        "Test coverage gate: marker authenticity OK (0 file(s) stage-1-only).",
    ]
    _write(tmp_path, "docs/test/test_strategy.md", "# Test Strategy\n")
    with pytest.raises(StageError, match="requires a non-empty canonical VB registry"):
        _enforce_stage_coverage_gate(tmp_path, coverage_gate=True, echo=messages.append)


def test_test_authoring_prompt_reaches_fake_engine(tmp_path, monkeypatch):
    from codd.implementer import implement_tasks

    _, design = _project(tmp_path)
    prompts = []

    def fake_engine(command, prompt, **kwargs):
        prompts.append(prompt)
        return f"=== FILE: tests/test_status.py ===\n{COVERING_TEST}"

    monkeypatch.setattr("codd.generator._invoke_ai_command", fake_engine)
    implement_tasks(tmp_path, design=design, output_paths=["tests/test_status.py"], use_derived_steps=False)
    assert len(prompts) == 1
    prompt = prompts[0]
    assert "2. ASSERTION QUALITY" in prompt and "3. COVERAGE IS THE COMPLETION CONDITION" in prompt
    _assert_authoring_guidance(prompt)
    assert "Do NOT write a test that reads a record a person fills in" in prompt
