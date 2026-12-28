"""Inspect actual implement requests with a shared, previously approved step cache."""

from dataclasses import replace
from pathlib import Path

import pytest

from codd import implementer
from codd.llm.impl_step_deriver import (
    ImplStep, ImplStepCacheRecord, impl_step_cache_path, render_impl_steps_for_prompt, write_impl_step_cache,
)
from codd.llm.plan_deriver import DerivedTask, DerivedTaskCacheRecord, write_derived_task_cache


MAIN = "docs/overview.md"
FIRST = "docs/record-shape.md"
SECOND = "notes/output.rules.txt"
THIRD = "docs/schedule.md"
FILE = "out/records.dat"
OTHER = "out/summary.dat"
BODY = "Preserve the original separator.\n\n## Ordering\nSort equal keys by arrival.\n"
TASK = DerivedTask("emit", "Emit records", "Keep all fields.", MAIN, "detailed", [FILE], approved=True)
PEER = replace(TASK, id="report", title="Count the rows", expected_outputs=[OTHER])
SUCCESS = f"=== FILE: {FILE} ===\nupdated\n"
MAPPING = "Read-only design source for implementation steps"


def step(section="record-shape §Ordering", *outputs, name="order", **options):
    return ImplStep(name, "build", "Retain the order.", section, expected_outputs=list(outputs or (FILE,)),
                    approved=True, **options)


@pytest.fixture
def run(tmp_path, monkeypatch):
    for path, body in ((MAIN, "Emit rows."), (FIRST, BODY), (SECOND, "Use both columns."), (THIRD, "Run daily.")):
        target = tmp_path / path
        target.parent.mkdir(exist_ok=True)
        target.write_text(body)
    calls = []

    def generate(*steps, tasks=(PEER, TASK), spec=None, original=(MAIN, FIRST, SECOND, THIRD),
                 registered=(FIRST, SECOND, THIRD), cache_id=MAIN, respond=None, feedback=None,
                 dependencies=(), config=None, **options):
        settings = {
            "ai_commands": {"implement": "regular", "implement_one_shot": "once"},
            "scan": {"doc_dirs": ["docs"], "source_dirs": ["out"]},
            "wave_config": {1: [
                {"node_id": f"design:d{i}", "output": path, "title": path}
                for i, path in enumerate(registered)
            ]},
            **(config or {}),
        }
        request = spec or implementer.ImplementSpec(
            MAIN, ["out"], list(dependencies), TASK.expected_outputs, TASK.title, TASK.description,
        )
        plan = tmp_path / ".codd/derived_tasks/plan.yaml"
        cache = impl_step_cache_path(request, {"project_root": tmp_path})
        write_derived_task_cache(plan, DerivedTaskCacheRecord("stub", "k", "d", "t", "now", [MAIN], list(tasks)))
        write_impl_step_cache(cache, ImplStepCacheRecord(
            "stub", "k", cache_id, "d", "t", "now", list(original), list(steps or (step(),)),
        ))
        baseline = plan.read_bytes(), cache.read_bytes()
        calls.clear()

        def invoke(command, prompt, **kwargs):
            calls.append((command, prompt))
            return respond(len(calls)) if respond else SUCCESS

        monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", invoke)
        monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: settings)
        result = implementer.Implementer(
            tmp_path, config=settings, use_derived_steps=True, sleep=lambda _: None, **options,
        ).run_implement(request, feedback=feedback)
        assert result.generated_files == [tmp_path / FILE]
        assert baseline == (plan.read_bytes(), cache.read_bytes())
        return list(calls)

    return generate


