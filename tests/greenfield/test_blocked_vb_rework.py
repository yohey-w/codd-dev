import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from codd import generator
from codd.cli import main
from codd.greenfield import pipeline
from codd.implementer import implement_tasks
from codd.project_types import ProjectCapabilities
from codd.verifiable_behavior_audit import collect_declared_vb_ids, render_vb_contract


VB = "VB-READ-STATUS"
REASON = "only_a_person_can_confirm"
DETAIL = f"{VB} (reason={REASON})"
MARKER = f"# codd: blocked vb={VB} reason={REASON}\n"
COVERING_TEST = (
    "from src.status import read_status\n\n"
    f"# codd: covers vb={VB}\n"
    "def test_read_status():\n"
    "    assert read_status() == 'ready'\n"
)
EMPTY_TEST = f"# codd: covers vb={VB}\ndef test_read_status():\n    pass\n"
NEW_REASON = "needs_manual_confirmation_at_deploy"
DESIGN = "docs/test/test_strategy.md"
TEST = "tests/test_status.py"
SUMMARY = f"1 blocked verifiable behavior(s) at the coverage gate — {DETAIL}"


def _write(root: Path, name: str, text: str) -> Path:
    path = root / name
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(text, encoding="utf-8")
    return path


def _project(root, *, declare_vb=True):
    _write(
        root, "codd/codd.yaml",
        "project: {name: status, language: python}\n"
        "scan: {test_dirs: [tests/], source_dirs: [src/]}\n"
        "ai_command: in-process-fake-engine\n",
    )
    _write(root, "src/status.py", "def read_status():\n    return 'ready'\n")
    if declare_vb:
        _write(root, DESIGN, f"# Test Strategy\n\n| VB | Behavior |\n| --- | --- |\n| {VB} | Read status |\n")


@pytest.fixture
def greenfield(tmp_path, monkeypatch):
    requests, notifications = [], []

    task = pipeline.ImplementTaskRef("status", DESIGN, expected_outputs=(TEST,))
    real_pipeline = pipeline.GreenfieldPipeline

    def run(*, check_runner=None, echo_hook=None, repair_source=None, args=()):
        def fake_engine(command, prompt, **kwargs):
            requests.append(prompt)
            assert repair_source is not None, "the existing tests should not be sent back to the engine"
            return f"=== FILE: {TEST} ===\n{repair_source}"

        monkeypatch.setattr(generator, "_invoke_ai_command", fake_engine)

        def make_pipeline(**kwargs):
            echo = kwargs.pop("echo")

            def report(message):
                if echo_hook is not None:
                    echo_hook(message)
                echo(message)

            instance = real_pipeline(
                **kwargs, task_lister=lambda _: [task], check_runner=check_runner,
                notifier=lambda topic, message: notifications.append((topic, message)),
                echo=report,
            )
            monkeypatch.setattr(instance, "_ensure_test_runner", lambda _: None)
            monkeypatch.setattr(instance, "_enforce_implement_oracle_gate", lambda *_: None)
            return instance

        monkeypatch.setattr(pipeline, "GreenfieldPipeline", make_pipeline)
        return CliRunner().invoke(main, [
            "greenfield", "--path", str(tmp_path), "--resume",
            "--ntfy-topic", "fake-notifier", *args,
        ])

    session = pipeline.new_session({})
    for stage in session["stages"].values():
        stage["status"] = "done"
    session["stages"]["implement"].update(status="failed", units={task.task_id: "done"})
    pipeline.save_session(tmp_path, session)
    return run, requests, notifications


@pytest.mark.parametrize("markers", [MARKER, MARKER + COVERING_TEST], ids=["blocked-only", "coexist"])
def test_reports_remaining_blocked_vbs_without_retry(tmp_path, greenfield, markers):
    _project(tmp_path)
    path = _write(tmp_path, TEST, markers)
    run, requests, _ = greenfield

    result = run()

    assert result.exit_code == 0, result.output
    assert requests == []
    assert path.read_text() == markers
    lines = result.output.splitlines()
    gate = lines.index("Test coverage gate: 0 covered / 1 blocked / 1 verifiable behavior(s) — OK")
    assert lines[gate + 1] == f"  Blocked VB: {DETAIL}"
    assert f"Greenfield autopilot: SUCCESS ({tmp_path}) — {SUMMARY}" in lines


