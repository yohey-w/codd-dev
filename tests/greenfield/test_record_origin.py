"""Exercise record origin accounting through greenfield with synthetic inputs."""

import json

import pytest

from codd.deployment.providers.ai_command import AiCommandError, SubprocessAiCommand
from codd.elicit import workflow
from codd.elicit.decisions import read_provisional_decisions
from codd.elicit.persistence import ElicitPersistence
from codd.greenfield import pipeline
from tests.greenfield.test_provisional_decisions import (
    DECISIONS,
    DESIGN,
    DESK_LIMIT,
    PROVISIONAL,
    SURFACE_CLASSIFICATION,
    decision_row,
    decisions,
    discovery,
    finding,
    make_project,
    quiet_later_stages,
    run_greenfield,
    script_design,
)


def records(*rows):
    return json.dumps({"records": rows})


def row(record, origin, quote="", note="Supply is undefined.", **extra):
    return dict(record=record, origin=origin, quote=quote, note=note, **extra)


def requested_findings(prompt):
    return json.loads(prompt.split("Requested findings:\n", 1)[1].split("\n\n", 1)[0])


def record_engine(monkeypatch, *, requirements, design, discover=discovery(), choose=None):
    calls = []

    def invoke(self, prompt, *args, **kwargs):
        if prompt.startswith("You are reviewing a project's requirements before design starts."):
            stage, reply = "requirements", requirements
        elif prompt.startswith("You are reviewing a project's design documents before implementation starts."):
            stage, reply = "design", design
        elif prompt.startswith("Generate provisional decisions"):
            stage, reply = "decide", choose
        elif prompt.startswith("You are classifying"):
            stage, reply = "classify", SURFACE_CLASSIFICATION
        else:
            stage, reply = "discover", discover
        calls.append((stage, prompt))
        if isinstance(reply, Exception):
            raise reply
        if callable(reply):
            return reply(prompt)
        assert reply is not None, prompt
        return reply

    monkeypatch.setattr(SubprocessAiCommand, "invoke", invoke)
    return calls


def test_inventory_uses_final_decisions_and_only_asks_once_for_each_gap(
    tmp_path, monkeypatch, quiet_later_stages,
):
    project = make_project(tmp_path)
    long_requirement = "x" * 26000 + "\nThe operator imports a ledger."
    (project / "docs/requirements/import.md").write_text(long_requirement, encoding="utf-8")
    script_design(monkeypatch)
    inventory = records(
        row("ledger-a", "unspecified"),
        row("ledger a", "unspecified"),
        row("use history", "derived", DESK_LIMIT),
        row("ledger", "stated", "The operator\n  imports a ledger."),
    )
    batches = []

    def choose(prompt):
        batch = requested_findings(prompt)
        batches.append(batch)
        return decisions(*(
            decision_row(item["id"], DESK_LIMIT if item["id"] == "duration" else
                         f"The operator imports {item['details']['record']} with the setup command.")
            for item in batch
        ))

    prompts = record_engine(
        monkeypatch, requirements=inventory, design=records(),
        discover=discovery(finding("duration")), choose=choose,
    )

    first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 0, first.output
    assert [stage for stage, _ in prompts] == ["discover", "decide", "requirements", "decide", "classify", "design"]
    assert DESK_LIMIT in prompts[2][1] and long_requirement in prompts[2][1]
    origin_findings = batches[1]
    assert [item["kind"] for item in origin_findings] == ["missing_producer"] * 2
    assert [item["details"]["record"] for item in origin_findings] == ["ledger-a", "ledger a"]
    assert all("who creates or supplies them" in item["question"] for item in origin_findings)
    ids = {item["id"] for item in origin_findings}
    assert len(ids) == 2
    assert set(read_provisional_decisions(project)) == ids | {"duration"}
    assert "4 record(s), 2 unspecified" in first.output
    assert all(item in first.output for item in ids)

    saved = (project / DECISIONS).read_bytes()
    prompts.clear()
    second = run_greenfield(project, PROVISIONAL)
    assert second.exit_code == 0, second.output
    assert [stage for stage, _ in prompts] == ["discover", "requirements", "classify", "design"]
    assert (project / DECISIONS).read_bytes() == saved