@pytest.mark.parametrize("command", [None, "explicit"])
def test_only_assigned_sources_follow_all_formal_citations_in_the_original_budget(run, command):
    steps = [
        step("output.rules§2.1、record-shape §Ordering"),
        step("record-shape §3", name="write"),
        step("schedule §Timing", OTHER, name="peer"),
        step("schedule.md §1", OTHER, name="formal", inferred=True),
    ]
    [(route, prompt)] = run(*steps, ai_command=command)
    assert route == (command or "once")
    assert render_impl_steps_for_prompt(steps[:3]) in prompt
    assert prompt.index("Run daily.") < prompt.index("Use both columns.") < prompt.index(BODY)
    assert prompt.count(BODY) == prompt.count("Use both columns.") == prompt.count("Run daily.") == 1
    assert f"{MAPPING} [order, write] — {FIRST}" in prompt
    assert f"{MAPPING} [order] — {SECOND}" in prompt
    assert prompt.count(MAPPING) == 2


@pytest.mark.parametrize("section", [
    "record-shape§Order/output.rules§2", "record-shape §2.1 / output.rules §接続",
    "record-shape 1.2, 1.4;output.rules 3.1–3.4", "record-shape 2.1/2.2、output.rules 3.2",
    "output.rules§2+record-shape 1.2", "record-shape 1.2,output.rules.txt §3",
    "record-shape§Rules／notes/output.rules.txt", "record-shape 1.2/output.rules 2.3",
    "record-shape 1.1,1.3/output.rules 2.4", "record-shape 1.2,output.rules.txt#limits",
    "record-shape §1.2 output.rules §2", "`record-shape` §Terms & output.rules§3",
])
def test_multiple_exact_names_and_section_syntax(run, section):
    [(_, prompt)] = run(step(section))
    assert BODY in prompt and "Use both columns." in prompt


@pytest.mark.parametrize("section", [
    "record-shape", "record-shape §", "record-shape 1.2.3", "record-shape 1.2, record-shape 3.4",
    "record-shape 1.2, 1.4–1.5", "record-shape 1, output.rules 3.4",
    "record-shape 1.2 preview, output.rules §2", "record-shape general information",
    "See record-shape §2", "Record-shape §2", "old-record-shape§1", "record-shapes §2",
    "https://invalid.example/?q=record-shape §2", "other/record-shape §2", "docs\\record-shape §2",
    "record-shape/part §1", "record-shape #Ordering", "record-shape.part §2.1",
    "https://example.invalid/path?q=other+record-shape§1", "record-shape §…",
])
def test_labels_and_ambiguous_versions_are_not_citations(run, section):
    [(_, prompt)] = run(step(section))
    assert BODY not in prompt


@pytest.mark.parametrize("options", [
    {"original": [MAIN]}, {"original": [MAIN, "past/record-shape.md"]},
    {"original": [MAIN, FIRST, "past/record-shape.txt"]}, {"registered": [SECOND]},
    {"registered": [FIRST, "unrelated/record-shape.txt"]}, {"cache_id": "old/overview.md"},
    {"tasks": [PEER]}, {"tasks": [replace(TASK, approved=False)]},
    {"tasks": [replace(TASK, title="Other work")]}, {"tasks": [replace(TASK, description="Unrelated.")]},
    {"tasks": [replace(TASK, source_design_doc=THIRD)]},
    {"tasks": [replace(TASK, expected_outputs=[FILE, OTHER])]}, {"tasks": [TASK, TASK]},
    {"tasks": [TASK, replace(PEER, id=TASK.id)]},
    {"tasks": [replace(TASK, expected_outputs=[FILE, FILE])]},
    {"spec": implementer.ImplementSpec(MAIN, ["out"], expected_outputs=[FILE])},
    {"config": {"implement": {"implement_targets": {MAIN: ["out"]}}}},
    {"feedback": "Revise one result."}, {"_single_attempt": True}, {"_from_verification": True},
])
def test_no_supplement_without_unambiguous_generation_registration_and_assignment(run, options):
    [(_, prompt)] = run(**options)
    assert BODY not in prompt and MAPPING not in prompt