@pytest.mark.parametrize("declare_vb", [True, False], ids=["all-covers", "no-vb"])
def test_no_blockers_preserves_gate_and_success_outputs(tmp_path, greenfield, declare_vb):
    _project(tmp_path, declare_vb=declare_vb)
    if declare_vb:
        _write(tmp_path, TEST, COVERING_TEST)
    run, requests, notifications = greenfield

    result = run()

    assert result.exit_code == 0, result.output
    assert requests == []
    expected = [
        "Test coverage gate: 1 covered / 0 blocked / 1 verifiable behavior(s) — OK",
        f"Test coverage gate: `covers` markers span 1 test file(s) (most-marked: {TEST}×1).",
    ] if declare_vb else [
        "Test coverage gate: no VB table found in test documents — nothing to audit.",
    ]
    expected.append("Test coverage gate: marker authenticity OK (0 file(s) stage-1-only).")
    assert [line for line in result.output.splitlines() if line.startswith("Test coverage gate:")] == expected
    assert f"Greenfield autopilot: SUCCESS ({tmp_path})" in result.output.splitlines()
    session = pipeline.load_session(tmp_path)
    assert session["result"] == {"status": "success", "failed_stage": None, "failed_unit": None, "error": None}
    assert set(session["stages"]["implement"]) == {"status", "detail", "units", "started_at", "finished_at"}
    assert notifications == [
        ("fake-notifier", f"greenfield start: {tmp_path.name}"),
        ("fake-notifier", f"greenfield {tmp_path.name}: implement done (5/9)"),
        ("fake-notifier", f"greenfield {tmp_path.name}: SUCCESS — system built"),
    ]
    json_result = run(args=("--format", "json"))
    assert json_result.exit_code == 0, json_result.output
    _, payload = json_result.output.split("\n{", 1)
    expected_stages = [
        {"name": stage, "status": "done", "detail": ""}
        for stage in ("init", "elicit", "plan", "generate", "implement", "verify", "ci_scaffold", "propagate", "check")
    ]
    expected_stages[4].update(detail="1 task(s) implemented", units={"status": "done"})
    assert json.loads("{" + payload) == {
        "project_root": tmp_path.as_posix(),
        "status": "success",
        "stages": expected_stages,
        "session_path": (tmp_path / ".codd/greenfield_session.yaml").as_posix(),
    }


@pytest.mark.parametrize("markers", [COVERING_TEST, MARKER], ids=["covered", "blocked"])
def test_scan_config_changed_by_final_stage_preserves_success(tmp_path, greenfield, markers):
    _project(tmp_path)
    _write(tmp_path, TEST, markers)
    run, requests, notifications = greenfield
    session = pipeline.load_session(tmp_path)
    session["stages"]["check"]["status"] = "pending"
    pipeline.save_session(tmp_path, session)

    def change_scan(project_root):
        config_path = project_root / "codd/codd.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["scan"]["test_dirs"] = ["../outside"]
        config_path.write_text(yaml.safe_dump(config))
        return "ok"

    result = run(check_runner=change_scan)

    assert result.exit_code == 0, result.output
    success_line = next(line for line in result.output.splitlines() if line.startswith("Greenfield autopilot:"))
    success = f"Greenfield autopilot: SUCCESS ({tmp_path})"
    if markers == MARKER:
        assert success_line in (success, f"{success} — {SUMMARY}")
    else:
        assert success_line == success
    assert yaml.safe_load((tmp_path / "codd/codd.yaml").read_text())["scan"]["test_dirs"] == ["../outside"]
    assert requests == []
    assert notifications[-1][1] == f"greenfield {tmp_path.name}: SUCCESS — system built"
    assert pipeline.load_session(tmp_path)["result"]["status"] == "success"