def test_missing_stated_quote_becomes_an_open_finding(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    script_design(monkeypatch)
    # The quote appears in prompt guidance but in none of the provided documents.
    reply = records(row("棚卸し記録", "stated", "Human requirements take precedence over provisional decisions."))

    def choose(prompt):
        [item] = requested_findings(prompt)
        assert item["kind"] == "missing_producer"
        assert item["details"]["record"] == "棚卸し記録"
        assert "Quoted text was not found" in item["details"]["note"]
        return decisions(decision_row(item["id"], "", status="undecided", reason="Operator is unknown."))

    calls = record_engine(monkeypatch, requirements=reply, design=records(), choose=choose)
    result = run_greenfield(project, PROVISIONAL)

    assert result.exit_code == 0, result.output
    assert [stage for stage, _ in calls].count("decide") == 3
    [pending] = ElicitPersistence(project).load_pending()
    assert pending.details["record"] == "棚卸し記録"
    assert "Operator is unknown." in (project / "findings.md").read_text(encoding="utf-8")
    assert "1 record(s), 1 unspecified" in result.output


@pytest.mark.parametrize(("reply", "reason"), [
    ("{", "not valid JSON"),
    ('{"records": false}', "'records' array"),
    (records(row("ledger", "designed")), "origin must be stated, derived, or unspecified"),
    (records(row("ledger", "derived", "Unwritten operation.")), "derived quote absent"),
    (AiCommandError("untrusted diagnostic detail"), "AI command could not return record origins"),
])
def test_bad_requirements_inventory_stops_elicit(tmp_path, monkeypatch, reply, reason):
    project = make_project(tmp_path)
    calls = record_engine(monkeypatch, requirements=reply, design=None)
    result = run_greenfield(project, PROVISIONAL)
    assert result.exit_code == 1
    assert "Failed stage: elicit" in result.output
    assert "Could not verify requirements record origins after 3 attempts" in result.output
    assert reason in result.output
    assert [stage for stage, _ in calls] == ["discover"] + ["requirements"] * 3
    assert reason in calls[2][1]


def test_resume_elicit_reuses_inventory_after_decision_write_error(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    script_design(monkeypatch)
    calls = record_engine(
        monkeypatch, requirements=records(row("ledger", "unspecified")), design=records(),
        choose=lambda prompt: decisions(decision_row(requested_findings(prompt)[0]["id"], "The operator imports it.")),
    )
    resolve = workflow.resolve_findings_for_review

    def interrupt_after_append(*args, **kwargs):
        result = resolve(*args, **kwargs)
        if result.added_ids:
            raise OSError("interrupted after decision append")
        return result

    with monkeypatch.context() as interrupted:
        interrupted.setattr(workflow, "resolve_findings_for_review", interrupt_after_append)
        first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 1 and "Failed stage: elicit" in first.output
    before = (project / DECISIONS).read_bytes()
    assert [stage for stage, _ in calls] == ["discover", "requirements", "decide"]

    calls.clear()
    resumed = run_greenfield(project, "--resume")
    assert resumed.exit_code == 0, resumed.output
    assert [stage for stage, _ in calls] == ["classify", "design"]
    assert (project / DECISIONS).read_bytes() == before


DETAIL_DESIGN = "docs/detailed_design/storage.md"
DESIGN_QUOTE = "The import operation writes the ledger."
MISSING_QUOTE = "The ledger is preconfigured."


@pytest.mark.parametrize(("reply", "passed", "attempts", "expected"), [
    (records(row("ledger", "designed", "The import\n operation writes the ledger.", document=DETAIL_DESIGN)),
     True, 1, ("1 record(s), 0 unspecified",)),
    (records(row("ledger", "designed", DESIGN_QUOTE, document=DESIGN.as_posix())),
     False, 1, ("FAILED (1 unspecified)", "ledger", DESIGN.as_posix(), "Quoted text was not found")),
    (records(row("ledger", "unspecified", MISSING_QUOTE, "No importer is defined.", document=DETAIL_DESIGN)),
     False, 1, ("FAILED (1 unspecified)", "ledger", DETAIL_DESIGN, MISSING_QUOTE, "No importer is defined.", "Then resume")),
    (records(), True, 1, ("generate record-origin gate: 0 records",)),
    ('{"records":[{}]}', False, 3, ("Could not verify design record origins after 3 attempts", "provide text fields")),
])
def test_generate_gate_reports_its_verdict(
    tmp_path, monkeypatch, quiet_later_stages, reply, passed, attempts, expected,
):
    project = make_project(tmp_path)
    detail = project / DETAIL_DESIGN
    detail.parent.mkdir()
    detail.write_text(f"{DESIGN_QUOTE}\n{MISSING_QUOTE}\n", encoding="utf-8")
    designs = script_design(monkeypatch)
    calls = record_engine(monkeypatch, requirements=records(), design=reply)

    result = run_greenfield(project, PROVISIONAL)
    assert result.exit_code == int(not passed), result.output
    assert all(text in result.output for text in expected)
    assert len(designs["generate"]) == 1
    assert "Record origins: 0 records" in result.output
    design_checks = [prompt for stage, prompt in calls if stage == "design"]
    assert len(design_checks) == attempts
    assert DESIGN_QUOTE in design_checks[0] and DETAIL_DESIGN in design_checks[0]
    assert "docs/requirements/" not in design_checks[0]
    if not passed:
        assert "Failed stage: generate" in result.output
        assert pipeline.load_session(project)["stages"]["implement"]["status"] == "pending"


def test_resume_rechecks_only_when_the_design_input_changes(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    scripts = script_design(monkeypatch)
    design_reply = records(row("ledger", "unspecified", document=DESIGN.as_posix()))
    calls = record_engine(monkeypatch, requirements=records(), design=lambda _: design_reply)
    first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 1 and "FAILED (1 unspecified)" in first.output
    calls.clear()

    second = run_greenfield(project, "--resume")
    assert second.exit_code == 1 and "FAILED (1 unspecified)" in second.output
    assert not calls

    design = project / DESIGN
    design.write_text(design.read_text(encoding="utf-8") + f"\n{DESIGN_QUOTE}\n", encoding="utf-8")
    design_reply = records(row("ledger", "designed", DESIGN_QUOTE, document=DESIGN.as_posix()))
    third = run_greenfield(project, "--resume")
    assert third.exit_code == 0, third.output
    assert [stage for stage, _ in calls] == ["design"]
    assert len(scripts["generate"]) == 1


def test_without_flag_neither_origin_prompt_runs(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    scripts = script_design(monkeypatch)
    calls = record_engine(monkeypatch, requirements=None, design=None)
    result = run_greenfield(project)
    assert result.exit_code == 0, result.output
    assert [stage for stage, _ in calls] == ["discover", "classify"]
    assert len(scripts["plan"]) == len(scripts["generate"]) == 1
    assert "record origin" not in result.output.lower()
    assert "record-origin" not in result.output.lower()


@pytest.mark.parametrize("design", [False, True], ids=["requirements", "design"])
@pytest.mark.parametrize("rule", ["positive", "derived", "unspecified", "first", "exclude", "quote"])
def test_origin_prompt_keeps_each_review_rule(design, rule):
    from codd.elicit.record_origin import origin_prompt

    expected = {
        "positive": 'origin = "designed" only if the design defines the creating operation' if design
                    else 'origin = "stated" only if a sentence names both who and the means',
        "derived": 'origin = "derived" if rows are written only as a side effect' if design
                   else 'origin = "derived" if instances are created only as a side effect',
        "unspecified": 'origin = "unspecified" if rows are only said to be configured, seeded, loaded' if design
                       else 'origin = "unspecified" if no sentence says so',
        "first": 'Report it as a separate entry named "<record> (first instance)" and classify it by the same rules.',
        "exclude": (
            "Leave out data that a caller hands to the application as the input of a single invocation or request "
            "(a file named on the command line, standard input, a submitted form or an upload). "
            "It is not a stored record."
        ),
        "quote": "Every `quote` must be copied character for character from the documents. Do not paraphrase.",
    }
    assert expected[rule] in origin_prompt("", design=design)
