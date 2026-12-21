"""Observe the actual implement prompts for a command that transforms records."""

from dataclasses import replace

import pytest

from codd import implementer
from codd.greenfield import pipeline
from codd.greenfield.implement_test_feedback import DeclaredOutputs
from codd.llm.impl_step_deriver import ImplStep, ImplStepCacheRecord, impl_step_cache_path, write_impl_step_cache
from codd.llm.plan_deriver import DerivedTask, DerivedTaskCacheRecord, write_derived_task_cache


DESIGN = "docs/transform.md"
READER = "quality/records.py"
COMMAND = "lib/transform.py"
DIRECT = "Direct test dependency (read-only reference)"


def task(name, title, *outputs, uses=(), approved=True):
    return DerivedTask(
        name, title, f"Private instructions for {name}.", DESIGN, "detailed",
        expected_outputs=list(outputs), dependencies=list(uses), approved=approved,
    )


RECORDS = task("records", "Read emitted records", READER)
ROWS = task("rows", "Check row order and field boundaries", "quality/rows.py", uses=("records",))
ERRORS = task("errors", "Check diagnostics and exit status", "quality/errors.py", uses=("records",))
BODY = task("body", "Transform the stream", COMMAND)
MIXED = task("both", "Change both layers", "quality/more.py", "lib/more.py")


@pytest.fixture
def generate(tmp_path, monkeypatch):
    (tmp_path / "docs").mkdir()
    (tmp_path / DESIGN).write_text("Emit grouped records and report invalid input.\n")
    config = {
        "project": {"type": "cli", "language": "python"},
        "scan": {"source_dirs": ["lib"], "test_dirs": ["quality"]},
        "ai_commands": {"implement": "standard", "implement_one_shot": "one-shot"},
    }
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: config)

    def run(owner, *others, manual=False, outputs=None, steps=False, **options):
        write_derived_task_cache(
            tmp_path / ".codd/derived_tasks/plan.yaml",
            DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [*others, owner]),
        )
        current = next(t for t in pipeline._default_task_lister(tmp_path) if t.task_id == owner.id)
        outputs = current.expected_outputs if outputs is None else outputs
        calls = []

        def invoke(command, prompt, **kwargs):
            calls.append((command, prompt))
            return "".join(f"=== FILE: {path} ===\nvalue = 1\n" for path in outputs)

        monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", invoke)
        if not manual:
            options.update(task_title=current.title, task_description=current.description)
        [result] = implementer.implement_tasks(
            tmp_path, design=current.design_node, output_paths=["lib", "quality"],
            expected_outputs=outputs, use_derived_steps=steps, **options,
        )
        assert set(result.generated_files) == {tmp_path / path for path in outputs}
        [call] = calls
        return call

    return run


def test_only_direct_approved_test_titles_reach_the_producer(generate):
    indirect = task("list", "Check the index", "quality/index.py", uses=("rows",))
    other = task("other", "Check the total", "quality/total.py")
    pending = task("pending", "Check a draft format", "quality/draft.py", uses=("records",), approved=False)
    body = replace(BODY, dependencies=["records"], test_kinds=["unit"])
    mixed = replace(MIXED, dependencies=["records"])
    scaffold = task("create", "Create folders", "quality/", uses=("records",))
    unrelated = (indirect, other, pending, body, mixed, scaffold)
    command, prompt = generate(RECORDS, ROWS, ERRORS, *unrelated)
    assert command == "one-shot"
    assert f"MUST produce every one:\n- {READER}\n" in prompt
    assert "approved steps do not expand" in prompt
    assert "titles for context only, outside your scope" in prompt
    for peer in (ROWS, ERRORS):
        assert prompt.count(peer.title) == 1
    for peer in unrelated:
        assert peer.title not in prompt
    for peer in (ROWS, ERRORS, *unrelated):
        assert peer.description not in prompt
        assert all(path not in prompt for path in peer.expected_outputs if not path.endswith("/"))

    _, changed = generate(RECORDS, ROWS, replace(ERRORS, dependencies=["rows"]), *unrelated)
    assert ROWS.title in changed and ERRORS.title not in changed
    _, detached = generate(RECORDS, replace(ROWS, dependencies=[]), *unrelated)
    assert ROWS.title not in detached and "titles for context only" not in detached


