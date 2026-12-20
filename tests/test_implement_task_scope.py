"""A design can have many owners. A repair can touch part of one owner's work."""

import json

import pytest

from codd import implementer
from codd.dag import Node
from codd.greenfield.implement_test_feedback import DeclaredOutputs
from codd.greenfield.pipeline import GreenfieldPipeline, ImplementTaskRef
from codd.implementer import Implementer, ImplementSpec
from codd.llm.impl_step_deriver import (
    ImplStep, ImplStepCacheRecord, SubprocessAiCommandImplStepDeriver,
    impl_step_cache_path, write_impl_step_cache,
)
from tests.greenfield.test_implement_test_feedback import TEST_FILE as FIRST, feedback, project_factory


DESIGN = "docs/delivery.md"
OTHER = "checks/test_display.py"
HELPER = "checks/support.py"
SOURCE = "src/delivery.py"
ORIGINAL = "def test_delivery():\n    label = ['荷'][1]\n    assert label == '荷'\n"
PASSING = "def test_display():\n    text = ['sent'][0]\n    assert text == 'sent'\n"
FIXED = ORIGINAL.replace("[1]", "[0]")
TASK = ImplementTaskRef(
    "delivery", DESIGN, ("checks",), expected_outputs=(FIRST, OTHER),
    title="Verify delivery", description="Measure completion and check the display.",
)


@pytest.fixture
def config(tmp_path, monkeypatch):
    for name, body in (
        (DESIGN, "Completion may occur in a new execution context.\n"),
        (FIRST, ORIGINAL), (OTHER, PASSING),
    ):
        path = tmp_path / name
        path.parent.mkdir(exist_ok=True)
        path.write_text(body, encoding="utf-8")
    settings = {
        "project": {"language": "python"}, "scan": {"test_dirs": ["checks"]},
        "ai_commands": {"implement": "standard", "implement_one_shot": "one-shot"},
    }
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: settings)
    return settings


def capture(monkeypatch, *responses, disk=False):
    calls = []

    def invoke(command, prompt, *, project_root, **kwargs):
        files = responses[len(calls)]
        calls.append((command, prompt))
        if disk:
            for name, body in files.items():
                (project_root / name).write_text(body, encoding="utf-8")
            return "\n".join(files)
        return "".join(f"=== FILE: {name} ===\n{body}\n" for name, body in files.items())

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", invoke)
    return calls


def approved_steps(tmp_path):
    steps = [
        ImplStep("check_both", "test", "Check both surfaces.", DESIGN, expected_outputs=[FIRST, OTHER], approved=True),
        ImplStep("shared_setup", "setup", "Prepare shared data.", DESIGN, expected_outputs=[HELPER], approved=True),
    ]
    write_impl_step_cache(
        impl_step_cache_path(DESIGN, {"project_root": tmp_path}),
        ImplStepCacheRecord("fake", "key", DESIGN, "doc", "template", "now", [DESIGN], steps),
    )


@pytest.mark.parametrize("delivery", ["no-selector", "one-shot", "disk", "read-only"])
def test_repair_keeps_all_context_but_requests_only_changes(tmp_path, monkeypatch, config, delivery, capsys):
    approved_steps(tmp_path)
    standard = delivery in ("disk", "read-only")
    # Both bodies are fully visible in approved steps, even one character over budget.
    config["implement"] = {"existing_output_files_prompt_limit": len(ORIGINAL + PASSING) - int(standard)}
    if delivery == "no-selector":
        del config["ai_commands"]["implement_one_shot"]
    calls = capture(monkeypatch, {FIRST: FIXED}, disk=delivery == "disk")
    writes = []
    GreenfieldPipeline()._reimplement_tasks(
        tmp_path, [TASK], f"{FIRST}::test_delivery", config,
        feedback_output_paths=DeclaredOutputs(tmp_path, TASK.expected_outputs), written_files=writes,
    )

    [(command, prompt)] = calls
    assert command == ("one-shot" if delivery == "one-shot" else "standard")
    if standard:
        assert "reason=existing_output_over_budget" in capsys.readouterr().err
    assert list(writes[0][1]) == [FIRST]
    assert (tmp_path / FIRST).read_text().endswith(FIXED)
    assert (tmp_path / OTHER).read_text() == PASSING
    for text in (TASK.title, TASK.description, "check_both", "shared_setup", ORIGINAL, PASSING, "observer readiness",
                 "Reconcile EVERY declared VB", "authenticity gate", f"{FIRST}::test_delivery"):
        assert text in prompt
    for demand in ("MUST produce every one", "Produce EVERY", "author BOTH", "generate for each one",
                   "job is to EDIT them", "response for each path", "Do not leave a file below out",
                   "edit each file below"):
        assert demand not in prompt
    assert f"permitted repair scope:\n- {FIRST}\n- {OTHER}" in prompt
    assert "smallest necessary" in prompt and "necessary coordinated changes" in prompt
    assert "may be a subset" in prompt and "variants with the same cause" in prompt
    assert "unrelated passing files and code" in prompt and "do not resubmit unchanged files" in prompt
    assert "complete updated file, never a diff" in prompt
    if standard:
        assert "list only the paths of the files you wrote" in prompt
        assert "Only if you cannot write to disk" in prompt and "one block per changed file" in prompt
        assert "repeat this block" not in prompt
    else:
        assert "repeat this block for each changed file" in prompt
        assert "Write the output files to disk" not in prompt


