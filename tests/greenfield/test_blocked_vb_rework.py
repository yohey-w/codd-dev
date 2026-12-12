import json
from pathlib import Path

import click
import pytest
import yaml
from click.testing import CliRunner

from codd import generator, verifiable_behavior_audit
from codd.cli import main
from codd.greenfield import pipeline
from codd.implementer import implement_tasks
from codd.project_types import ProjectCapabilities
from codd.repair.verify_runner import VerificationResult
from codd.verifiable_behavior_audit import collect_declared_vb_ids, render_vb_contract

from . import test_implement_test_feedback as feedback_fixture
from .test_implement_test_feedback import project_factory
from .test_verify_confirmation import _passing_verify, _suite_failure, fakes


VB = "VB-READ-STATUS"
REASON = "only_a_person_can_confirm"
MARKER = f"# codd: blocked vb={VB} reason={REASON}\n"
COVERING_TEST = (
    "from status import read_status\n\n"
    f"# codd: covers vb={VB}\n"
    "def test_read_status():\n"
    "    assert read_status() == 'ready'\n"
)
EMPTY_TEST = f"# codd: covers vb={VB}\ndef test_read_status():\n    pass\n"
NEW_REASON = "needs_manual_confirmation_at_deploy"
DESIGN = "docs/test/test_strategy.md"
TEST = "tests/test_status.py"
OMITTED = "Greenfield autopilot: blocked VB report omitted (could not prepare or emit it)."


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
    _write(root, "src/status/__init__.py", "def read_status():\n    return 'ready'\n")
    if declare_vb:
        _write(root, DESIGN, f"# Test Strategy\n\n| VB | Behavior |\n| --- | --- |\n| {VB} | Read status |\n")


def _assert_success(result, root, reason=None, *, vb=VB):
    assert result.exit_code == 0, result.output
    headline = f"Greenfield autopilot: SUCCESS ({root})"
    if reason is not None:
        headline += f" — 1 blocked verifiable behavior(s) — {vb} (reason={reason})"
    lines = result.output.splitlines()
    assert [line for line in lines if line.startswith("Greenfield autopilot: SUCCESS")] == [headline]
    assert not any(line.startswith("  Blocked VB:") for line in lines)