@pytest.mark.parametrize("overflow", [False, True])
def test_consumer_identifies_existing_direct_test_artifact_without_copying_it(tmp_path, generate, overflow):
    upstream = task("raw", "Capture both channels", "quality/raw.py")
    records = replace(RECORDS, dependencies=["raw"])
    owner = replace(ROWS, dependencies=["body", "records", "both"])
    content = "def read_groups(channel):\n    return channel.splitlines()\n"
    if overflow:
        content += "#" + "x" * implementer.DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT
    for peer in (upstream, records, BODY, MIXED):
        for path in peer.expected_outputs:
            target = tmp_path / path
            target.parent.mkdir(exist_ok=True)
            target.write_text(content if path == READER else "value = 42\n")

    command, prompt = generate(owner, records, upstream, BODY, MIXED)
    assert command == ("standard" if overflow else "one-shot")
    assert prompt.count(DIRECT) == 1
    assert "read-only declaration" not in prompt
    assert "never guess a call" in prompt and "follow the DESIGN" in prompt
    assert READER not in prompt.split("Mandatory instructions:", 1)[0]
    assert (tmp_path / READER).read_text() == content
    if overflow:
        assert f"{DIRECT}\n--- DEPENDENCY ARTIFACT {READER} (distance-1 producer — path only" in prompt
        assert prompt.count(READER) == 1 and "read_groups" not in prompt
        assert "Write the output files to disk" in prompt
    else:
        assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {READER} ---" in prompt
        assert prompt.count(content) == 1
        assert "BEGIN DEPENDENCY ARTIFACT quality/raw.py" in prompt
        assert "BEGIN DEPENDENCY ARTIFACT lib/transform.py" in prompt


def test_missing_file_is_only_a_declaration_and_an_owned_alias_is_not_read_only(tmp_path, generate):
    records = replace(RECORDS, expected_outputs=[READER, "./quality/rows.py", "quality/notes.md"])
    command, prompt = generate(ROWS, records)
    assert command == "standard"
    assert f'read-only declaration, no artifact shown): "{READER}"' in prompt
    assert "never guess a call" in prompt
    assert "binding import contract" not in prompt
    assert "./quality/rows.py" not in prompt and "quality/notes.md" not in prompt
    assert not (tmp_path / READER).exists()
    assert f"MUST produce every one:\n- {ROWS.expected_outputs[0]}\n" in prompt


def test_shared_design_steps_keep_both_directions_separate(tmp_path, generate):
    (tmp_path / "quality").mkdir()
    (tmp_path / READER).write_text("def groups(): return []\n")
    downstream = replace(ERRORS, dependencies=["rows"], test_kinds=["unit"])
    step = ImplStep(
        "check_results", "test", "Check the output.", DESIGN,
        expected_outputs=[READER, *ROWS.expected_outputs], approved=True,
    )
    write_impl_step_cache(
        impl_step_cache_path(DESIGN, {"project_root": tmp_path}),
        ImplStepCacheRecord("stub", "key", DESIGN, "doc", "template", "now", [DESIGN], [step]),
    )
    command, prompt = generate(ROWS, RECORDS, downstream, steps=True, ai_command="standard")
    assert command == "standard"
    assert "check_results" in prompt and "Use other tasks' steps for integration only" in prompt
    assert prompt.count(downstream.title) == 1 and downstream.description not in prompt
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {READER} ---" in prompt
    assert prompt.count("def groups(): return []") == 1
    assert f"=== EXISTING FILE: {READER}" not in prompt
    assert not (tmp_path / downstream.expected_outputs[0]).exists()


@pytest.mark.parametrize("mode", ["manual", "review", "repair", "verification", "ambiguous", "partial"])
def test_references_require_a_unique_draft_and_preserve_withholding(tmp_path, generate, mode):
    (tmp_path / "lib").mkdir()
    (tmp_path / COMMAND).write_text("production_detail = 19\n")
    (tmp_path / "quality").mkdir()
    (tmp_path / READER).write_text("observation_detail = 23\n")
    owner = replace(ROWS, dependencies=["body", "records"])
    consumer = replace(ERRORS, dependencies=["rows"])
    others = [RECORDS, BODY, consumer]
    options = {}
    if mode == "manual":
        options["manual"] = True
    elif mode == "review":
        options["feedback"] = "Revisit the previous attempt."
    elif mode == "repair":
        scope = DeclaredOutputs(tmp_path, owner.expected_outputs)
        scope.recipient = "test"
        options.update(_single_attempt=True, _feedback_outputs=scope)
    elif mode == "verification":
        options.update(_from_verification=True, _rederived_tests=owner.expected_outputs)
    elif mode == "ambiguous":
        others.append(replace(owner, id="twin", title="Another assignment"))
    elif mode == "partial":
        options["outputs"] = owner.expected_outputs
        owner = replace(owner, expected_outputs=[*owner.expected_outputs, "quality/second.py"])
    command, prompt = generate(owner, *others, **options)
    assert "Direct test dependency" not in prompt and "never guess a call" not in prompt
    assert consumer.title not in prompt
    assert "observation_detail = 23" in prompt
    assert ("permitted repair scope" in prompt) == (mode == "repair")
    if mode == "verification":
        assert command == "one-shot"
        assert f"ARTIFACT {COMMAND} (implementation under test" in prompt
        assert "production_detail" not in prompt
    else:
        assert "production_detail = 19" in prompt