@pytest.mark.parametrize("regress", [False, True], ids=["one-change", "failure-moves"])
def test_same_owner_fix_is_evaluated_with_the_passing_peer(project_factory, regress):
    # Run both actual tests, including the peer omitted from the failure report.
    files = {FIRST: FIXED}
    if regress:
        files[OTHER] = PASSING.replace("[0]", "[1]")
    pipeline, root, trace, _ = project_factory(
        owned={"case": (FIRST, OTHER)}, initial={"case": {FIRST: ORIGINAL, OTHER: PASSING}},
        fixes={"case": {"files": files}},
    )
    result = pipeline.run(root)
    assert result.status == "success", result.error
    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    assert record["runs"][0]["executed_cases"] == 2
    assert [f["file"] for f in attempt["returned_failures"]] == [FIRST]
    assert (attempt["before"], attempt["after"]) == (1, int(regress))
    assert attempt["decision"] == ("rejected" if regress else "accepted")
    if regress:
        assert "did not decrease" in attempt["reason"]
    else:
        assert attempt["suite_after"] == attempt["isolated_after"] == 0
    assert (root / FIRST).read_text().endswith(ORIGINAL if regress else FIXED)
    assert (root / OTHER).read_text().endswith(PASSING)
    prompt = trace.with_name("prompt-case").read_text()
    assert "do not resubmit unchanged files" in prompt and "Write a single JSON object" in prompt


@pytest.mark.parametrize("disk", [False, True])
@pytest.mark.parametrize("remaining,status", [(0, "OMITTED"), (2, "PARTIAL")])
def test_partial_repair_preserves_safety_and_quoted_input(tmp_path, monkeypatch, config, disk, remaining, status):
    config["implement"] = {"existing_output_files_prompt_limit": len(ORIGINAL) + remaining}
    if not disk:
        del config["ai_commands"]["implement_one_shot"]
    quote = "Deliver every other file of this task the same way"
    (tmp_path / DESIGN).write_text(quote)
    monkeypatch.setattr(implementer.generator_module, "_inject_project_context", lambda p, root: "前置き\n" + p)
    calls = capture(monkeypatch, {FIRST: FIXED}, disk=disk)
    GreenfieldPipeline()._reimplement_tasks(
        tmp_path, [TASK], "Incorrect index.", config,
        feedback_output_paths=DeclaredOutputs(tmp_path, TASK.expected_outputs),
    )
    [(_, prompt)] = calls
    assert f"Design document content:\n{quote}\n" in prompt
    assert f"FULL: {FIRST}\n- {status}: {OTHER}" in prompt
    safety = prompt.split("Safety rule", 1)[1]
    assert ("overrides the whole-file" in safety) == (not disk)
    assert "read the full file before editing it" in safety
    assert "text blocks are ignored once files have been changed on disk" in safety
    assert "If you cannot read and edit files on disk, omit those files" in safety
    assert quote not in safety and "every other changed file" in safety
    assert (tmp_path / OTHER).read_text() == PASSING


@pytest.mark.parametrize("disk", [False, True])
def test_initial_contract_and_syntax_retry_still_require_all_kinds(tmp_path, monkeypatch, config, disk):
    approved_steps(tmp_path)
    spec = ImplementSpec(DESIGN, ["src", "checks"], expected_outputs=[SOURCE, FIRST], task_title=TASK.title)
    files = {SOURCE: "def deliver(item):\n    return 'sent'\n", FIRST: FIXED}
    calls = capture(monkeypatch, {SOURCE: "def broken(:\n"}, files, disk=disk)
    result = Implementer(
        tmp_path, config=config, ai_command="standard" if disk else None, use_derived_steps=True,
    ).run_implement(spec)
    assert set(result.generated_files) == {tmp_path / path for path in files}
    assert len(calls) == 2
    for _, prompt in calls:
        assert f"MUST produce every one:\n- {SOURCE}\n- {FIRST}" in prompt
        assert "author BOTH" in prompt and "permitted repair scope" not in prompt
        assert "shared_setup" in prompt and HELPER in prompt and "generate for each one" not in prompt
        assert ("edit each file below" in prompt) == disk
        assert "approved steps do not expand" in prompt
        assert "other tasks" in prompt and "designated helpers" in prompt and "no undeclared files" in prompt
    assert "Regenerate ALL files for this task" in calls[-1][1]