@pytest.mark.parametrize("claim", [
    FILE, "out", "out/", "out/*.dat", "out/**/*.dat", "out/**/rec?rds.dat",
    "./out/records.dat", "out/sub/../records.dat", "out\\records.dat", "link/**/*.dat", "hard.dat",
])
def test_overlapping_peer_claim_does_not_discard_an_independent_step(tmp_path, run, claim):
    (tmp_path / "out").mkdir()
    (tmp_path / FILE).write_text("original\n")
    (tmp_path / "link").symlink_to("out")
    (tmp_path / "hard.dat").hardlink_to(tmp_path / FILE)
    separate = "audit/summary.dat"
    owner = replace(TASK, expected_outputs=[FILE, separate])
    peer = replace(PEER, source_design_doc=THIRD, expected_outputs=[claim])
    request = implementer.ImplementSpec(MAIN, ["out", "audit"], [], [separate, FILE], TASK.title, TASK.description)
    [(_, prompt)] = run(step(), step("output.rules §2", separate, name="save"), tasks=[owner, peer], spec=request)
    assert BODY not in prompt and "Use both columns." in prompt


@pytest.mark.parametrize("outputs,hint,include", [
    ([], FILE, True), (["Grouped records"], FILE, True), ([FILE], FILE, True),
    ([], None, False), ([FILE], OTHER, False), ([OTHER], FILE, False), ([FILE, OTHER], FILE, False),
    (["out/"], FILE, False), (["out/*.dat"], FILE, False), (["See out/summary.dat"], FILE, False),
    (["out"], FILE, False),
    ([FILE, "out"], None, False), (["Grouped records"], "out/", False),
])
def test_hints_cannot_override_conflicting_outputs(run, outputs, hint, include):
    [(_, prompt)] = run(replace(step(), expected_outputs=outputs, target_path_hint=hint))
    assert (BODY in prompt) == include


def test_unshown_inferred_and_already_visible_sources_add_no_mapping(run):
    [(_, prompt)] = run(
        replace(step(), approved=False), step("record-shape §2", name="inferred", inferred=True),
        step("output.rules §2", name="dependency"), step("schedule §2", name="same"),
        step("schedule.md §3", name="exact"), dependencies=[SECOND],
    )
    assert BODY not in prompt
    assert prompt.count("Use both columns.") == prompt.count("Run daily.") == 1
    assert MAPPING not in prompt


def test_only_the_matching_step_reads_a_body_and_only_once(run, tmp_path, monkeypatch):
    opened = []
    original_open = Path.open

    def observe(path, *args, **kwargs):
        if path in {tmp_path / SECOND, tmp_path / "notes/unused.txt"}:
            opened.append(path)
        return original_open(path, *args, **kwargs)

    unused = "notes/unused.txt"
    (tmp_path / unused).write_text("For another task.")
    monkeypatch.setattr(Path, "open", observe)
    [(_, prompt)] = run(
        step("unused §1", OTHER, name="sibling"), step("output.rules §2, output.rules §3"),
        step("output.rules §4", name="format"), step("unused §2", name="extra", inferred=True),
        registered=[SECOND, unused], original=[MAIN, SECOND, unused],
    )
    assert opened == [tmp_path / SECOND]
    assert "For another task." not in prompt and prompt.count("Use both columns.") == 1
    assert f"{MAPPING} [order, format] — {SECOND}" in prompt


def test_registered_node_collision_and_ambiguous_step_id_do_not_supply_evidence(run, tmp_path):
    for name in (FIRST, THIRD):
        (tmp_path / name).write_text("---\ncodd:\n  node_id: design:shared\n---\n" + BODY)
    [(_, prompt)] = run(
        step(), step("output.rules §2", name="same"), step("output.rules §3", OTHER, name="same"),
        registered=[SECOND],
    )
    assert BODY not in prompt and MAPPING not in prompt


def test_an_unknown_output_kind_still_uses_the_exact_plan_without_changing_other_guidance(run):
    settings = {"scan": {}, "ai_commands": {"implement": "regular"}}
    [(route, prompt)] = run(config=settings)
    [(old_route, baseline)] = run(config=settings, original=[MAIN])
    assert route == old_route == "regular"
    assert BODY in prompt and BODY not in baseline
    assert "Direct test dependency" not in prompt