@pytest.mark.parametrize("owner,source,tests", [
    (RECORDS, False, True), (BODY, True, False), (MIXED, True, True),
])
def test_guidance_follows_the_declared_work_even_with_broad_output_paths(generate, owner, source, tests):
    readers = [replace(peer, dependencies=[owner.id]) for peer in (ROWS, ERRORS)]
    _, prompt = generate(owner, *readers)
    assert (ROWS.title in prompt) == (ERRORS.title in prompt) == (tests and not source)
    for phrase in (
        "sender and receiver policies and defaults", "without weakening validation, authentication or confidentiality",
        "ordinary finite input", "deadlines and safety limits", "early rejection of invalid or oversized input",
        "streaming, intentional cancellation and handoff",
    ):
        assert prompt.count(phrase) == int(source)
    for phrase in (
        "Share reading logic only", "expectations derived independently from the design",
        "Return actual values and their associations", "callers assert directly",
        "nested items, field boundaries, links and counts", "relative to the selected item",
        "missing or ambiguous required matches", "forbidden duplicates", "whole-output constraints",
        "actual target state", "original deadline", "explicit failures", "item count or other proxy",
        "select setup per case", "history, contention, load and subsequent observations",
        "all other preconditions when proving a rejection",
        "once on demand per run", "preserves the evidence", "When unsure, prepare separately",
        "uniqueness, authentication and the measured path", "alone and in the full suite",
        "clean up, even on failure", "only one live instance",
    ):
        assert prompt.count(phrase) == int(tests)


@pytest.mark.parametrize("where,original", [
    ("title", "Unpaired entries"),
    ("title", '"Unpaired entries"\n'),
    ("heading", "titles for context only"),
    ("reference", DIRECT),
    ("call", "never guess a call"),
    ("test", "relative to the selected item"),
    ("setup", "once on demand per run"),
    ("source", "sender and receiver policies"),
    ("path", '"quality/missing.py"'),
    ("design", DIRECT),
    ("prefix", "Unpaired entries"),
    ("old setup", "cases stay isolated. Start each case"),
    ("file", "Keep the existing text.  \n"),
])
def test_draft_only_text_cannot_authorize_a_batch_overwrite(
    tmp_path, monkeypatch, generate, capsys, where, original,
):
    hidden = "quality/previous.txt"
    target = tmp_path / hidden
    target.parent.mkdir()
    target.write_text(original)
    owner = BODY if where == "source" else ROWS
    [output] = owner.expected_outputs
    consumer = task("later", "Unpaired entries", hidden, uses=(owner.id,))
    paths = ["quality", "lib"]
    producer = RECORDS
    if where == "path":
        producer = replace(RECORDS, expected_outputs=["quality/missing.py"])
        paths.extend(producer.expected_outputs)
    else:
        (tmp_path / READER).write_text("def split_records(value): return value\n")
    if where == "file":
        owner = replace(owner, expected_outputs=[output, hidden])
    if where == "design":
        (tmp_path / DESIGN).write_text(f"Preserve the literal {original}.\n")
    prefix = "前付け\n" + (original if where == "prefix" else "Project context") + "\n"
    monkeypatch.setattr(implementer.generator_module, "_inject_project_context", lambda p, root: prefix + p)
    write_derived_task_cache(
        tmp_path / ".codd/derived_tasks/plan.yaml",
        DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [producer, owner, consumer]),
    )
    step = ImplStep(
        "revise", "test", "Revise the output.", DESIGN,
        expected_outputs=[output, hidden], approved=True, inferred=False,
    )
    write_impl_step_cache(
        impl_step_cache_path(DESIGN, {"project_root": tmp_path}),
        ImplStepCacheRecord("stub", "key", DESIGN, "doc", "template", "now", [DESIGN], [step]),
    )
    calls = []

    def invoke(command, prompt, **kwargs):
        calls.append((command, prompt))
        if command == "one-shot":
            return f"=== FILE: {output} ===\nvalue = 1\n=== FILE: {hidden} ===\nRevised\n"
        assert not (tmp_path / output).exists()
        assert target.read_text() == original
        return f"=== FILE: {output} ===\nvalue = 2\n"

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", invoke)
    [result] = implementer.implement_tasks(
        tmp_path, design=DESIGN, output_paths=paths, expected_outputs=owner.expected_outputs,
        task_title=owner.title, task_description=owner.description, use_derived_steps=True,
    )
    prompt = calls[0][1]
    assert prompt.startswith(prefix)
    assert (f"=== EXISTING FILE: {hidden} ===" in prompt) == (where == "file")
    if where == "file":
        assert f"=== EXISTING FILE: {hidden} ===\n{original.rstrip()}\n=== END EXISTING FILE ===" in prompt
    else:
        assert original in prompt
    if where in {"design", "prefix"}:
        assert prompt.count(original) == 2
    shown = where in {"design", "prefix", "old setup", "file"}
    assert [command for command, _ in calls] == (["one-shot"] if shown else ["one-shot", "standard"])
    assert ("unseen_existing_output" in capsys.readouterr().err) == (not shown)
    assert target.read_text() == ("Revised\n" if shown else original)
    assert set(result.generated_files) == ({tmp_path / output, target} if shown else {tmp_path / output})
    if not shown:
        assert "Write the output files to disk" in calls[1][1]