def test_repair_can_update_a_shared_cause_and_its_caller(tmp_path, monkeypatch, config):
    (tmp_path / "src").mkdir()
    (tmp_path / SOURCE).write_text("def deliver(item):\n    return None\n")
    caller = "from delivery import deliver\n\ndef test_delivery():\n    assert deliver('荷') == 'sent'\n"
    (tmp_path / FIRST).write_text(caller)
    files = {
        SOURCE: "def send(item):\n    return 'sent'\n",
        FIRST: caller.replace("import deliver", "import send").replace("deliver(", "send("),
    }
    calls = capture(monkeypatch, files)
    spec = ImplementSpec(DESIGN, [SOURCE, FIRST, OTHER], expected_outputs=[SOURCE, FIRST, OTHER])
    result = Implementer(
        tmp_path, config=config, _single_attempt=True,
        _feedback_outputs=DeclaredOutputs(tmp_path, spec.expected_outputs),
    ).run_implement(spec)
    assert set(result.generated_files) == {tmp_path / path for path in files}
    for path, body in files.items():
        assert (tmp_path / path).read_text().endswith(body)
    assert "necessary coordinated changes" in calls[0][1] and "author BOTH" not in calls[0][1]
    assert (tmp_path / OTHER).read_text() == PASSING


@pytest.mark.parametrize("outputs,target,writes_tests", [
    ([HELPER], HELPER, True),
    (["checks/", "checks/*.py"], FIRST, True),
    (["src/test_delivery.py"], "src/test_delivery.py", True),
    ([SOURCE], SOURCE, False),
    (["src/"], SOURCE, False),
])
def test_observation_and_setup_guidance_only_for_assigned_tests(
    tmp_path, monkeypatch, config, outputs, target, writes_tests,
):
    calls = capture(monkeypatch, {target: "value = 1\n"})
    spec = ImplementSpec(DESIGN, ["src", "checks"], expected_outputs=outputs, task_description=TASK.description)
    Implementer(tmp_path, config=config).run_implement(spec)
    [(_, prompt)] = calls
    assert "approved steps do not expand" in prompt
    for path in outputs:
        assert f"- {path}\n" in prompt
    for rule in ("before triggering", "execution contexts", "actual completion", "observation cannot start",
                 "observer readiness", "target identity", "events actually seen", "late or missing completion",
                 "only invariant parts", "design permits", "cases stay isolated", "clean up, even on failure",
                 "observe it afresh", "never reuse mutable state, actions under test or their results"):
        assert prompt.count(rule) == int(writes_tests)
    if writes_tests:
        assert "one monotonic clock" in prompt and "Do not retry it, discard it" in prompt
        assert "wait with a timeout" in prompt and "runnable on its own" in prompt


@pytest.mark.parametrize("outputs,description,verify", [
    ([FIRST], "", False), ([], TASK.description, False), ([FIRST], TASK.description, True),
])
def test_manual_and_verification_keep_original_instructions(tmp_path, monkeypatch, config, outputs, description, verify):
    approved_steps(tmp_path)
    calls = capture(monkeypatch, {FIRST: FIXED})
    spec = ImplementSpec(DESIGN, [FIRST], expected_outputs=outputs, task_description=description)
    Implementer(tmp_path, config=config, use_derived_steps=True, _from_verification=verify).run_implement(
        spec, feedback=f"{FIRST}::test_delivery",
    )
    [(_, prompt)] = calls
    assert "generate for each one" in prompt and "repeat this block for each file" in prompt
    assert "permitted repair scope" not in prompt and "approved steps do not expand" not in prompt
    assert "observer readiness" not in prompt and "only invariant parts" not in prompt