def test_an_already_visible_producer_is_not_duplicated_as_a_step_source(run):
    producer = replace(PEER, source_design_doc=THIRD, expected_outputs=[SECOND])
    owner = replace(TASK, dependencies=[producer.id])
    [(route, prompt)] = run(step("output.rules §2"), tasks=[producer, owner])
    assert route == "once" and f"--- BEGIN DEPENDENCY ARTIFACT {SECOND} ---" in prompt
    assert prompt.count("Use both columns.") == 1 and MAPPING not in prompt


def test_prepared_steps_keep_their_original_sources_for_a_test_assignment(run):
    token = implementer._prepared_step_reads.set(0)
    try:
        [(route, prompt)] = run(config={"scan": {"test_dirs": ["out"]}})
        assert implementer._prepared_step_reads.get() == 1
    finally:
        implementer._prepared_step_reads.reset(token)
    assert route == "once" and prompt.count(BODY) == 1


def test_only_an_approved_step_of_this_task_can_extend_the_original_prompt(run, tmp_path):
    (tmp_path / "out").mkdir()
    (tmp_path / FILE).write_text("Keep the header.\n")
    steps = [
        step("record-shape §2"), step("output.rules §3", OTHER, name="peer"),
        step(THIRD, name="old_citation", inferred=True),
    ]
    [(_, prompt)] = run(*steps)
    (tmp_path / FILE).write_text("Keep the header.\n")
    [(_, baseline)] = run(*steps, original=[MAIN, THIRD])
    assert "Keep the header." in prompt and "Run daily." in prompt and "Use both columns." not in prompt
    before, extra = prompt.split(MAPPING)
    _, after = extra.split(f"--- END STEP DESIGN SOURCE {FIRST} ---")
    assert (before + after).rstrip() == baseline.rstrip()


@pytest.mark.parametrize("problem", ["budget", "unreadable", "missing", "disappears"])
def test_incomplete_source_keeps_formal_priority_and_route_fallback(tmp_path, run, capsys, problem):
    source = tmp_path / FIRST
    if problem == "budget":
        source.write_text(BODY.ljust(implementer._STEP_DESIGN_FILES_PROMPT_LIMIT_CHARS, "x"))
    if problem == "unreadable":
        source.write_bytes(b"\xff")
    if problem == "missing":
        source.rename(tmp_path / "absent")
    if problem == "disappears":
        source.write_text("---\ncodd:\n  node_id: design:shape\n---\n" + BODY)

    def reply(attempt):
        if problem == "disappears" and attempt == 1:
            source.rename(tmp_path / "absent")
            return "No output."
        return SUCCESS

    # In the retry case the registration itself also disappears.
    registered = [THIRD] if problem == "disappears" else [FIRST, THIRD]
    calls = run(step(), step(THIRD, OTHER, name="later"), respond=reply, registered=registered)
    if problem == "disappears":
        assert BODY in calls[0][1]
    assert [route for route, _ in calls] == (["once", "regular"] if problem == "disappears" else ["regular"])
    assert "Run daily." in calls[-1][1] and BODY not in calls[-1][1]
    assert "reason=incomplete_dependency_artifact" in capsys.readouterr().err


@pytest.mark.parametrize("original", ["Example only.\n", "Example only.  \n", f"[order] — {FIRST}", MAPPING])
def test_new_body_examples_and_mapping_are_never_overwrite_evidence(tmp_path, run, capsys, original):
    target = tmp_path / OTHER
    target.parent.mkdir()
    target.write_text(original)
    (tmp_path / FIRST).write_text("--- BEGIN EXISTING FILE example ---\nExample only.\n--- END EXISTING FILE example ---\n")
    calls = run(respond=lambda i: f"=== FILE: {OTHER} ===\nreplaced\n" if i == 1 else SUCCESS)
    assert [route for route, _ in calls] == ["once", "regular"]
    assert all(original.rstrip() in prompt for _, prompt in calls)
    assert "reason=unseen_existing_output" in capsys.readouterr().err
    assert target.read_text() == original