def _draft_prompt(root, owner, *peers, scan=None):
    """Inspect the prompt without asking a stub to write a pattern or a node ID."""
    import json

    config = {
        "project": {"type": "library"},
        "scan": scan or {"test_dirs": ["quality"], "source_dirs": ["lib"]},
    }
    write_derived_task_cache(
        root / ".codd/derived_tasks/plan.yaml",
        DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [*peers, owner]),
    )
    (root / ".codd/codd.yaml").write_text(json.dumps(config))
    current = next(t for t in pipeline._default_task_lister(root) if t.task_id == owner.id)
    spec = implementer.ImplementSpec(
        DESIGN, ["quality"], expected_outputs=list(current.expected_outputs),
        task_title=current.title, task_description=current.description,
    )
    return implementer._build_implementation_prompt(
        project_root=root, config=config, spec=spec,
        design_context=implementer.DesignContext(DESIGN, root / DESIGN, "Keep each group distinct."),
        dependency_documents=[], conventions=[], coding_principles=None,
    )


@pytest.mark.parametrize("kind", ["glob", "directory", "parent", "symlink", "hardlink", "glob-link", "missing"])
def test_only_distinct_dependencies_are_marked_read_only(tmp_path, kind):
    path = "quality/batch/member.dat"
    file = tmp_path / path
    file.parent.mkdir(parents=True)
    if kind != "missing":
        file.write_text("Preserve this member.\n")
    (tmp_path / READER).write_text("Preserve this reader.\n")
    owned = path
    if kind == "glob":
        owned = "quality/batch/*.dat"
    elif kind == "directory":
        owned = "quality/batch/"
    elif kind in {"parent", "missing"}:
        (file.parent / "part").mkdir()
        path = "quality/batch/part/../member.dat"
    else:
        owned = "quality/alias.dat"
        alias = tmp_path / owned
        if kind == "symlink":
            alias.symlink_to(file)
        else:
            alias.hardlink_to(file)
        if kind == "glob-link":
            owned = "quality/a*.dat"
    owner = replace(ROWS, expected_outputs=[*ROWS.expected_outputs, owned])
    producer = replace(RECORDS, expected_outputs=[path, READER])
    prompt = _draft_prompt(tmp_path, owner, producer)
    assert f"- {owned}\n" in prompt
    if kind != "missing":
        assert f"--- BEGIN DEPENDENCY ARTIFACT {path} ---\nPreserve this member." in prompt
    assert prompt.count("Direct test dependency") == 1
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {READER} ---" in prompt