def test_derivation_covers_the_shared_design_once_across_distinct_tasks(tmp_path):
    docs = [
        Node(path, "design_doc", path, {"content": content})
        for path, content in [(DESIGN, "Deliver and display."), ("docs/storage.md", "Store and archive.")]
    ]
    calls = []

    def derive(prompt):
        calls.append(prompt)
        return json.dumps([dict(id="wire_delivery", kind="test", rationale="Check both.",
                                expected_outputs=[FIRST, OTHER], required_axes=["destination"])])

    deriver = SubprocessAiCommandImplStepDeriver(derive, provider_id="fake")
    for path in (FIRST, OTHER):
        [step] = deriver.derive_steps(ImplementSpec(DESIGN, [path]), docs, {"project_root": tmp_path})
        assert step.expected_outputs == [FIRST, OTHER] and step.required_axes == ["destination"]
    [prompt] = calls
    assert f"design_node: {DESIGN}" in prompt and "Store and archive." in prompt
    rules = " ".join(prompt.split())
    assert "outcomes owned by" in rules and "several tasks" in rules
    assert "independent work" in rules and "each distinct step once" in rules
    for rule in ("durable state/event", "verification steps", "actual trigger", "boundary cases", "required_axes"):
        assert rule in rules


def _return_to_owner(root, config, outputs, *, peer=(), body=False, detail=""):
    from pathlib import Path

    from codd.greenfield.implement_test_feedback import CLAIM_DIRECTORY, _Feedback

    task = ImplementTaskRef("owner", DESIGN, expected_outputs=outputs, title=TASK.title)
    tasks = [task, ImplementTaskRef("peer", DESIGN, expected_outputs=peer)]
    pipeline = GreenfieldPipeline()
    runner = _Feedback(
        pipeline, root, tasks, {"rounds": [], "ignored": [], "environment_paths": []}, {}, config, None,
        tuple(map(Path, config["scan"]["test_dirs"])), [], (),
    )
    runner.outputs = runner.round_outputs()
    scope = runner.scope("owner", runner.test_tree_paths({}) if body else {})
    feedback_text = runner.attempt_feedback(
        {"attempts": []}, {"recipient": "body" if body else "test"}, [], {}, root / CLAIM_DIRECTORY / "1-1.json",
    )
    pipeline._reimplement_tasks(root, [task], feedback_text + detail, config, feedback_output_paths=scope)
    return scope


@pytest.mark.parametrize("disk", [False, True])
@pytest.mark.parametrize("competing", [False, True])
def test_repair_shows_only_exclusions_under_writable_directories(tmp_path, monkeypatch, config, disk, competing):
    approved_steps(tmp_path)
    if not disk:
        del config["ai_commands"]["implement_one_shot"]
    peer = ("checks-extra/remote.py", "src/unrelated.py")
    if competing:
        peer += (HELPER, "checks/fixtures/nested.py", "checks/fixtures/")
    calls = capture(monkeypatch, {FIRST: FIXED}, disk=disk)
    scope = _return_to_owner(tmp_path, config, ("checks/",), peer=peer)
    [(_, prompt)] = calls
    assert ("list only the paths" in prompt) == disk
    assert "shared_setup" in prompt and HELPER in prompt
    assert "permitted repair scope:\n- checks/\n" in prompt
    assert "checks-extra/remote.py" not in prompt and "src/unrelated.py" not in prompt
    assert "checks/fixtures/nested.py" not in prompt
    assert scope.allows(tmp_path / HELPER) == (not competing)
    assert ("Excluded from repair" in prompt) == competing
    if competing:
        assert "do not edit or submit" in prompt
        assert f"\n- checks/fixtures/\n- {HELPER}\n" in prompt


def test_repair_respects_protected_test_tree_inside_source_scope(tmp_path, monkeypatch, config):
    from codd.cli import CoddCLIError

    config["scan"] = {"test_dirs": ["./src/qa", "elsewhere"], "source_dirs": ["src"]}
    calls = capture(monkeypatch, {"src/qa/new.py": "value = 1\n"})
    with pytest.raises(CoddCLIError, match="write outside declared outputs: src/qa/new.py"):
        _return_to_owner(tmp_path, config, ("src/",), body=True)
    [(_, prompt)] = calls
    assert "Excluded from repair" in prompt and "\n- src/qa/\n" in prompt
    assert "elsewhere" not in prompt and "Leave every file in the test tree unchanged" in prompt
    assert "observer readiness" not in prompt and not (tmp_path / "src/qa/new.py").exists()