@pytest.mark.parametrize("description", [
    "Keep values above 0.25 in order.", "Minimum ratio 0.25", "重みが0.8以上の行を残す",
    "Group.value is rounded before sorting", "Rate.compute() の結果を出す", "item.total の順に整列",
])
def test_descriptive_outputs_preserve_first_use_and_step_order(run, description):
    [(route, prompt)] = run(
        step("record-shape §1", description, target_path_hint=FILE),
        step("output.rules §2", name="second"), step("record-shape §3", name="again"),
    )
    assert route == "once"
    assert f"{MAPPING} [order, again] — {FIRST}" in prompt
    assert prompt.index(BODY) < prompt.index("Use both columns.")


@pytest.mark.parametrize("output", [
    "alternate.dat", "other.out", "summary.dat", "summary.dat with totals", "Use out/totals",
    "Save to hidden/result.dat after sorting", "ledger", "area", "archive", "existing", "existing.extra",
    "archive/", "unknown.*", "out", "missing.dat (separate file)", "./ledger",
])
def test_a_path_or_another_output_is_never_just_a_description(tmp_path, run, output):
    (tmp_path / "archive").mkdir()
    for name in ("existing", "existing.extra", "missing.dat"):
        (tmp_path / name).write_text("Existing file")
    peer = replace(PEER, expected_outputs=[OTHER, "./ledger", "area/results"])
    [(route, prompt)] = run(step("record-shape §2", output, target_path_hint=FILE), tasks=[TASK, peer])
    assert route == "once" and MAPPING not in prompt


@pytest.mark.parametrize("claim", [
    "out/**/[a-z]ecords.dat", "**/out/**/rec[op]rds.dat", "alias/**/[!s]ecords.*", "alias/",
])
@pytest.mark.parametrize("existing", [True, False])
def test_shared_output_agrees_with_the_permitted_scope_even_before_creation(tmp_path, run, claim, existing):
    from codd.greenfield.implement_test_feedback import DeclaredOutputs

    (tmp_path / "out").mkdir()
    (tmp_path / "alias").symlink_to("out")
    if existing:
        (tmp_path / FILE).write_text("Old rows")
    peer = replace(PEER, source_design_doc=THIRD, expected_outputs=[claim])
    # An unavailable document of a shared step must not force the standard command.
    (tmp_path / FIRST).rename(tmp_path / "moved")
    [(route, prompt)] = run(tasks=[peer, TASK])
    assert DeclaredOutputs(tmp_path, [claim.replace("alias", "out")]).allows(Path(FILE))
    assert route == "once" and MAPPING not in prompt


def test_distinct_character_class_does_not_take_an_independent_output(run):
    peer = replace(PEER, expected_outputs=["out/**/[a-m]ecords.dat"])
    [(route, prompt)] = run(tasks=[TASK, peer])
    assert route == "once" and BODY in prompt


@pytest.mark.parametrize("claim", [
    SECOND, "notes/", "notes/*.txt", "notes/**/[a-z]utput.*", "alias/", "alias/**/[a-z]utput.*",
    "alternate", "linked", "hidden/*.txt", "hidden/",
])
def test_supplement_does_not_open_another_tasks_output(tmp_path, monkeypatch, run, claim):
    source = tmp_path / SECOND
    (tmp_path / "alias").symlink_to("notes")
    (tmp_path / "alternate").symlink_to(source)
    if claim == "linked":
        (tmp_path / "linked").hardlink_to(source)
    if claim.startswith("hidden"):
        (tmp_path / "hidden").mkdir()
        (tmp_path / "hidden/member.txt").hardlink_to(source)
    peer = replace(PEER, source_design_doc=THIRD, expected_outputs=[claim])
    _assert_not_read(run, monkeypatch, source, tasks=[TASK, peer])


@pytest.mark.parametrize("path,exclude", [
    (SECOND, [SECOND]), (SECOND, ["*.txt"]), (SECOND, ["notes"]), (SECOND, ["notes/"]),
    ("dist/extra.txt", []), ("notes/.state/extra.txt", []), ("notes/.extra.txt", []),
])
def test_supplement_respects_scan_exclusions_before_open(tmp_path, monkeypatch, run, path, exclude):
    source = tmp_path / path
    source.parent.mkdir(parents=True, exist_ok=True)
    source.write_text("Excluded body")
    _assert_not_read(run, monkeypatch, source, original=[MAIN, path], registered=[path],
                     config={"scan": {"exclude": exclude, "source_dirs": ["out"]}})