def test_two_assignments_for_the_same_file_are_ambiguous_even_under_different_names(tmp_path):
    (tmp_path / "quality").mkdir()
    (tmp_path / READER).write_text("Existing observation.\n")
    alias = "quality/other.py"
    (tmp_path / alias).hardlink_to(tmp_path / READER)
    prompt = _draft_prompt(tmp_path, RECORDS, task("other", "Another reader", alias), ROWS)
    assert "Existing observation." in prompt
    assert ROWS.title not in prompt


@pytest.mark.parametrize("alias", ["quality/../lib/transform.py", "quality/linked.py"])
def test_alias_of_application_output_does_not_establish_a_test_dependency(tmp_path, alias):
    (tmp_path / "quality").mkdir()
    (tmp_path / "lib").mkdir()
    (tmp_path / COMMAND).write_text("def transform(row): return row\n")
    if ".." not in alias:
        (tmp_path / alias).symlink_to(tmp_path / COMMAND)
    producer = replace(RECORDS, expected_outputs=[alias])
    prompt = _draft_prompt(tmp_path, ROWS, producer)
    assert "def transform(row): return row" in prompt
    assert "Direct test dependency" not in prompt
    assert ROWS.title not in _draft_prompt(tmp_path, producer, ROWS)


@pytest.mark.parametrize("mismatch", ["title", "description", "relative", "parent", "space"])
def test_ambiguous_or_manual_assignment_keeps_only_original_context(tmp_path, generate, mismatch):
    (tmp_path / "quality").mkdir()
    (tmp_path / READER).write_text("reader_version = 3\n")
    peers = [RECORDS, replace(ERRORS, dependencies=[ROWS.id])]
    options = {}
    if mismatch in {"title", "description"}:
        options.update(manual=True, task_title=ROWS.title, task_description=ROWS.description)
        options[f"task_{mismatch}"] = "A different assignment"
    else:
        [path] = ROWS.expected_outputs
        alias = {"relative": f"./{path}", "parent": "quality/x/../rows.py", "space": f"  {path} "}[mismatch]
        peers.append(task("other", "Other assignment", alias))
    _, prompt = generate(ROWS, *peers, **options)
    assert "reader_version = 3" in prompt
    assert "Direct test dependency" not in prompt and "never guess a call" not in prompt
    assert ERRORS.title not in prompt


@pytest.mark.parametrize("mixed", [True, False])
def test_each_concrete_output_must_be_classified_in_both_directions(tmp_path, mixed):
    scan = {"test_dirs": ["."], "source_dirs": ["."]}
    producer = replace(RECORDS, expected_outputs=["read_test.go"])
    owner = replace(ROWS, expected_outputs=["order_test.go"] + (["order.go"] if mixed else []))
    consumer = replace(ERRORS, dependencies=[owner.id], expected_outputs=["errors_test.go"])
    (tmp_path / "read_test.go").write_text("package records\n")
    prompt = _draft_prompt(tmp_path, owner, producer, consumer, scan=scan)
    assert "package records" in prompt
    assert (DIRECT in prompt) == (consumer.title in prompt) == (not mixed)
    assert (owner.title in _draft_prompt(tmp_path, producer, owner, scan=scan)) == (not mixed)
    assert ("read-only declaration" in _draft_prompt(tmp_path, consumer, owner, scan=scan)) == (not mixed)


@pytest.mark.parametrize("with_file", [False, True])
def test_a_node_is_not_a_dependency_file(tmp_path, with_file):
    node = "quality/index:lookup"
    producer = replace(RECORDS, expected_outputs=[node] + ([READER] if with_file else []))
    prompt = _draft_prompt(tmp_path, ROWS, producer)
    assert node not in prompt
    assert (f'no artifact shown): "{READER}"' in prompt) == with_file
    assert ("never guess a call" in prompt) == with_file
    assert (ROWS.title in _draft_prompt(tmp_path, producer, ROWS)) == with_file


@pytest.mark.parametrize("alias", ["./quality/sub/groups.py", "  quality/sub/groups.py  "])
def test_directory_expansion_matches_the_explicit_declaration_once(tmp_path, generate, alias):
    path = "quality/sub/groups.py"
    (tmp_path / path).parent.mkdir(parents=True)
    (tmp_path / path).write_text("def groups(): return []\n")
    producer = replace(RECORDS, expected_outputs=["quality/sub/", alias])
    command, prompt = generate(ROWS, producer)
    assert command == "one-shot"
    assert prompt.count("def groups(): return []") == 1
    assert "no artifact shown" not in prompt
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {path} ---" in prompt