@pytest.mark.parametrize(
    ("initial", "repair", "reason"),
    [
        (EMPTY_TEST, MARKER, REASON),
        (MARKER + EMPTY_TEST, COVERING_TEST, None),
        (MARKER + EMPTY_TEST, MARKER.replace(REASON, NEW_REASON), NEW_REASON),
    ],
    ids=["adds-blocked", "removes-blocked", "changes-reason"],
)
def test_success_uses_coverage_after_authenticity_rework(tmp_path, greenfield, initial, repair, reason):
    _project(tmp_path)
    _write(tmp_path, TEST, initial)
    run, requests, _ = greenfield

    result = run(repair_source=repair)

    assert result.exit_code == 0, result.output
    assert len(requests) == 1
    assert "REJECTED by the deterministic verifiable-behavior marker-authenticity gate" in requests[0]
    lines = result.output.splitlines()
    rework_ok = lines.index("Test coverage gate: marker authenticity OK after 1 rework round(s) (0 file(s) stage-1-only).")
    success = f"Greenfield autopilot: SUCCESS ({tmp_path})"
    record = pipeline.load_session(tmp_path)["stages"]["implement"]
    if reason is None:
        assert "blocked_vb_summary" not in record
        assert not any(line.startswith("  Blocked VB:") for line in lines[rework_ok + 1:])
    else:
        detail = f"{VB} (reason={reason})"
        summary = f"1 blocked verifiable behavior(s) at the coverage gate — {detail}"
        assert lines[rework_ok + 1] == f"  Blocked VB: {detail}"
        assert record["blocked_vb_summary"] == summary
        success += f" — {summary}"
    assert success in lines


def test_reporting_error_omits_blocked_details_without_failing(tmp_path, greenfield):
    _project(tmp_path)
    _write(tmp_path, TEST, MARKER)
    run, requests, _ = greenfield

    def fail_blocked_report(message):
        if message.startswith("  Blocked VB:"):
            raise OSError("synthetic reporting failure")

    result = run(echo_hook=fail_blocked_report)

    assert result.exit_code == 0, result.output
    assert requests == []
    assert result.output.count("blocked VB report omitted") == 1
    assert f"Greenfield autopilot: SUCCESS ({tmp_path})" in result.output.splitlines()
    assert "blocked_vb_summary" not in pipeline.load_session(tmp_path)["stages"]["implement"]


def test_resume_uses_gate_report_even_if_tests_change(tmp_path, greenfield):
    _project(tmp_path)
    path = _write(tmp_path, TEST, MARKER)
    run, requests, _ = greenfield
    session = pipeline.load_session(tmp_path)
    session["stages"]["check"]["status"] = "pending"
    pipeline.save_session(tmp_path, session)

    def fail_check(_):
        raise pipeline.StageError("synthetic failure after coverage gate")

    interrupted = run(check_runner=fail_check)
    assert interrupted.exit_code == 1, interrupted.output
    assert f"  Blocked VB: {DETAIL}" in interrupted.output.splitlines()
    session = pipeline.load_session(tmp_path)
    assert session["stages"]["implement"]["blocked_vb_summary"] == SUMMARY
    assert session["stages"]["implement"]["status"] == "done"
    path.write_text(COVERING_TEST)
    resumed = run(check_runner=lambda _: "ok")

    assert resumed.exit_code == 0, resumed.output
    assert f"Greenfield autopilot: SUCCESS ({tmp_path}) — {SUMMARY}" in resumed.output.splitlines()
    assert "Test coverage gate:" not in resumed.output
    assert requests == []


def test_opt_out_leaves_blocked_report_absent(tmp_path, greenfield):
    _project(tmp_path)
    _write(tmp_path, TEST, MARKER)
    run, requests, _ = greenfield

    result = run(args=("--no-coverage-gate",))

    assert result.exit_code == 0, result.output
    assert requests == []
    assert "Test coverage gate:" not in result.output
    assert f"Greenfield autopilot: SUCCESS ({tmp_path})" in result.output.splitlines()