@pytest.mark.parametrize("disk", [False, True])
@pytest.mark.parametrize("partial", [False, True])
def test_initial_existing_output_can_be_read_only_context(tmp_path, monkeypatch, config, disk, partial):
    helper = "def support():\n    return 'shared'\n"
    (tmp_path / HELPER).write_text(helper)
    if partial:
        config["implement"] = {"existing_output_files_prompt_limit": len(ORIGINAL) + 3}
    if not disk:
        del config["ai_commands"]["implement_one_shot"]
    calls = capture(monkeypatch, {FIRST: FIXED}, disk=disk)
    outputs = [HELPER, "checks"] if partial else ["checks", HELPER]
    spec = ImplementSpec(DESIGN, outputs, expected_outputs=[FIRST], task_title=TASK.title)
    result = Implementer(tmp_path, config=config, ai_command="standard" if disk else None).run_implement(spec)
    [(_, prompt)] = calls
    assert f"MUST produce every one:\n- {FIRST}\n" in prompt and "author BOTH" in prompt
    assert ORIGINAL in prompt and f"--- BEGIN EXISTING FILE {HELPER} ---" in prompt
    assert (f"PARTIAL: {HELPER}" if partial else helper) in prompt
    assert "read-only context" in prompt and "no undeclared files" in prompt
    assert f"=== FILE: {FIRST} ===" in prompt and f"=== FILE: {HELPER} ===" not in prompt
    assert ("edit every existing declared deliverable in place" if disk else "Return every declared file in full") in prompt
    for demand in ("job is to EDIT them", "for each path shown", "edit each file below", "leave a file below out"):
        assert demand not in prompt
    assert ("list only the paths" in prompt) == disk
    assert result.generated_files == [tmp_path / FIRST] and (tmp_path / HELPER).read_text() == helper


@pytest.mark.parametrize("repair", [False, True])
@pytest.mark.parametrize("root,output,observes", [
    ("./checks", HELPER, True),
    ("checks", "./checks/support.py", True),
    ("checks", "src/spec/schema.py", False),
])
def test_observation_guidance_follows_owned_kind_and_normalized_roots(
    tmp_path, monkeypatch, config, repair, root, output, observes,
):
    config["scan"] = {"test_dirs": [root], "source_dirs": ["src"]}
    calls = capture(monkeypatch, {output.removeprefix("./"): "value = 1\n"})
    # Quoted evidence can mention the opposite recipient.
    quote = "\nRepair the application code." if observes else "\nWrite a single JSON object"
    if repair:
        _return_to_owner(tmp_path, config, (output,), body=not observes, detail=quote)
    else:
        spec = ImplementSpec(DESIGN, ["src", "checks"], expected_outputs=[output], task_title=TASK.title)
        Implementer(tmp_path, config=config).run_implement(spec, feedback=quote)
    [(_, prompt)] = calls
    assert quote.strip() in prompt
    assert prompt.count("observer readiness") == prompt.count("only invariant parts") == int(observes)
    assert ("Elapsed-time measurements:" in prompt) == (root == "checks")
    if repair:
        assert ("Leave every file in the test tree unchanged" in prompt) == (not observes)


@pytest.mark.parametrize("remaining,status", [(0, "OMITTED"), (3, "PARTIAL")])
def test_partial_repair_without_selector_reports_only_written_paths(tmp_path, monkeypatch, config, remaining, status):
    del config["ai_commands"]["implement_one_shot"]
    config["implement"] = {"existing_output_files_prompt_limit": len(ORIGINAL) + remaining}
    calls = capture(monkeypatch, {FIRST: FIXED})
    _return_to_owner(tmp_path, config, TASK.expected_outputs)
    [(_, prompt)] = calls
    assert f"{status}: {OTHER}" in prompt
    assert "repeat this block for each changed file" in prompt
    safety = prompt.split("Safety rule", 1)[1]
    assert "list only the paths of the files you wrote" in safety and "one per line" in safety
    assert "omit those files" in safety and "changed FULL files and required new files" in safety
    assert "follow the feedback's reporting instructions instead" in prompt and "Write a single JSON object" in prompt
    assert (tmp_path / OTHER).read_text() == PASSING


def test_repair_does_not_treat_a_file_as_a_writable_parent(tmp_path, monkeypatch, config):
    nested = f"{FIRST}/not_an_output.py"
    calls = capture(monkeypatch, {FIRST: FIXED})
    scope = _return_to_owner(tmp_path, config, (FIRST,), peer=(nested,))
    [(_, prompt)] = calls
    assert scope.names == (FIRST,) and not scope.allows(tmp_path / nested)
    assert nested not in prompt and "Excluded from repair" not in prompt


def test_body_feedback_takes_precedence_over_a_test_shaped_name(project_factory):
    from dataclasses import replace

    module = "src/stub_app/test_catalog.py"
    case = "from stub_app import test_catalog\n\ndef test_lookup():\n    assert test_catalog.lookup() == 'book'\n"
    pipeline, root, trace, _ = project_factory(
        owned={"case": (FIRST,), "catalog": (module,)},
        initial={"case": {FIRST: case}, "catalog": {module: "def lookup():\n    raise ValueError('missing')\n"}},
        fixes={"catalog": {"files": {module: "def lookup():\n    return 'book'\n"}}},
    )
    list_tasks = pipeline.task_lister
    pipeline.task_lister = lambda project: [
        replace(task, dependencies=("catalog",)) if task.task_id == "case" else task for task in list_tasks(project)
    ]
    result = pipeline.run(root)
    assert result.status == "success", result.error
    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    assert (attempt["recipient"], attempt["decision"], attempt["verdict"]) == ("body", "accepted", "fixed")
    assert all(run["executed_cases"] == 1 for run in record["runs"])
    assert attempt["suite_after"] == attempt["isolated_after"] == 0
    prompt = trace.with_name("prompt-catalog").read_text()
    assert "Leave every file in the test tree unchanged" in prompt and "Elapsed-time measurements:" in prompt
    assert "observer readiness" not in prompt and "only invariant parts" not in prompt