@pytest.mark.parametrize("override", [None, "standard"])
def test_multiple_labels_preserve_the_original_quoted_blocks(tmp_path, generate, override):
    other = "quality/details.py"
    producer = replace(RECORDS, expected_outputs=[READER, other])
    (tmp_path / "quality").mkdir()
    bodies = {READER: f"# 項目\n# {DIRECT}", other: '# "Verify the actual target state"'}
    for path, body in bodies.items():
        (tmp_path / path).write_text(body + "\n")
    command, prompt = generate(ROWS, producer, ai_command=override)
    assert command == (override or "one-shot")
    assert prompt.count(DIRECT) == 3
    assert ("Write the output files to disk" in prompt) == bool(override)
    for path, body in bodies.items():
        block = f"--- BEGIN DEPENDENCY ARTIFACT {path} ---\n{body}\n--- END DEPENDENCY ARTIFACT {path} ---"
        assert f"{DIRECT}\n{block}" in prompt


def test_global_prohibitions_and_local_checks_follow_design_scope(tmp_path, generate):
    (tmp_path / DESIGN).write_text("Forbid tabs anywhere in the output. Check separators in the key only.")
    _, prompt = generate(RECORDS)
    assert "not the whole response body" in prompt
    assert "assert it verbatim and do not weaken it" in prompt
    assert "restriction on full scans applies only to checks on specific fields or items" in prompt
    assert "whole-output constraints, including prohibitions" in prompt
    assert "check the entire output" in prompt


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_owned_directory_alias_keeps_only_separate_read_only_files(tmp_path, link):
    folder = tmp_path / "quality/chunks"
    folder.mkdir(parents=True)
    shared, separate = "quality/packet.kt", "quality/sequence.kt"
    (tmp_path / shared).write_text("fun packet() = 3\n")
    (tmp_path / separate).write_text("fun sequence() = 7\n")
    member = folder / "copy.kt"
    if link == "symlink":
        member.symlink_to(tmp_path / shared)
    else:
        member.hardlink_to(tmp_path / shared)
    producer = task("decode", "Decode packets", shared, separate)
    owner = task("join", "Check reassembly", "quality/join.kt", "quality/chunks/", uses=("decode",))
    caller = task("transfer", "Check a complete transfer", "quality/transfer.kt", uses=("join",))
    prompt = _draft_prompt(tmp_path, owner, producer, caller)
    assert "- quality/chunks/\n" in prompt
    assert f"--- BEGIN DEPENDENCY ARTIFACT {shared} ---\nfun packet() = 3" in prompt
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {separate} ---" in prompt
    assert prompt.count("Direct test dependency") == 1
    assert prompt.count(caller.title) == 1


@pytest.mark.parametrize("pattern", ["quality/**/*.kt", "quality/**/packet?.kt"])
def test_recursive_declaration_includes_new_files_at_its_root(tmp_path, pattern):
    shared, separate = "quality/packet1.kt", "quality/packet1.csv"
    producer = task("decode", "Decode packets", shared, separate)
    owner = task("join", "Check reassembly", pattern, uses=("decode",))
    prompt = _draft_prompt(tmp_path, owner, producer)
    assert f"- {pattern}\n" in prompt
    assert shared not in prompt
    assert f'no artifact shown): "{separate}"' in prompt
    assert prompt.count("Direct test dependency") == 1


@pytest.mark.parametrize("other,uses_other", [
    ("lib/rotate.ex", True), ("lib/rotate.ex", False), ("misc/rotate.ex", True),
])
def test_another_approved_role_for_the_same_file_is_not_test_only(tmp_path, other, uses_other):
    shared, separate = "quality/matrix.ex", "quality/axis.ex"
    (tmp_path / shared).parent.mkdir()
    (tmp_path / shared).write_text("def matrix(), do: []\n")
    (tmp_path / separate).write_text("def axis(), do: 2\n")
    (tmp_path / other).parent.mkdir()
    (tmp_path / other).hardlink_to(tmp_path / shared)
    transform = replace(task("rotate", "Rotate data", other), source_design_doc="docs/algebra.md")
    matrix = task("matrix", "Read matrices", shared)
    axis = task("axis", "Read axes", separate)
    deps = ["matrix", "axis"] + (["rotate"] if uses_other else [])
    owner = task("turn", "Check quarter turns", "quality/turn.ex", uses=deps)
    prompt = _draft_prompt(tmp_path, owner, matrix, axis, transform)
    assert f"--- BEGIN DEPENDENCY ARTIFACT {shared} ---\ndef matrix()" in prompt
    assert (f"--- BEGIN DEPENDENCY ARTIFACT {other} ---" in prompt) == uses_other
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {separate} ---" in prompt
    assert prompt.count("Direct test dependency") == 1
    assert owner.title not in _draft_prompt(tmp_path, matrix, owner, transform)
    assert owner.title in _draft_prompt(tmp_path, axis, owner, transform)