def _assert_blocked_authoring_rules(prompt):
    # Check each meaning independently in the caller's own section.
    for phrase in (
        "If the project's test run can observe the behavior, write the tests even if your "
        "authoring environment cannot run them or start a required process or browser.",
        "These authoring environment limitations do not justify a blocked marker",
        "no execution of the project's tests can observe it",
        "only a person can confirm it",
        "A blocked marker records an unverified behavior",
        "greenfield lists the ID and reason of each behavior blocked at the coverage gate",
    ):
        assert phrase in prompt
    assert "After you write the tests, they are run" not in prompt
    assert "CoDD prepares" not in prompt


def test_vb_contract_explains_blocked_without_weakening_the_rules(tmp_path):
    _project(tmp_path)
    contract = render_vb_contract(collect_declared_vb_ids(tmp_path))

    assert "a violation fails the build" in contract
    rule = next(line for line in contract.splitlines() if line.startswith("3. COVERAGE IS THE COMPLETION CONDITION"))
    assert (
        "unless the behavior cannot be observed in the project's test run and has an explicit "
        "`codd: blocked vb=<id> reason=<short_reason>` marker."
    ) in rule
    assert (
        "Outside that exception, a declared id left with no credible covering test is an incomplete test task, "
        "not a passing one."
    ) in rule
    assert "Within the instructions above for this file, do not substitute a check at a lower layer" in contract
    _assert_blocked_authoring_rules(contract)


def test_implementer_explains_blocked_in_its_own_section(tmp_path, monkeypatch):
    _project(tmp_path)
    prompts = []

    def fake_engine(command, prompt, **kwargs):
        prompts.append(prompt)
        return f"=== FILE: {TEST} ===\n{COVERING_TEST}"

    monkeypatch.setattr(generator, "_invoke_ai_command", fake_engine)
    implement_tasks(tmp_path, design=DESIGN, output_paths=[TEST], use_derived_steps=False)

    assert len(prompts) == 1
    prompt = prompts[0]
    rules = prompt.split("Verifiable-behavior traceability markers", 1)[1].split("Scoped assertions", 1)[0]
    assert "the implement stage gate fails the build on any gap" in rules
    assert "Never leave a declared VB silently uncovered." in rules
    _assert_blocked_authoring_rules(rules)
    human_check = next(line for line in prompt.splitlines() if "If a DECLARED verifiable behavior" in line)
    assert "can only be confirmed by a person, record it as unverified" in human_check
    assert "marker rather than a test that waits for a person's record" in human_check
    assert "Greenfield reports the ID and reason" in human_check


@pytest.mark.parametrize(
    ("capabilities", "language", "output", "branch_text"),
    [
        (ProjectCapabilities(e2e_modality="browser"), "typescript", "tests/e2e/status.test.ts", "Test separation rules:"),
        (
            ProjectCapabilities(e2e_modality="none", network_surface="http"), "python", "tests/e2e/status.test.py",
            "Python HTTP end-to-end rules (live server, no browser):",
        ),
        (ProjectCapabilities(e2e_modality="cli"), "python", "tests/e2e/status.test.py", "CLI end-to-end rules"),
        (ProjectCapabilities(e2e_modality="none"), "python", "tests/status.test.py", "Integration test rules"),
        (
            ProjectCapabilities(e2e_modality="browser"), "python", "tests/e2e/status.test.py",
            "Do NOT use a browser or start a web server",
        ),
    ],
    ids=["browser", "python-http", "cli", "integration", "python-browser-fallback"],
)
def test_generation_does_not_forbid_lower_layer_tests(capabilities, language, output, branch_text):
    artifact = generator.WaveArtifact(
        wave=1, node_id="test:status", output=output,
        title="Status tests", depends_on=[], conventions=[],
    )
    prompt = generator._build_generation_prompt(
        artifact, [], [], capabilities=capabilities, project_language=language,
    )
    assert branch_text in prompt
    assert "lower layer" not in prompt.lower()
    _assert_blocked_authoring_rules(prompt)