@pytest.mark.parametrize("output,observes", [
    ("quality/tools/clock.ts", True),
    ("lib/spec/shape.ts", False),
    ("lib/shape.test.ts", True),
])
def test_initial_example_and_observation_follow_the_declaration(tmp_path, monkeypatch, config, output, observes):
    config["project"]["language"] = "typescript"
    config["scan"] = {"test_dirs": ["checks", "./quality/tools/"], "source_dirs": ["./lib"]}
    other = "checks/other.ts"
    calls = capture(monkeypatch, {output: "export const label = 'ready'\n"})
    spec = ImplementSpec(DESIGN, [other, "lib", "quality"], expected_outputs=[output], task_title=TASK.title)
    Implementer(tmp_path, config=config).run_implement(spec)
    [(_, prompt)] = calls
    assert prompt.count("observer readiness") == prompt.count("only invariant parts") == int(observes)
    assert f"=== FILE: {output} ===" in prompt and f"=== FILE: {other} ===" not in prompt
    assert not (tmp_path / other).exists()


@pytest.mark.parametrize("remaining,proposal,rejection", [
    (3, "edit", None),
    (0, "edit", None),
    (3, "edit-with-selector", None),
    (3, "file", "Refusing whole-file replacements"),
    (0, "file", "Refusing whole-file replacements"),
    (3, "outside", "write outside declared outputs: checks/inputs.txt"),
    (0, "wrong-path", "no file change proposed: checks/inputs.txt"),
    (0, "invalid", "syntax gate rejected"),
    (3, "unchanged", "did not decrease"),
    (0, "regress", "did not decrease"),
])
def test_incomplete_repair_via_stdout(project_factory, monkeypatch, remaining, proposal, rejection):
    import subprocess
    from types import SimpleNamespace

    from codd import ai_invoke

    pipeline, root, trace, _ = project_factory(
        rounds=1, owned={"case": (OTHER, FIRST)}, initial={"case": {FIRST: ORIGINAL, OTHER: PASSING}},
    )
    outside = "checks/inputs.txt"
    (root / outside).write_bytes(b"shared\r\n")
    load = implementer.generator_module.load_project_config

    def settings(project, *args, **kwargs):
        cfg = load(project, *args, **kwargs)
        assert not cfg["ai_commands"].get("implement_one_shot")
        if not (root / OTHER).exists():
            return cfg
        if proposal == "edit-with-selector":
            cfg = {**cfg, "ai_commands": {**cfg["ai_commands"], "implement_one_shot": pipeline.ai_command}}
        # Count the actual first file, including its generated provenance header.
        limit = len((root / OTHER).read_text()) + remaining
        return {**cfg, "implement": {**cfg.get("implement", {}), "existing_output_files_prompt_limit": limit}}

    prompts = []
    before = {}

    def run(argv, **kwargs):
        prompt = kwargs.get("input", "")
        if "--- REVIEW FEEDBACK" not in prompt:
            return subprocess.run(argv, **kwargs)
        prompts.append(prompt)
        before.update({name: (root / name).read_bytes() for name in (FIRST, OTHER, outside)})
        fixed = before[FIRST].decode().replace(ORIGINAL, FIXED)
        reply = FIRST
        if proposal == "file":
            reply = f"=== FILE: {FIRST} ===\n{fixed}"
        elif proposal != "unchanged":
            (root / FIRST).write_text("def broken(:\n" if proposal == "invalid" else fixed)
            if proposal == "outside":
                (root / outside).write_text("changed\n")
                reply += f"\n{outside}"
            if proposal == "wrong-path":
                reply = outside
            if proposal == "regress":
                (root / OTHER).write_text(before[OTHER].decode().replace("[0]", "[1]"))
                reply += f"\n{OTHER}"
        return subprocess.CompletedProcess(argv, 0, reply + "\n", "")

    monkeypatch.setattr(implementer.generator_module, "load_project_config", settings)
    monkeypatch.setattr(ai_invoke, "subprocess", SimpleNamespace(run=run, TimeoutExpired=subprocess.TimeoutExpired))
    result = pipeline.run(root)
    assert result.status == "success", result.error
    [prompt] = prompts
    status = "PARTIAL" if remaining else "OMITTED"
    assert f"- FULL: {OTHER}\n- {status}: {FIRST}" in prompt
    assert "list only the paths of the files you wrote" in prompt
    if proposal == "edit-with-selector":
        assert "Write the output files to disk" in prompt
    else:
        assert "After editing on disk, list only the paths" in prompt
    [record] = feedback(root)["rounds"]
    [attempt] = record["attempts"]
    assert attempt["suite_before"] == attempt["isolated_before"] == 1
    assert (root / OTHER).read_bytes() == before[OTHER]
    assert (root / outside).read_bytes() == before[outside]
    if rejection:
        assert attempt["decision"] == "rejected" and rejection in attempt["reason"]
        assert (root / FIRST).read_bytes() == before[FIRST]
        if proposal in ("unchanged", "regress"):
            assert attempt["suite_after"] == 1
        else:
            assert attempt["suite_after"] is None
    else:
        assert attempt["decision"] == "accepted", attempt["reason"]
        assert attempt["suite_after"] == attempt["isolated_after"] == 0
        assert [r["executed_cases"] for r in record["runs"]] == [2, 1, 2, 1]
        runs = [s for s in trace.read_text().splitlines() if s.startswith(("suite", "isolate "))]
        assert runs == ["suite", f"isolate {FIRST}::test_delivery"] * 2 + ["suite"]
        assert (root / FIRST).read_bytes() == before[FIRST].replace(ORIGINAL.encode(), FIXED.encode())