@pytest.mark.parametrize("design,unique", [
    (f"./{DESIGN}", False), ("docs/sub/../transform.md", False), ("docs/other.md", True),
])
def test_design_aliases_do_not_disambiguate_duplicate_outputs(generate, design, unique):
    caller = replace(ERRORS, dependencies=[ROWS.id])
    duplicate = replace(ROWS, id="other", title="Check totals", source_design_doc=design)
    _, prompt = generate(ROWS, RECORDS, caller, duplicate)
    assert (caller.title in prompt) == unique
    assert (f'no artifact shown): "{READER}"' in prompt) == unique
    assert ("never guess a call" in prompt) == unique


def test_whitespace_in_approved_outputs_preserves_both_directions(generate):
    [output] = ROWS.expected_outputs
    owner = replace(ROWS, expected_outputs=[f"  {output} "])
    producer = replace(RECORDS, expected_outputs=[f" {READER}  "])
    caller = replace(ERRORS, dependencies=[owner.id])
    _, prompt = generate(owner, producer, caller, outputs=[output])
    assert prompt.count(caller.title) == 1
    assert f'no artifact shown): "{READER}"' in prompt
    assert f"MUST produce every one:\n- {output}\n" in prompt


@pytest.mark.parametrize("via_step", [False, True])
@pytest.mark.parametrize("alias", ["same", "hardlink"])
def test_artifact_already_shown_elsewhere_is_not_reported_missing(tmp_path, monkeypatch, via_step, alias):
    shown, missing = "quality/measure.sql", "quality/empty.sql"
    (tmp_path / shown).parent.mkdir()
    (tmp_path / shown).write_text("SELECT units FROM readings;\n")
    if alias == "hardlink":
        (tmp_path / "quality/units.sql").hardlink_to(tmp_path / shown)
    path = "quality/gap/../" + ("units.sql" if alias == "hardlink" else "measure.sql")
    producer = task("units", "Read units", path, missing)
    owner = task("bounds", "Check ranges", "quality/bounds.sql", uses=("units",))
    write_derived_task_cache(
        tmp_path / ".codd/derived_tasks/plan.yaml",
        DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [producer, owner]),
    )
    config = {"scan": {"test_dirs": ["quality"]}, "project": {"type": "library"}}
    monkeypatch.setattr(implementer.generator_module, "load_project_config", lambda root: config)
    spec = implementer.ImplementSpec(
        DESIGN, ["quality"] if via_step else ["quality", shown], expected_outputs=owner.expected_outputs,
        task_title=owner.title, task_description=owner.description,
    )
    steps = None
    if via_step:
        step = ImplStep("inspect", "test", "Inspect units.", DESIGN, expected_outputs=[shown], approved=True)
        write_impl_step_cache(
            impl_step_cache_path(DESIGN, {"project_root": tmp_path}),
            ImplStepCacheRecord("stub", "key", DESIGN, "doc", "template", "now", [DESIGN], [step]),
        )
        steps = implementer._implementation_steps_context(
            config=config, spec=spec, dependency_documents=[], project_root=tmp_path, derive=False,
        )
    prompt = implementer._build_implementation_prompt(
        project_root=tmp_path, config=config, spec=spec, impl_steps_context=steps,
        design_context=implementer.DesignContext(DESIGN, tmp_path / DESIGN, "Check units independently."),
        dependency_documents=[], conventions=[], coding_principles=None,
    )
    assert ("=== EXISTING FILE: " if via_step else "--- BEGIN EXISTING FILE ") + shown in prompt
    assert prompt.count("SELECT units FROM readings;") == 1
    assert f'no artifact shown): "{missing}"' in prompt
    assert f'no artifact shown): "{path}"' not in prompt
    assert prompt.count("Direct test dependency") == 1


