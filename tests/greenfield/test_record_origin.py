"""Exercise record origin accounting through greenfield with synthetic inputs."""

import json
import subprocess
import sys

import pytest
import yaml

from codd.deployment.providers.ai_command import AiCommandError, SubprocessAiCommand
from codd.elicit import decisions as decision_module
from codd.elicit.decisions import read_provisional_decisions
from codd.elicit.persistence import ElicitPersistence
from codd.greenfield import pipeline
from tests.greenfield import test_provisional_decisions as provisional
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
from tests.test_plan_required_artifacts import PRIMARY, REQUIREMENT, _catalog_row, _entry, _project, _replies, _saved_plan, _select


RESELECT = (
    "If an artifact selection is already saved, re-create it with "
    "'codd plan --derive --account-decisions --rederive'."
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
    (project / "docs/requirements/import.md").write_text(
        "---\ncodd:\n  type: requirement\n  node_id: req:import\n---\n" + long_requirement, encoding="utf-8",
    )
    script_design(monkeypatch)
    names = ["operator account (first instance)", "catalog entry"]

    def inventory(_):
        return records(
            *(row(name, "unspecified") for name in names),
            row("use history", "derived", note="Reserving a desk writes its use history."),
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
    assert [item["details"]["record"] for item in origin_findings] == names
    assert all("who creates or supplies them" in item["question"] for item in origin_findings)
    ids = {item["id"] for item in origin_findings}
    assert len(ids) == 2
    assert set(read_provisional_decisions(project)) == ids | {"duration"}
    assert "4 record(s), 2 unspecified" in first.output
    assert all(item in first.output for item in ids)
    assert first.output.count(RESELECT) == 1

    saved = (project / DECISIONS).read_bytes()
    prompts.clear()
    names[:] = ["Operator accounts (FIRST instance)", "Catalog-entry"]
    second = run_greenfield(project, PROVISIONAL)
    assert second.exit_code == 0, second.output
    assert [stage for stage, _ in prompts] == ["discover", "requirements", "classify", "design"]
    assert (project / DECISIONS).read_bytes() == saved
    assert RESELECT not in second.output


def test_distinct_gaps_with_the_same_normalized_id_get_stable_decisions(
    tmp_path, monkeypatch, quiet_later_stages,
):
    project = make_project(tmp_path)
    script_design(monkeypatch)
    names = ["C++ build logs", "C# build logs"]
    requested = []

    def choose(prompt):
        requested.extend(requested_findings(prompt))
        return decisions(*(decision_row(item["id"], "The build command creates the log.") for item in requested))

    calls = record_engine(
        monkeypatch, requirements=lambda _: records(*(row(name, "unspecified") for name in names)),
        design=records(), choose=choose,
    )
    first = run_greenfield(project, PROVISIONAL)

    assert first.exit_code == 0, first.output
    assert [item["details"]["record"] for item in requested] == names
    ids = [item["id"] for item in requested]
    assert len(set(ids)) == 2
    assert set(read_provisional_decisions(project)) == set(ids)
    assert "2 unspecified" in first.output

    # The id depends on the name alone: reporting the records in another order, or
    # only one of them, asks nothing again and adds no decision.
    for later in (["C# build logs", "C++ build logs"], ["C# build logs"], ["C++ build logs"]):
        names[:] = later
        calls.clear()
        requested.clear()
        again = run_greenfield(project, PROVISIONAL)

        assert again.exit_code == 0, again.output
        assert requested == []
        assert set(read_provisional_decisions(project)) == set(ids)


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
    assert not ElicitPersistence(project).load_pending()
    assert "Operator is unknown." in result.output
    assert "(unresolved)" in result.output and "棚卸し記録" in result.output
    assert not (project / "findings.md").exists()
    assert "1 record(s), 1 unspecified" in result.output


@pytest.mark.parametrize(("reply", "reason"), [
    ("{", "not valid JSON"),
    ('{"records": false}', "'records' array"),
    (records(row("ledger", "designed")), "origin must be stated, derived, or unspecified"),
    (records(row("ledger", "derived", note="  ")), "must name the deriving operation in note"),
    ('{"records":[{}],"records":[]}', "duplicate JSON key"),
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


@pytest.mark.parametrize("append_first", [False, True], ids=["before-append", "after-append"])
def test_resume_elicit_recounts_without_adding_a_duplicate_or_stale_decision(
    tmp_path, monkeypatch, quiet_later_stages, append_first,
):
    project = make_project(tmp_path)
    requirement = project / provisional.REQUIREMENTS
    with requirement.open("a", encoding="utf-8") as stream:
        stream.write("\nThe application stores a ledger.\n")
    script_design(monkeypatch)

    def inventory(prompt):
        return records(row("ledger", "unspecified")) if "stores a ledger" in prompt else records()

    calls = record_engine(
        monkeypatch, requirements=inventory, design=records(),
        choose=lambda prompt: decisions(decision_row(requested_findings(prompt)[0]["id"], "The operator imports it.")),
    )
    resolve = decision_module.resolve_provisional_decisions

    def interrupt(*args, **kwargs):
        if append_first:
            resolve(*args, **kwargs)
        raise OSError("interrupted while resolving record origins")

    with monkeypatch.context() as interrupted:
        interrupted.setattr(decision_module, "resolve_provisional_decisions", interrupt)
        first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 1 and "Failed stage: elicit" in first.output
    assert [stage for stage, _ in calls] == ["discover", "requirements"] + (["decide"] if append_first else [])
    if append_first:
        before = (project / DECISIONS).read_bytes()
    else:
        requirement.write_text(
            requirement.read_text(encoding="utf-8").replace("stores a ledger", "stores no records"),
            encoding="utf-8",
        )
    session = pipeline.load_session(project)["stages"]["elicit"]
    assert not {"record_origin_inventory", "provisional_discovery"} & session.keys()

    calls.clear()
    resumed = run_greenfield(project, "--resume")
    assert resumed.exit_code == 0, resumed.output
    assert [stage for stage, _ in calls] == ["discover", "requirements", "classify", "design"]
    if append_first:
        assert (project / DECISIONS).read_bytes() == before
    else:
        assert "stores no records" in calls[1][1]
        assert not (project / DECISIONS).exists()


def test_unresolved_origins_leave_existing_lexicon_coverage_and_pending_intact(
    tmp_path, monkeypatch, quiet_later_stages,
):
    project = make_project(tmp_path)
    script_design(monkeypatch)
    existing = json.dumps({
        "findings": [finding("ordinary-gap")], "lexicon_coverage_report": {"accessibility": "gap"},
    })
    paths = [project / "findings.md", project / ".codd/elicit/pending_findings.yaml"]
    before = []

    def inventory(_):
        before.extend(path.read_bytes() for path in paths)
        return records(row("ledger", "unspecified"))

    def choose(prompt):
        return decisions(*(decision_row(item["id"], "", status="undecided", reason="Needs an operator.")
                           for item in requested_findings(prompt)))

    record_engine(monkeypatch, requirements=inventory, design=records(), discover=existing, choose=choose)
    first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 0, first.output
    assert "## Lexicon coverage" in before[0].decode()
    assert [path.read_bytes() for path in paths] == before
    assert "ledger" in first.output and "Needs an operator." in first.output
    assert [item.id for item in ElicitPersistence(project).load_pending()] == ["ordinary-gap"]

    record_engine(monkeypatch, requirements=records(), design=records(), discover=existing, choose=choose)
    repeated = run_greenfield(project, PROVISIONAL)
    assert repeated.exit_code == 0, repeated.output
    assert "ledger" not in repeated.output
    assert set(read_provisional_decisions(project)) == set()


DETAIL_DESIGN = "docs/design/storage.txt"
DESIGN_QUOTE = "The import operation writes the ledger."
MISSING_QUOTE = "The ledger is preconfigured."


@pytest.mark.parametrize(("reply", "passed", "attempts", "expected"), [
    (records(row("ledger", "designed", "The import\n operation writes the ledger.", document=f"./{DETAIL_DESIGN.upper()}")),
     True, 1, ("1 record(s), 0 unspecified",)),
    (records(row("history", "derived", note="Import creates it.", document=DETAIL_DESIGN)),
     True, 1, ("1 record(s), 0 unspecified",)),
    (records(row("ledger", "designed", "An unplanned document says how.", document="docs/design/reference.md")),
     False, 3, ("FAILED (1 unspecified)", "ledger", "docs/design/reference.md", "Quoted text was not found")),
    (records(row("ledger", "unspecified", MISSING_QUOTE, "No importer is defined.", document=DETAIL_DESIGN)),
     False, 1, ("FAILED (1 unspecified)", "ledger", DETAIL_DESIGN, MISSING_QUOTE, "No importer is defined.", "Then resume")),
    (records(), True, 1, ("generate record-origin gate: 0 records",)),
    ('{"records":[{}]}', False, 3, ("Could not verify design record origins after 3 attempts", "provide text fields")),
    ('{"records":[{"record":"ledger","record":"other"}]}', False, 3, ("duplicate JSON key",)),
    (records(row("history", "derived", note="", document=DETAIL_DESIGN)), False, 3, ("deriving operation in note",)),
])
def test_generate_gate_reports_its_verdict(
    tmp_path, monkeypatch, quiet_later_stages, reply, passed, attempts, expected,
):
    project = make_project(tmp_path)
    reference = project / "docs/design/reference.md"
    reference.parent.mkdir()
    reference.write_text("An unplanned document says how.", encoding="utf-8")
    monkeypatch.setattr(provisional, "WAVE", provisional.WAVE.replace(DESIGN.as_posix(), DETAIL_DESIGN))
    monkeypatch.setattr(provisional, "DESIGN_BODY", provisional.DESIGN_BODY + f"\n{DESIGN_QUOTE}\n{MISSING_QUOTE}\n")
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
    assert "An unplanned document says how." not in design_checks[0]
    if not passed:
        assert "Failed stage: generate" in result.output
        assert pipeline.load_session(project)["stages"]["implement"]["status"] == "pending"


def test_resume_rechecks_failed_gate_with_identical_design(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    scripts = script_design(monkeypatch)
    design_reply = records(row("ledger", "unspecified", document=DESIGN.as_posix()))
    calls = record_engine(monkeypatch, requirements=records(), design=lambda _: design_reply)
    first = run_greenfield(project, PROVISIONAL)
    assert first.exit_code == 1 and "FAILED (1 unspecified)" in first.output
    calls.clear()

    assert "record_origin_gate" not in pipeline.load_session(project)["stages"]["generate"]
    design_reply = records(row("desk reservation", "designed", "Visitors can reserve a desk.", document=DESIGN.as_posix()))
    second = run_greenfield(project, "--resume")
    assert second.exit_code == 0, second.output
    assert [stage for stage, _ in calls] == ["design"]
    assert len(scripts["generate"]) == 1
    assert "Completed generate stages are skipped on resume." in second.output

    calls.clear()
    with (project / DESIGN).open("a", encoding="utf-8") as stream:
        stream.write("\nThe design was changed after completion.\n")
    third = run_greenfield(project, "--resume")
    assert third.exit_code == 0, third.output
    assert not calls


def test_wave_outputs_are_design_evidence_even_when_configured_as_requirements(tmp_path, monkeypatch):
    from codd.config import load_project_config
    from codd.elicit.record_origin import requirement_documents

    project = make_project(tmp_path)
    brief = project / "docs/brief/storage.md"
    brief.parent.mkdir()
    requirement_quote = "The operator supplies a record through a planned import."
    brief.write_text(
        "---\ncodd:\n  node_id: req:storage\n  type: requirement\n---\n" + requirement_quote, encoding="utf-8",
    )
    selection_only = project / "request.txt"
    selection_quote = "The operator supplies a catalog through a planned upload."
    selection_only.write_text(selection_quote, encoding="utf-8")
    (project / "unreadable.txt").write_bytes(b"\xff")
    lexicon = project / "project_lexicon.yaml"
    with lexicon.open("a", encoding="utf-8") as stream:
        stream.write("requirement_docs_path: [missing.txt, unreadable.txt, request.txt]\n")
    config_path = project / "codd/codd.yaml"
    config = yaml.safe_load(config_path.read_text(encoding="utf-8"))
    config["scan"]["doc_dirs"].append("docs/brief")
    design = project / "docs/design/storage.txt"
    design.parent.mkdir()
    design.write_text(MISSING_QUOTE, encoding="utf-8")
    outputs = [brief, selection_only, design]
    config["wave_config"] = {
        "1": [
            {"node_id": f"design:output-{i}", "title": "Storage", "output": path.relative_to(project).as_posix()}
            for i, path in enumerate(outputs)
        ],
    }
    config_path.write_text(yaml.safe_dump(config), encoding="utf-8")
    docs = requirement_documents(project, load_project_config(project), use_required_artifacts=True)
    assert set(docs) == {provisional.REQUIREMENTS.as_posix(), "docs/brief/storage.md", "request.txt"}

    calls = record_engine(
        monkeypatch,
        requirements=lambda prompt: records(
            row("record", "stated", requirement_quote), row("catalog", "stated", selection_quote),
        ) if requirement_quote in prompt and selection_quote in prompt else pytest.fail("Missing requirements"),
        design=records(
            row("record", "designed", requirement_quote, document="docs/brief/storage.md"),
            row("catalog", "designed", selection_quote, document="request.txt"),
        ),
    )
    runner = pipeline.GreenfieldPipeline(ai_command="scripted-ai")
    runner._account_requirement_record_origins(project, use_required_artifacts=True)
    runner._enforce_generate_record_origin_gate(project)
    [prompt] = [prompt for stage, prompt in calls if stage == "design"]
    assert all(quote in prompt for quote in (requirement_quote, selection_quote, MISSING_QUOTE))
    assert f'<document path="{provisional.REQUIREMENTS.as_posix()}">' not in prompt


@pytest.mark.parametrize("contents", [None, b"\xff", b"This note is for a future selection."],
                         ids=["missing", "invalid-utf8", "readable"])
def test_accounting_uses_plan_documents_when_selection_is_saved(tmp_path, monkeypatch, contents):
    catalog = [_catalog_row(PRIMARY, "Normalize records.")]
    _project(tmp_path, catalog)
    _select(tmp_path, monkeypatch, catalog, {PRIMARY})
    lexicon = tmp_path / "project_lexicon.yaml"
    with lexicon.open("a", encoding="utf-8") as stream:
        stream.write("requirement_docs_path: old-request.txt\n")
    if contents is not None:
        (tmp_path / "old-request.txt").write_bytes(contents)
    plan_calls = _replies(monkeypatch, _saved_plan({"1": [_entry()]}))
    calls = record_engine(monkeypatch, requirements=records(), design=None)
    runner = pipeline.GreenfieldPipeline(ai_command="mock-ai")
    options = {"provisional_decisions": True, "use_required_artifacts": True}

    runner._stage_elicit(tmp_path, {}, options)
    result = {}
    runner._stage_plan(tmp_path, result, options)

    assert result["waves"] == 2
    assert len(plan_calls) == 1
    [prompt] = [prompt for stage, prompt in calls if stage == "requirements"]
    assert f'<document path="{REQUIREMENT}">' in prompt
    assert "old-request.txt" not in prompt


def test_accounting_skips_when_no_requirement_document_is_readable(tmp_path, monkeypatch):
    project = make_project(tmp_path)
    (project / provisional.REQUIREMENTS).unlink()
    (project / "unreadable.txt").write_bytes(b"\xff")
    lexicon = project / "project_lexicon.yaml"
    with lexicon.open("a", encoding="utf-8") as stream:
        stream.write("requirement_docs_path: [missing.txt, unreadable.txt]\n")
    calls = record_engine(monkeypatch, requirements=None, design=None)
    output = []
    runner = pipeline.GreenfieldPipeline(ai_command="scripted-ai", echo=output.append)

    runner._account_requirement_record_origins(project, use_required_artifacts=True)

    assert not calls
    assert output == ["[greenfield] Record origins: skipped (no readable requirement documents)."]


@pytest.mark.parametrize("design", [False, True], ids=["requirements", "design"])
@pytest.mark.parametrize("problem", ["NaN", "Infinity", "-Infinity", "top-key", "row-key", "fenced"])
def test_record_inventory_retries_nonstandard_json_and_extra_keys(tmp_path, design, problem):
    from codd.elicit.engine import ElicitEngine
    from codd.elicit.record_origin import account_record_origins

    if problem == "top-key":
        bad_reply = '{"records":[],"extra":null}'
        feedback = "only the 'records' key"
    elif problem == "row-key":
        fields = {"document": "design.md", "extra": ""} if design else {"document": "requirements.md"}
        bad_reply = records(row("ledger", "unspecified", **fields))
        feedback = "and no other keys"
    elif problem == "fenced":
        bad_reply = '```json\n{"records":[]}\n```'
        feedback = "not valid JSON"
    else:
        bad_reply = '{"records":[],"extra":' + problem + '}'
        feedback = f"{problem} is not a JSON value"
    replies = iter([bad_reply, records()])
    calls = []

    def answer(prompt):
        calls.append(prompt)
        return next(replies)

    assert account_record_origins(tmp_path, ElicitEngine(answer), "Review records.", {}, design=design) == []
    assert len(calls) == 2
    assert feedback in calls[1]


@pytest.mark.parametrize("design", [False, True], ids=["requirements", "design"])
@pytest.mark.parametrize("recovers", [True, False], ids=["recovers", "exhausted"])
def test_record_inventory_retries_undecodable_subprocess_output(tmp_path, design, recovers):
    from codd.elicit.engine import ElicitEngine
    from codd.elicit.record_origin import account_record_origins

    calls = []

    def run(_, **kwargs):
        calls.append(kwargs["input"])
        reply = b'{"records":[]}' if recovers and len(calls) == 2 else b"\xff"
        return subprocess.run(
            [sys.executable, "-c", f"import sys; sys.stdout.buffer.write({reply!r})"], **kwargs,
        )

    command = SubprocessAiCommand(command="scripted-ai", project_root=tmp_path, runner=run)
    engine = ElicitEngine(command)
    if recovers:
        assert account_record_origins(tmp_path, engine, "Review records.", {}, design=design) == []
    else:
        with pytest.raises(ValueError, match=r"after 3 attempts.*could not be read as UTF-8 text"):
            account_record_origins(tmp_path, engine, "Review records.", {}, design=design)
    assert len(calls) == (2 if recovers else 3)
    assert all("could not be read as UTF-8 text" in prompt for prompt in calls[1:])


def test_generate_retries_bad_shape_and_quote_before_accepting(tmp_path, monkeypatch, quiet_later_stages):
    project = make_project(tmp_path)
    script_design(monkeypatch)
    replies = iter([
        "{",
        records(row("desk reservation", "designed", "Absent quote.", document=DESIGN.as_posix())),
        records(row("desk reservation", "designed", "Visitors can reserve a desk.", document=DESIGN.as_posix())),
    ])
    calls = record_engine(monkeypatch, requirements=records(), design=lambda _: next(replies))
    result = run_greenfield(project, PROVISIONAL)
    assert result.exit_code == 0, result.output
    checks = [prompt for stage, prompt in calls if stage == "design"]
    assert len(checks) == 3
    assert "not valid JSON" in checks[1]
    assert "Quoted text was not found" in checks[2]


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


def test_design_prompt_classifies_self_initialized_internal_state_as_derived():
    from codd.elicit.record_origin import origin_prompt

    assert (
        "or if they are internal state that the application initializes by itself "
        "without any actor's input (single-row counters, clocks, schema bookkeeping)."
    ) in origin_prompt("", design=True)


def test_design_prompt_requires_a_supply_mechanism_exercisable_through_the_app():
    from codd.elicit.record_origin import origin_prompt

    assert (
        "concretely enough to implement it and to exercise it through the application's own interfaces"
        in origin_prompt("", design=True)
    )