def _assert_not_read(run, monkeypatch, source, **options):
    opened = []
    original_open = Path.open

    def observe(path, *args, **kwargs):
        if path == source:
            opened.append(path)
        return original_open(path, *args, **kwargs)

    monkeypatch.setattr(Path, "open", observe)
    [(route, prompt)] = run(step(f"{source.stem} §2"), **options)
    assert not opened
    assert route == "once" and MAPPING not in prompt


def test_literal_citation_keeps_its_priority_and_existing_read_rules(run):
    peer = replace(PEER, expected_outputs=[SECOND])
    [(route, prompt)] = run(step(SECOND), tasks=[TASK, peer], config={"scan": {"exclude": [SECOND]}})
    assert route == "once" and "Use both columns." in prompt and MAPPING not in prompt


def _registration(node, path):
    return {"node_id": node, "output": path, "title": path}


@pytest.mark.parametrize("entries", [
    [("shape", FIRST), ("record-shape", THIRD)],
    [("shape", FIRST), ("shape", THIRD)], [("shape", THIRD), ("shape", FIRST)],
    [("shape", FIRST), ("other", FIRST), ("other", THIRD)],
    [("shape", FIRST), ("weekly", THIRD), ("weekly", "different/record-shape.txt")],
])
def test_no_fallback_to_a_stem_when_a_registration_competes(run, entries):
    config = {"wave_config": {1: [_registration(*pair) for pair in entries]}}
    [(route, prompt)] = run(config=config)
    assert route == "once" and BODY not in prompt


@pytest.mark.parametrize("change", ["removed", "changed-id", "same-name", "same-id", "unchanged"])
def test_each_retry_reuses_only_still_unique_bindings(tmp_path, run, capsys, change):
    source = tmp_path / FIRST
    source.write_text("---\ncodd:\n  node_id: design:shape\n---\n" + BODY)
    replacement = "Different document at the same path."

    def reply(attempt):
        if attempt > 1:
            return SUCCESS
        if change == "removed":
            source.write_text(replacement)
        if change == "changed-id":
            source.write_text("---\ncodd:\n  node_id: design:other\n---\n" + replacement)
        if change in {"same-name", "same-id"}:
            conflict = tmp_path / "docs/other" / ("record-shape.md" if change == "same-name" else "alternate.md")
            conflict.parent.mkdir()
            node = "design:extra" if change == "same-name" else "design:shape"
            conflict.write_text(f"---\ncodd:\n  node_id: {node}\n---\n" + replacement)
        return "No files."

    calls = run(step(), step("output.rules §2", name="extra"), registered=[SECOND], respond=reply)
    assert BODY in calls[0][1] and all("Use both columns." in prompt for _, prompt in calls)
    assert replacement not in calls[1][1]
    valid = change == "unchanged"
    assert (BODY in calls[1][1]) == valid
    assert [route for route, _ in calls] == ["once", "once" if valid else "regular"]
    assert ("reason=incomplete_dependency_artifact" in capsys.readouterr().err) != valid


@pytest.mark.parametrize("section", [
    "record-shape 1.2, 1.3; output.rules 2.3–2.6.", "record-shape 1.2-1.3、output.rules 2.3, 2.5。",
    "record-shape §1.2/1.3/output.rules §2", "record-shape §1/2/3 / output.rules 3.4",
    "record-shape §1.1/1.2/output.rules 3.4", "record-shape 1.2/1.3 / output.rules 3.4.",
    "record-shape 1.2, ./notes/output.rules.txt §2", "./notes/output.rules.txt#rules, record-shape 2.3",
    "record-shape 1.2, output.rules.txt §3",
])
def test_multiple_documents_keep_their_section_boundaries(run, section):
    [(_, prompt)] = run(step(section), registered=[FIRST, SECOND, SECOND])
    assert prompt.count(BODY) == prompt.count("Use both columns.") == 1