def test_draft_reuses_the_artifact_plan_and_keeps_titles_in_the_assignment(tmp_path, monkeypatch):
    from codd.llm import plan_deriver

    caller = replace(ERRORS, dependencies=[ROWS.id])
    write_derived_task_cache(
        tmp_path / ".codd/derived_tasks/plan.yaml",
        DerivedTaskCacheRecord("stub", "key", "doc", "template", "now", [DESIGN], [RECORDS, ROWS, caller]),
    )
    (tmp_path / READER).parent.mkdir()
    (tmp_path / READER).write_text("def read(): return 3\n")
    reads = []
    read_plan = plan_deriver.iter_derived_task_records

    def observe(root, *args, **kwargs):
        reads.append(root)
        return read_plan(root, *args, **kwargs)

    monkeypatch.setattr(plan_deriver, "iter_derived_task_records", observe)
    spec = implementer.ImplementSpec(
        DESIGN, ["quality"], expected_outputs=ROWS.expected_outputs,
        task_title=ROWS.title, task_description=ROWS.description,
    )
    edits = []
    original = implementer._build_implementation_prompt(
        project_root=tmp_path, config={"scan": {"test_dirs": ["quality"]}}, spec=spec,
        design_context=implementer.DesignContext(DESIGN, tmp_path / DESIGN, "Check each row."),
        dependency_documents=[], conventions=[], coding_principles=None, draft_edits=edits,
    )
    assert reads == [tmp_path]
    assert caller.title not in original and DIRECT not in original and "never guess a call" not in original
    assert "def read(): return 3" in original
    prompt = implementer._apply_prompt_edits(original, edits)
    assignment, rest = prompt.split("Mandatory instructions:", 1)
    assert caller.title in assignment and "never guess a call" in assignment
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {READER} ---" in rest


@pytest.mark.parametrize("link", ["symlink", "hardlink", "unapproved"])
def test_conflicting_alias_does_not_hide_another_output_from_the_same_task(tmp_path, generate, link):
    other = "quality/offset.py"
    (tmp_path / "quality").mkdir()
    (tmp_path / "lib").mkdir()
    (tmp_path / COMMAND).write_text("def advance(): return 1\n")
    if link == "symlink":
        (tmp_path / READER).symlink_to(tmp_path / COMMAND)
    else:
        (tmp_path / READER).hardlink_to(tmp_path / COMMAND)
    (tmp_path / other).write_text("def advance(): return 1\n")
    records = replace(RECORDS, expected_outputs=[READER, other])
    _, prompt = generate(ROWS, records, replace(BODY, approved=link != "unapproved"))
    assert prompt.count("def advance(): return 1") == 2
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {other} ---" in prompt
    assert (f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {READER} ---" in prompt) == (link == "unapproved")
    assert "no artifact shown" not in prompt


@pytest.mark.parametrize("link", ["symlink", "hardlink"])
def test_nested_alias_needs_no_recursive_search_or_extra_file_content(tmp_path, monkeypatch, link):
    from codd import path_safety

    folder = tmp_path / "quality/tiles/level"
    folder.mkdir(parents=True)
    data, future = "quality/color.lua", "quality/palette.lua"
    (tmp_path / data).write_text("return 5\n")
    (folder / "private.lua").write_text("unrequested tile data\n")
    alias = folder / "index.lua"
    if link == "symlink":
        alias.symlink_to(tmp_path / data)
    else:
        alias.hardlink_to(tmp_path / data)
    producer = task("colors", "Read colors", data, future)
    owner = task("tiles", "Check tiles", "quality/tiles/", "quality/map.lua", uses=("colors",))
    caller = task("image", "Check the final mosaic", "quality/image.lua", uses=("tiles",))
    expand = path_safety.iter_project_glob

    def observe(root, pattern, **kwargs):
        assert "**" not in pattern
        return expand(root, pattern, **kwargs)

    monkeypatch.setattr(path_safety, "iter_project_glob", observe)
    prompt = _draft_prompt(tmp_path, owner, producer, caller)
    assert "unrequested tile data" not in prompt and prompt.count("return 5") == 1
    assert DIRECT not in prompt
    assert f'no artifact shown): "{future}"' in prompt
    assert caller.title in prompt

    # Naming the inner folder makes its members distinguishable without a walk.
    inner = replace(owner, expected_outputs=[*owner.expected_outputs, "quality/tiles/level/"])
    (tmp_path / future).write_text("return 8\n")
    prompt = _draft_prompt(tmp_path, inner, producer, caller)
    assert prompt.count("Direct test dependency") == 1
    assert f"{DIRECT}\n--- BEGIN DEPENDENCY ARTIFACT {future} ---" in prompt
    assert "unrequested tile data" not in prompt and caller.title in prompt