@pytest.mark.parametrize("mode", ["initial", "ordinary-feedback", "single", "verification", "full-repair", "one-shot"])
def test_path_list_is_not_a_file_block_outside_incomplete_repairs(tmp_path, monkeypatch, config, mode):
    from codd.cli import CoddCLIError

    if mode != "one-shot":
        del config["ai_commands"]["implement_one_shot"]
    repair = mode in ("full-repair", "one-shot")
    if not repair:
        config["implement"] = {"existing_output_files_prompt_limit": 2}
    spec = ImplementSpec(DESIGN, [FIRST], expected_outputs=[FIRST], task_title=TASK.title)
    calls = []

    def paths_only(command, prompt, **options):
        calls.append((command, prompt))
        assert "file_capture_fallback" not in options
        return FIRST

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", paths_only)
    runner = Implementer(
        tmp_path, config=config, sleep=lambda _: None, _from_verification=mode == "verification",
        _single_attempt=repair or mode == "single",
        _feedback_outputs=DeclaredOutputs(tmp_path, [FIRST]) if repair else None,
    )
    with pytest.raises(CoddCLIError, match="0 generated files"):
        runner.run_implement(spec, feedback=None if mode == "initial" else "A test failed.")
    assert len(calls) == (1 if repair or mode == "single" else 1 + implementer.DEFAULT_NO_USABLE_FILE_RETRIES)
    assert (calls[0][0] == "one-shot") == (mode == "one-shot")
    assert all("list only the paths" not in prompt for _, prompt in calls)
    assert (tmp_path / FIRST).read_text() == ORIGINAL


@pytest.mark.parametrize("root,directory", [("qa", "qa/"), ("./qa", "qa/"), ("qa", "./qa/later")])
def test_structural_test_directory_does_not_assign_tests(tmp_path, monkeypatch, config, root, directory):
    from codd.greenfield.pipeline import _required_kinds

    config["scan"] = {"test_dirs": [root], "source_dirs": ["src"]}
    task = ImplementTaskRef("create", DESIGN, expected_outputs=(SOURCE, directory), title="Create delivery")
    assert _required_kinds(task, config) == {"source"}
    calls = capture(monkeypatch, {SOURCE: "def deliver():\n    return 'sent'\n"})
    spec = ImplementSpec(DESIGN, [SOURCE, directory], expected_outputs=list(task.expected_outputs), task_title=task.title)
    result = Implementer(tmp_path, config=config).run_implement(spec)
    [(_, prompt)] = calls
    assert f"MUST produce every one:\n- {SOURCE}\n- {directory}\n" in prompt
    assert "observer readiness" not in prompt and "only invariant parts" not in prompt
    assert result.generated_files == [tmp_path / SOURCE]
    assert (tmp_path / directory).is_dir() and not list((tmp_path / directory).iterdir())