@pytest.fixture
def greenfield(tmp_path, monkeypatch):
    requests, notifications = [], []

    task = pipeline.ImplementTaskRef("status", DESIGN, expected_outputs=(TEST,))
    real_pipeline = pipeline.GreenfieldPipeline

    def run(*, check_runner=None, repair_source=None, args=(), charset="utf-8"):
        def fake_engine(command, prompt, **kwargs):
            requests.append(prompt)
            assert repair_source is not None, "the existing tests should not be sent back to the engine"
            return f"=== FILE: {TEST} ===\n{repair_source}"

        monkeypatch.setattr(generator, "_invoke_ai_command", fake_engine)

        def make_pipeline(**kwargs):
            instance = real_pipeline(
                **kwargs, task_lister=lambda _: [task], check_runner=check_runner,
                notifier=lambda topic, message: notifications.append((topic, message)),
            )
            monkeypatch.setattr(instance, "_ensure_test_runner", lambda _: None)
            monkeypatch.setattr(instance, "_enforce_implement_oracle_gate", lambda *_: None)
            return instance

        monkeypatch.setattr(pipeline, "GreenfieldPipeline", make_pipeline)
        return CliRunner(charset=charset).invoke(main, [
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

    _assert_success(result, tmp_path, REASON)
    assert requests == []
    assert path.read_text() == markers
    assert "Test coverage gate: 0 covered / 1 blocked / 1 verifiable behavior(s) — OK" in result.output
    assert "blocked_vb_summary" not in pipeline.load_session(tmp_path)["stages"]["implement"]


@pytest.mark.parametrize("declare_vb", [True, False], ids=["all-covers", "no-vb"])
def test_no_blockers_preserves_gate_and_success_outputs(tmp_path, greenfield, declare_vb):
    _project(tmp_path, declare_vb=declare_vb)
    if declare_vb:
        _write(tmp_path, TEST, COVERING_TEST)
    run, requests, notifications = greenfield

    result = run()

    _assert_success(result, tmp_path)
    assert requests == []
    expected = [
        "Test coverage gate: 1 covered / 0 blocked / 1 verifiable behavior(s) — OK",
        f"Test coverage gate: `covers` markers span 1 test file(s) (most-marked: {TEST}×1).",
    ] if declare_vb else [
        "Test coverage gate: no VB table found in test documents — nothing to audit.",
    ]
    expected.append("Test coverage gate: marker authenticity OK (0 file(s) stage-1-only).")
    assert [line for line in result.output.splitlines() if line.startswith("Test coverage gate:")] == expected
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


def test_scan_config_changed_by_final_stage_preserves_success(tmp_path, greenfield, monkeypatch):
    _project(tmp_path)
    _write(tmp_path, TEST, MARKER)
    run, requests, notifications = greenfield
    session = pipeline.load_session(tmp_path)
    session["stages"]["check"]["status"] = "pending"
    pipeline.save_session(tmp_path, session)
    after_check = False
    final_audits = []
    build_audit = verifiable_behavior_audit.build_vb_coverage_audit

    def observe_audit(project_root, **kwargs):
        if after_check:
            final_audits.append(project_root)
        return build_audit(project_root, **kwargs)

    monkeypatch.setattr(verifiable_behavior_audit, "build_vb_coverage_audit", observe_audit)

    def change_scan(project_root):
        nonlocal after_check
        config_path = project_root / "codd/codd.yaml"
        config = yaml.safe_load(config_path.read_text())
        config["scan"]["test_dirs"] = ["../outside"]
        config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
        after_check = True
        return "ok"

    result = run(check_runner=change_scan)

    _assert_success(result, tmp_path)
    assert final_audits == [tmp_path]
    assert OMITTED in result.output.splitlines()
    assert "Test coverage gate: 0 covered / 1 blocked / 1 verifiable behavior(s) — OK" in result.output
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

    _assert_success(result, tmp_path, reason)
    assert len(requests) == 1
    assert "REJECTED by the deterministic verifiable-behavior marker-authenticity gate" in requests[0]
    assert "Test coverage gate: marker authenticity OK after 1 rework round(s)" in result.output


@pytest.mark.parametrize(
    ("before", "after"), [(None, REASON), (REASON, None), (REASON, NEW_REASON)],
    ids=["adds-blocked", "removes-blocked", "changes-reason"],
)
def test_success_uses_adopted_test_feedback(project_factory, monkeypatch, before, after):
    vb = "VB-manual"
    fixture = feedback_fixture
    covers_manual = (
        f"\n# codd: covers vb={vb}\n"
        "def test_review_sample():\n"
        "    actual = list((7, 8))\n"
        "    assert len(actual) == 2\n"
    )

    def review_test(reason):
        marker = f"# codd: blocked vb={vb} reason={reason}\n" if reason else ""
        return covers_manual + marker

    instance, root, trace, _ = project_factory(
        initial={"case": {fixture.TEST_FILE: fixture.TESTS + review_test(before)}},
        fixes={"case": {"files": {fixture.TEST_FILE: fixture.FIXED + review_test(after)}}},
    )
    strategy = root / "docs/test/behaviors.md"
    strategy.write_text(strategy.read_text() + f"| {vb} | manual review | review the result |\n")

    def make_pipeline(*, echo, **kwargs):
        instance.echo = echo
        return instance

    monkeypatch.setattr(pipeline, "GreenfieldPipeline", make_pipeline)
    result = CliRunner().invoke(main, ["greenfield", "--path", str(root)])

    assert trace.read_text().splitlines().count("feedback case") == 1, result.output
    [attempt] = fixture.feedback(root)["rounds"][0]["attempts"]
    assert attempt["decision"] == "accepted"
    _assert_success(result, root, after, vb=vb)


@pytest.mark.parametrize(
    ("initial", "repair_source", "reason"),
    [
        (COVERING_TEST, MARKER, REASON),
        (MARKER, COVERING_TEST, None),
        (MARKER, MARKER.replace(REASON, NEW_REASON), NEW_REASON),
    ],
    ids=["adds-blocked", "removes-blocked", "changes-reason"],
)
def test_success_uses_tests_after_verify_repair(tmp_path, greenfield, fakes, monkeypatch, initial, repair_source, reason):
    _project(tmp_path)
    path = _write(tmp_path, TEST, initial)
    run, requests, _ = greenfield
    session = pipeline.load_session(tmp_path)
    session["stages"]["verify"]["status"] = "pending"
    pipeline.save_session(tmp_path, session)
    monkeypatch.setattr(pipeline.GreenfieldPipeline, "_provision_env", lambda *_: None)
    fakes.verify.side_effect = [VerificationResult(False, failures=[_suite_failure()]), _passing_verify()]
    repaired = fakes.repair.return_value

    def repair_tests(*args, **kwargs):
        path.write_text(repair_source, encoding="utf-8")
        return repaired

    fakes.repair.side_effect = repair_tests
    result = run()

    assert result.exit_code == 0, result.output
    fakes.repair.assert_called_once()
    assert fakes.verify.call_count == 2
    assert "verification passed after automatic repair (1 attempt(s))" in result.output
    assert requests == []
    _assert_success(result, tmp_path, reason)


@pytest.mark.parametrize("notice_fails", [False, True])
def test_output_error_falls_back_to_original_success(tmp_path, greenfield, monkeypatch, notice_fails):
    _project(tmp_path)
    _write(tmp_path, TEST, MARKER)
    run, requests, _ = greenfield
    echo = click.echo
    attempted = []

    def fail_blocked_report(message=None, *args, **kwargs):
        if message and (
            (message.startswith("Greenfield autopilot: SUCCESS") and "blocked verifiable behavior(s)" in message)
            or (notice_fails and message.startswith(OMITTED))
        ):
            attempted.append(message.splitlines()[0])
            raise OSError("synthetic reporting failure")
        return echo(message, *args, **kwargs)

    monkeypatch.setattr(click, "echo", fail_blocked_report)
    result = run()

    _assert_success(result, tmp_path)
    assert requests == []
    assert attempted[0].endswith(f"{VB} (reason={REASON})")
    assert attempted[1:] == ([OMITTED] if notice_fails else [])
    assert result.output.count(OMITTED) == (0 if notice_fails else 1)


@pytest.mark.parametrize("charset", ["utf-8", "cp1252"])
def test_resume_old_session_audits_current_tests(tmp_path, greenfield, charset):
    _project(tmp_path)
    reason = "İnsan_onayi"
    _write(tmp_path, TEST, MARKER.replace(REASON, reason))
    run, requests, _ = greenfield
    session = pipeline.load_session(tmp_path)
    session["stages"]["implement"]["status"] = "done"
    session["stages"]["check"]["status"] = "pending"
    pipeline.save_session(tmp_path, session)

    resumed = run(check_runner=lambda _: "ok", charset=charset)

    _assert_success(resumed, tmp_path, reason if charset == "utf-8" else None)
    assert (OMITTED in resumed.output.splitlines()) == (charset == "cp1252")
    assert "Test coverage gate:" not in resumed.output
    assert requests == []


def test_opt_out_skips_gate_and_still_reports_final_tree(tmp_path, greenfield):
    _project(tmp_path)
    _write(tmp_path, TEST, MARKER)
    run, requests, _ = greenfield

    result = run(args=("--no-coverage-gate",))

    _assert_success(result, tmp_path, REASON)
    assert requests == []
    assert "Test coverage gate:" not in result.output


def _assert_blocked_authoring_rules(prompt):
    # Check each meaning independently in the caller's own section.
    for phrase in (
        "If the project's test run can observe the behavior, write the tests even if your "
        "authoring environment cannot run them or start a required process or browser.",
        "These authoring environment limitations do not justify a blocked marker",
        "no execution of the project's tests can observe it",
        "only a person can confirm it",
        "A blocked marker records an unverified behavior",
        "greenfield lists the ID and reason of each behavior that is still blocked",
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
    assert "lower layer" not in contract.lower()
    _assert_blocked_authoring_rules(contract)


@pytest.fixture
def implementer_prompt(tmp_path, monkeypatch):
    _project(tmp_path)
    prompts = []

    def fake_engine(command, prompt, **kwargs):
        prompts.append(prompt)
        return f"=== FILE: {TEST} ===\n{COVERING_TEST}"

    monkeypatch.setattr(generator, "_invoke_ai_command", fake_engine)
    implement_tasks(tmp_path, design=DESIGN, output_paths=[TEST], use_derived_steps=False)

    assert len(prompts) == 1
    return prompts[0]


def test_implementer_explains_blocked_in_its_own_section(implementer_prompt):
    rules = implementer_prompt.split("Verifiable-behavior traceability markers", 1)[1].split("Scoped assertions", 1)[0]
    assert "the implement stage gate fails the build on any gap" in rules
    assert "Never leave a declared VB silently uncovered." in rules
    _assert_blocked_authoring_rules(rules)
    human_check = next(line for line in implementer_prompt.splitlines() if "If a DECLARED verifiable behavior" in line)
    assert "can only be confirmed by a person, record it as unverified" in human_check
    assert "marker rather than a test that waits for a person's record" in human_check
    assert "Greenfield reports the ID and reason" in human_check


def test_implementer_reconciles_blocked_only_when_project_tests_cannot_observe(implementer_prompt):
    line = next(line for line in implementer_prompt.splitlines() if "Reconcile EVERY declared VB id" in line)
    assert (
        "Prove each observable behavior by running the system under the specified conditions "
        "and asserting on the observed result. Mark the proving test with `codd: covers vb=<id>`. "
        "Use `codd: blocked vb=<id> reason=<short_reason>` only for a behavior no project test run can observe. "
        "Never leave a declared VB silently uncovered."
    ) in line


def test_implementer_w31_reports_blocked_human_checks(implementer_prompt):
    line = next(line for line in implementer_prompt.splitlines() if "If a DECLARED verifiable behavior" in line)
    assert line == (
        "- If a DECLARED verifiable behavior can only be confirmed by a person, record it as unverified "
        "with the explicit `codd: blocked vb=<id> reason=<short_reason>` marker rather than a test that waits "
        "for a person's record. Greenfield reports the ID and reason if it is still blocked at the end."
    )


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
    assert "Record a declared behavior that the project's test run cannot observe" in prompt
    _assert_blocked_authoring_rules(prompt)