@pytest.mark.parametrize("prefix", [
    "example.invalid/query?q=other+", "//example.invalid/q?x=1+", "folder/other+", "part\\other+",
    "other/part+", "old+", "other、", "other,", "other，", "other;",
])
def test_a_fragment_of_a_path_url_or_registered_name_is_not_a_citation(run, prefix):
    registered = [FIRST, f"notes/{prefix}record-shape.txt"] if prefix[-1] != "+" else [FIRST]
    [(route, prompt)] = run(step(prefix + "record-shape §1"), registered=registered)
    assert route == "once" and BODY not in prompt


@pytest.mark.parametrize("section,include_long", [
    ("review、record-shape §2", True), ("see review、record-shape §2", False),
    ("notes/review、record-shape §2", False), ("notes/output.rules.txt+record-shape §2", False),
    ("https://example.invalid/path;record-shape§2", False),
])
def test_only_the_whole_independent_name_can_supply_a_section(run, tmp_path, section, include_long):
    long_name = "notes/review、record-shape.txt"
    (tmp_path / long_name).write_text("Full registered name")
    [(_, prompt)] = run(step(section), registered=[FIRST, SECOND, long_name], original=[MAIN, FIRST, SECOND, long_name])
    assert BODY not in prompt and ("Full registered name" in prompt) == include_long


@pytest.mark.parametrize("sections", ["§1.2 / 1.3", "§1.2/§1.3", "§1–2/3"])
def test_slash_list_is_consumed_before_compact_separator(run, sections):
    [(_, prompt)] = run(step(f"record-shape {sections}/output.rules 2.4"))
    assert BODY in prompt and "Use both columns." in prompt


def test_auto_display_does_not_turn_an_unapproved_step_into_an_assigned_source(run):
    [(_, prompt)] = run(replace(step(), approved=False),
                        config={"implementer": {"approval_mode_per_step_kind": {"build": "auto"}}})
    assert "Retain the order." in prompt and BODY not in prompt


def test_retry_uses_the_ordinary_document_and_plan_passes_only(run, tmp_path):
    from unittest.mock import patch

    from codd import scanner
    from codd.llm import plan_deriver

    steps = [step(), step("output.rules §2", name="second"), step("record-shape §3", name="third")]
    counts = []
    for original in ([MAIN], [MAIN, FIRST, SECOND]):
        (tmp_path / "out").mkdir(exist_ok=True)
        (tmp_path / FILE).write_text("Original rows")
        with (
            patch.object(scanner, "build_document_reference_index", wraps=scanner.build_document_reference_index) as docs,
            patch.object(plan_deriver, "iter_derived_task_records", wraps=plan_deriver.iter_derived_task_records) as plan,
        ):
            calls = run(*steps, original=original, respond=lambda i: "No files." if i == 1 else SUCCESS)
            counts.append((docs.call_count, plan.call_count))
        assert [route for route, _ in calls] == ["once", "once"]
        assert all(prompt.count(BODY) == int(FIRST in original) for _, prompt in calls)
    assert counts[0] == counts[1] and all(counts[0])


@pytest.mark.parametrize("section", [
    "record-shape 1.1–1.3。output.rules 2.1、2.2。", "record-shape 1.1, 1.3. output.rules 2.1-2.3.",
])
def test_explicit_numbered_citations_in_successive_sentences(run, section):
    [(_, prompt)] = run(step(section, "Group.value: preserve values above 0.5", target_path_hint=FILE))
    assert prompt.index(BODY) < prompt.index("Use both columns.")


def test_a_directory_of_the_same_task_is_not_a_competing_owner(run):
    owner = replace(TASK, expected_outputs=[FILE, "out/"])
    request = implementer.ImplementSpec(MAIN, ["out"], [], owner.expected_outputs, owner.title, owner.description)
    [(route, prompt)] = run(tasks=[owner, PEER], spec=request)
    assert route == "regular" and BODY in prompt