@pytest.mark.parametrize("repair", [False, True])
def test_test_file_glob_and_explicit_directory_recipient_keep_guidance(tmp_path, monkeypatch, config, repair):
    config["scan"]["test_dirs"] = ["./checks"]
    calls = capture(monkeypatch, {FIRST: FIXED})
    if repair:
        scope = DeclaredOutputs(tmp_path, ["checks/"])
        scope.recipient = "test"
        GreenfieldPipeline()._reimplement_tasks(tmp_path, [TASK], "Fix the index.", config, feedback_output_paths=scope)
    else:
        spec = ImplementSpec(DESIGN, ["checks"], expected_outputs=["./checks/*.py"], task_title=TASK.title)
        Implementer(tmp_path, config=config).run_implement(spec)
    [(_, prompt)] = calls
    assert prompt.count("observer readiness") == prompt.count("only invariant parts") == 1


@pytest.mark.parametrize("disk", [False, True])
def test_node_only_declaration_keeps_the_existing_implementation_editable(tmp_path, monkeypatch, config, disk):
    approved_steps(tmp_path)
    if not disk:
        del config["ai_commands"]["implement_one_shot"]
    (tmp_path / "src").mkdir()
    original = "def deliver():\n    return 'pending'\n"
    (tmp_path / SOURCE).write_text(original)
    updated = original.replace("pending", "sent")
    calls = capture(monkeypatch, {SOURCE: updated}, disk=disk)
    node = "module:delivery.deliver"
    spec = ImplementSpec(DESIGN, [SOURCE], expected_outputs=[node], task_title="Update delivery")
    result = Implementer(tmp_path, config=config, use_derived_steps=True).run_implement(spec)
    [(_, prompt)] = calls
    assert f"MUST produce every one:\n- {node}\n" in prompt
    assert original in prompt and f"=== FILE: {SOURCE} ===" in prompt
    assert "read-only context" not in prompt and "no undeclared files" not in prompt
    assert "shared_setup" in prompt and PASSING in prompt and "generate for each one" not in prompt
    assert ("edit each file below" if disk else "response for each path") in prompt
    assert result.generated_files == [tmp_path / SOURCE] and (tmp_path / SOURCE).read_text().endswith(updated)


def test_node_alongside_a_file_keeps_unrelated_context_read_only(tmp_path, monkeypatch, config):
    calls = capture(monkeypatch, {FIRST: FIXED})
    node = "module:delivery.deliver"
    spec = ImplementSpec(DESIGN, [OTHER, FIRST], expected_outputs=[node, FIRST], task_title=TASK.title)
    result = Implementer(tmp_path, config=config).run_implement(spec)
    [(_, prompt)] = calls
    assert f"MUST produce every one:\n- {node}\n- {FIRST}\n" in prompt
    assert "read-only context" in prompt and "no undeclared files" in prompt
    assert f"=== FILE: {FIRST} ===" in prompt and f"=== FILE: {OTHER} ===" not in prompt
    assert result.generated_files == [tmp_path / FIRST] and (tmp_path / OTHER).read_text() == PASSING


@pytest.mark.parametrize("bare_json", [False, True], ids=["file-block", "json-only"])
def test_read_only_claim_instructions_match_the_dispatched_report(project_factory, monkeypatch, bare_json):
    from tests.greenfield.test_implement_test_feedback_batch import APP, CLAIM, setup_claim_project

    pipeline, root, trace = setup_claim_project(project_factory, returned={})
    invoke = implementer.generator_module._invoke_ai_command
    prompts = []

    def report(command, prompt, **kwargs):
        output = invoke(command, prompt, **kwargs)
        if output.startswith(f"=== FILE: {CLAIM} ==="):
            prompts.append(prompt)
            if bare_json:
                return output.split("\n", 1)[1]
        return output

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", report)
    result = pipeline.run(root)
    assert result.status == "success", result.error
    first, second = feedback(root)["rounds"]
    # This project returns to the same owner in a second round. The report
    # path in the first prompt is the one actually returned by the stub.
    [prompt, next_prompt] = prompts
    assert f"Write a single JSON object to {CLAIM} " in prompt
    assert f"Write a single JSON object to {CLAIM} " not in next_prompt
    assert second["attempts"][0]["owner"] == first["attempts"][0]["owner"]
    rule = "If you cannot write the report to disk, return only one FILE block"
    assert rule in prompt and "specified report path" in prompt and "JSON object as its body" in prompt
    if bare_json:
        [attempt] = first["attempts"]
        assert attempt["decision"] == "rejected" and "no file change proposed" in attempt["reason"]
        assert "claim" not in attempt and not (root / CLAIM).exists()
        return
    claim, body = first["attempts"]
    assert claim["decision"] == "declined" and claim["claim"]["path"] == APP
    assert body["recipient"] == "body" and body["decision"] == "accepted"
    assert rule not in trace.with_name("prompt-application").read_text()
