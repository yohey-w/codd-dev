"""Per-task command selection for the shared implement generation path."""

import hashlib
import json
import os
import shlex
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest
import yaml
from click.testing import CliRunner

from codd import implementer
from codd.ai_usage import summarize_usage
from codd.cli import CoddCLIError, main
from codd.greenfield.pipeline import GreenfieldPipeline, ImplementTaskRef
from codd.implementer import Implementer, ImplementSpec
from codd.llm.impl_step_deriver import impl_step_cache_path, read_impl_step_cache
from codd.llm.plan_deriver import DerivedTask, DerivedTaskCacheRecord, write_derived_task_cache


DESIGN = "docs/design.md"
OUTPUT = "src/unit.py"
SUCCESS = f"=== FILE: {OUTPUT} ===\nvalue = 2\n"


class Project:
    def __init__(self, root):
        self.root = root
        agent = self.put("agent.stub", """
import json
import sys
from pathlib import Path

role = sys.argv[1]
calls = Path('calls.jsonl')
prior = [json.loads(line)[0] for line in calls.read_text().splitlines()] if calls.exists() else []
with calls.open('a') as stream:
    stream.write(json.dumps([role, sys.stdin.read()]) + '\\n')
response = json.loads(Path('responses.json').read_text())[role][prior.count(role)]
if isinstance(response, int):
    sys.exit(response)
if isinstance(response, dict):
    print(response['stderr'], file=sys.stderr)
    sys.exit(2)
print(response, end='')
""")
        self.command = shlex.join([sys.executable, str(agent)])
        self.config = {
            "project": {"name": "fixture", "language": "python", "frameworks": []},
            "ai_command": f"{self.command} default",
            "ai_commands": {"implement": f"{self.command} normal"},
            "ai": {"usage_log": "usage.jsonl"},
            "implement": {
                "default_output_paths": {DESIGN: [OUTPUT]},
                "existing_output_files_prompt_limit": 32,
                "no_usable_file_retries": 0,
            },
        }
        self.put(DESIGN, "---\ncodd:\n  node_id: design:fixture\n  type: design\n---\nBuild the unit.\n")

    def put(self, path, content):
        destination = self.root / path
        destination.parent.mkdir(parents=True, exist_ok=True)
        destination.write_text(content, encoding="utf-8")
        return destination

    def configure(self, *, one_shot=True, **responses):
        if one_shot:
            self.config["ai_commands"]["implement_one_shot"] = f"{self.command} one-shot"
        self.put("codd/codd.yaml", yaml.safe_dump(self.config))
        self.put("responses.json", json.dumps(responses))

    def plan(self, *entries):
        tasks = [
            DerivedTask.from_dict({"id": task_id, "title": task_id, "description": "Task.",
                                   "source_design_doc": design, "v_model_layer": "detailed",
                                   "expected_outputs": outputs, "dependencies": dependencies,
                                   "approved": True})
            for task_id, design, outputs, dependencies in entries
        ]
        write_derived_task_cache(
            self.root / ".codd/derived_tasks/plan.yaml",
            DerivedTaskCacheRecord("stub", "key", "sha", "tmpl", "now", [DESIGN], tasks),
        )

    def run(self, *, output=OUTPUT, expected=(), feedback=None, derive=False):
        spec = ImplementSpec(DESIGN, [output], expected_outputs=list(expected))
        return Implementer(self.root, use_derived_steps=derive, sleep=lambda _: None).run_implement(
            spec, feedback=feedback,
        )

    def records(self, filename):
        path = self.root / filename
        return [json.loads(line) for line in path.read_text().splitlines()] if path.exists() else []

    @property
    def calls(self):
        return self.records("calls.jsonl")

    @property
    def routing_events(self):
        return [row for row in self.records("usage.jsonl") if row.get("event") == "implement_routing"]

    @property
    def routing(self):
        return [
            (row["route"], row["reason"], row["fallback"])
            for row in self.routing_events
        ]


@pytest.fixture
def project(tmp_path, monkeypatch):
    monkeypatch.delenv("CODD_AI_USAGE_LOG", raising=False)
    return Project(tmp_path)


def test_unset_command_matches_pre_routing_prompts_and_writes(project, capsys):
    project.config["implement"]["no_usable_file_retries"] = 1
    project.configure(one_shot=False, normal=["no files", SUCCESS])
    result = project.run(feedback="Repair the unit.")
    assert [role for role, _ in project.calls] == ["normal", "normal"]
    # Captured by running this fixture against the unmodified implementation.
    assert [hashlib.sha256(prompt.encode()).hexdigest() for _, prompt in project.calls] == [
        "70838057a1f7424f9c257d4124e2c7549a4c3454af75a4904584be59e4dc7c6d",
        "49146eb6571875a02988b37b341193e2d75fe34c95a389fa24b15b5650b6f9f1",
    ]
    assert result.generated_files == [project.root / OUTPUT]
    assert hashlib.sha256(result.generated_files[0].read_bytes()).hexdigest() == (
        "1dea35e88ed46fdf4846464e854f88b43642d3b8b30143fb743ae73401405525"
    )
    assert project.routing == []
    assert capsys.readouterr().err == (
        "[codd] implement produced no usable files (no-usable retry 1/1): "
        "AI command returned output with no '=== FILE: ... ===' marker and no complete code fence to fall back to "
        "(8 unstructured chars); treating the response as unparseable rather than guessing it is one fil\n"
    )


@pytest.mark.parametrize("explicit", [False, True], ids=["eligible", "override"])
def test_implement_run_chooses_command(project, explicit):
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS], "override": [SUCCESS]})
    args = ["implement", "run", "--task", DESIGN, "--path", str(project.root),
            "--use-derived-steps", "false", "--no-coverage-gate"]
    role = "override" if explicit else "one-shot"
    if explicit:
        args.extend(["--ai-cmd", f"{project.command} override"])
    result = CliRunner().invoke(main, args, catch_exceptions=False)
    assert result.exit_code == 0, result.output
    assert [called for called, _ in project.calls] == [role]
    routing = ("standard", "explicit_override", False) if explicit else ("one_shot", "complete_context", False)
    assert project.routing == [routing]
    assert f"implement route={routing[0]} reason={routing[1]}" in result.stderr


@pytest.mark.parametrize("size", [16, 80], ids=["full", "partial"])
def test_existing_output_uses_prompt_coverage(project, size, capsys):
    project.put(OUTPUT, "#" + "x" * size + "\n")
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    if size > 32:
        with pytest.raises(CoddCLIError, match="PARTIAL"):
            project.run()
        assert [role for role, _ in project.calls] == ["normal"]
        assert project.routing == [("standard", "incomplete_existing_output", False)]
        assert "reason=incomplete_existing_output" in capsys.readouterr().err
        assert (project.root / OUTPUT).read_text() == "#" + "x" * size + "\n"
    else:
        project.run(feedback="Keep the context visible in the repair.")
        assert [role for role, _ in project.calls] == ["one-shot"]
        assert "Keep the context visible in the repair." in project.calls[0][1]


@pytest.mark.parametrize("initial, prompt_hash", [
    (None, "1654dae6522068eb8f6a5e4b916b04d85205c84c482da209348fb69d49496385"),
    ("prior_value = 1\n", "9335371c4b47026270527b9bbdb235604139f74252b524a94fcb165d6477e605"),
], ids=["new", "existing-full"])
def test_one_shot_preserves_main_prompt_and_output(project, initial, prompt_hash):
    if initial is not None:
        project.put(OUTPUT, initial)
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    result = project.run()

    [(role, prompt)] = project.calls
    assert role == "one-shot"
    if initial is not None:
        assert initial in prompt
    # Captured from main at d943740 before adding the response guard.
    assert hashlib.sha256(prompt.encode()).hexdigest() == prompt_hash
    assert result.generated_files == [project.root / OUTPUT]
    assert result.generated_files[0].read_bytes() == (
        b"# @generated-by: codd implement\n"
        b"# @generated-from: docs/design.md (design:fixture)\n"
        b"# @design-node: docs/design.md\n"
        b"# @output-paths: src/unit.py\n\n"
        b"value = 2\n"
    )
    assert project.routing == [("one_shot", "complete_context", False)]


@pytest.mark.parametrize("batched", [False, True], ids=["single", "batch"])
def test_unseen_existing_destination_discards_one_shot_response(project, capsys, batched):
    original = "def persist_record():\n    return 'saved'\n"
    storage = project.put("src/storage.py", original)
    declaration = "Add shared date helpers in src/storage.py"
    project.plan(("date_helpers", DESIGN, [declaration], []))
    response = "=== FILE: storage.py ===\ndef parse_date():\n    return 'parsed'\n"
    if batched:
        # The new destination precedes the unseen existing one in the response.
        response = "=== FILE: src/extra.py ===\nextra = True\n" + response
    project.config["implement"]["no_usable_file_retries"] = 1
    project.configure(normal=[SUCCESS], **{"one-shot": [response]})

    result = project.run(output="src", expected=[declaration])

    assert project.calls[0][0] == "one-shot"
    assert declaration in project.calls[0][1]
    assert original not in project.calls[0][1]
    assert storage.read_text() == original
    assert not (project.root / "src/extra.py").exists()
    assert result.generated_files == [project.root / OUTPUT]
    assert result.generated_files[0].read_text().endswith("\nvalue = 2\n")
    assert [role for role, _ in project.calls] == ["one-shot", "normal"]
    assert project.routing == [
        ("one_shot", "complete_context", False),
        ("standard", "unseen_existing_output", True),
    ]
    stderr = capsys.readouterr().err
    assert "route=standard reason=unseen_existing_output fallback=true" in stderr
    assert project.routing_events[-1]["detail"] in stderr


def test_one_shot_accepts_full_existing_content_inline(project):
    original = "legacy_value = 1"
    storage = project.put("src/storage.py", original)
    design = (project.root / DESIGN).read_text()
    project.put(DESIGN, design + f"The current constant is `{original}`.\n")
    response = SUCCESS + "=== FILE: src/storage.py ===\nlegacy_value = 2\n"
    project.configure(normal=[response], **{"one-shot": [response]})

    result = project.run(output="src", expected=[OUTPUT])

    assert [role for role, _ in project.calls] == ["one-shot"]
    [(_, prompt)] = project.calls
    assert original in prompt
    assert f"\n{original}" not in prompt
    assert result.generated_files == [project.root / OUTPUT, storage]
    assert storage.read_text().endswith("\nlegacy_value = 2\n")


@pytest.mark.parametrize("original, design_text", [
    ("pass\n", "Keep all checks passing.\n"),
    ("pass \n", "An example directive appears below.\npass\n"),
], ids=["word-fragment", "trimmed-line-outside-file-block"])
def test_unseen_short_file_is_not_matched_to_design_prose(project, original, design_text):
    helper = project.put("src/helper.py", original)
    design = (project.root / DESIGN).read_text()
    project.put(DESIGN, design + design_text)
    response = "=== FILE: src/helper.py ===\nreplacement = True\n"
    project.configure(normal=[SUCCESS], **{"one-shot": [response]})

    result = project.run(output="src", expected=[OUTPUT])

    assert project.calls[0][0] == "one-shot"
    assert design_text.rstrip() in project.calls[0][1]
    assert original not in project.calls[0][1]
    assert helper.read_text() == original
    assert result.generated_files == [project.root / OUTPUT]
    assert project.routing[-1] == ("standard", "unseen_existing_output", True)


def test_one_shot_accepts_full_existing_file_block_with_trimmed_whitespace(project):
    original = "prior_value = 1  \n\n"
    project.put(OUTPUT, original)
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    result = project.run()

    [(role, prompt)] = project.calls
    assert role == "one-shot"
    assert original not in prompt
    assert f"--- BEGIN EXISTING FILE {OUTPUT} ---\nprior_value = 1\n--- END EXISTING FILE {OUTPUT} ---" in prompt
    assert result.generated_files == [project.root / OUTPUT]
    assert result.generated_files[0].read_text().endswith("\nvalue = 2\n")


@pytest.mark.parametrize("expected, role", [((), "normal"), ((OUTPUT,), "one-shot")])
def test_directory_scope_requires_concrete_deliverable(project, expected, role):
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(output="src", expected=expected)
    assert [called for called, _ in project.calls] == [role]
    if not expected:
        assert project.routing == [("standard", "non_concrete_output", False)]


@pytest.mark.parametrize("producer_body, producer_in_plan, role", [
    ("value = 1\n", True, "one-shot"), ("#" + "x" * 20_001, True, "normal"),
    (b"\xff", True, "normal"), (None, True, "normal"), (None, False, "normal"),
], ids=["full", "degraded", "unreadable", "missing", "unresolved-task"])
def test_dependency_artifact_coverage_routes_task(project, producer_body, producer_in_plan, role):
    producer = "src/producer.py"
    if isinstance(producer_body, bytes):
        project.put(producer, "").write_bytes(producer_body)
    elif producer_body is not None:
        project.put(producer, producer_body)
    task_entries = [("consume", DESIGN, [OUTPUT], ["produce"])]
    if producer_in_plan:
        task_entries.insert(0, ("produce", "docs/producer.md", [producer], []))
    project.plan(*task_entries)
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(expected=[OUTPUT])
    assert [called for called, _ in project.calls] == [role]
    if role == "normal":
        assert project.routing == [("standard", "incomplete_dependency_artifact", False)]


def test_directory_dependency_artifacts_are_rendered_in_full(project):
    artifacts = {
        "src/producer/z-last.py": "value_z = 3\n# End of module\n",
        "src/producer/middle.txt": "First line\nSecond line\n",
        "src/producer/a/nested": "An extensionless artifact\n",
        "src/producer/.settings": "An explicitly owned dotfile\n",
        "src/producer/local-link.txt": "Content from an in-project file\n",
    }
    for path, content in artifacts.items():
        if path.endswith("local-link.txt"):
            target = project.put("src/link-target.txt", content)
            (project.root / path).symlink_to(target)
        else:
            project.put(path, content)
    project.put("src/producer/__pycache__/bytecode", "").write_bytes(b"\xff")
    project.put("src/producer/.cache-local/cached.txt", "").write_bytes(b"\xff")
    project.put("src/producer/ignored.txt", "").write_bytes(b"\xff")
    cached = project.put("src/vendor/cached.txt", "Cache is not a deliverable.\n")
    (project.root / "src/producer/cache-file-alias.txt").symlink_to(cached)
    (project.root / "src/producer/cache-dir-alias").symlink_to(cached.parent, target_is_directory=True)
    project.config["scan"] = {"exclude": ["ignored.txt"]}
    project.plan(
        ("produce", "docs/producer.md", ["src/producer/"], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(role, prompt)] = project.calls
    blocks = [
        f"--- BEGIN DEPENDENCY ARTIFACT {path} ---\n{content.rstrip()}\n--- END DEPENDENCY ARTIFACT {path} ---"
        for path, content in sorted(artifacts.items())
    ]
    assert "\n\n".join(blocks) in prompt
    for excluded in ("__pycache__", ".cache-local", "ignored.txt", "cache-file-alias", "cache-dir-alias"):
        assert excluded not in prompt
    assert role == "one-shot"
    assert project.routing == [("one_shot", "complete_context", False)]


@pytest.mark.parametrize("declaration", ["direct", "symlink-parent", "parent-traversal"])
def test_directory_dependency_with_only_another_tasks_output_uses_standard(project, declaration):
    directory = "src/shared"
    foreign_file = f"{directory}/other.txt"
    foreign_content = "Separate task output.\n"
    project.put(foreign_file, foreign_content)
    declared_file = foreign_file
    if declaration == "symlink-parent":
        (project.root / "src/alias").symlink_to("shared", target_is_directory=True)
        declared_file = "src/alias/other.txt"
    elif declaration == "parent-traversal":
        (project.root / "src/extra").mkdir()
        declared_file = f"src/extra/../{Path(foreign_file).relative_to('src')}"
    project.plan(
        ("directory_producer", "docs/directory.md", [f"{directory}/"], []),
        ("file_producer", "docs/file.md", [declared_file], []),
        ("consume", DESIGN, [OUTPUT], ["directory_producer"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(role, prompt)] = project.calls
    foreign_artifact = f"BEGIN DEPENDENCY ARTIFACT {foreign_file} ---"
    assert (role, project.routing) == ("normal", [("standard", "incomplete_dependency_artifact", False)]), (
        f"Other task output was rendered as an artifact: {foreign_artifact in prompt}"
    )
    assert foreign_file not in prompt
    assert foreign_content not in prompt


@pytest.mark.parametrize("directory_populated, file_is_dependency", [
    (True, False), (True, True), (False, True),
], ids=["mixed-ownership", "both-dependencies", "missing-directory-artifact"])
def test_directory_dependency_preserves_direct_file_dependencies(project, directory_populated, file_is_dependency):
    directory = "src/shared"
    directory_file = f"{directory}/directory.txt"
    foreign_file = f"./{directory}/other"
    foreign_content = "Separate task output.\n"
    project.put(foreign_file, foreign_content)
    if directory_populated:
        project.put(directory_file, "Directory task output.\n")
    dependencies = ["directory_producer"]
    if file_is_dependency:
        dependencies.append("file_producer")
    project.plan(
        ("directory_producer", "docs/directory.md", [directory], []),
        ("file_producer", "docs/file.md", [foreign_file], []),
        ("consume", DESIGN, [OUTPUT], dependencies),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(role, prompt)] = project.calls
    directory_artifact = f"BEGIN DEPENDENCY ARTIFACT {directory_file} ---\nDirectory task output."
    foreign_artifact = f"BEGIN DEPENDENCY ARTIFACT {foreign_file} ---\n{foreign_content}"
    assert (directory_artifact in prompt) == directory_populated
    assert (foreign_artifact in prompt) == file_is_dependency
    assert prompt.count(foreign_content) == int(file_is_dependency)
    if directory_populated:
        assert role == "one-shot"
        assert project.routing == [("one_shot", "complete_context", False)]
    else:
        assert role == "normal"
        assert project.routing == [("standard", "incomplete_dependency_artifact", False)]


@pytest.mark.parametrize("problem", [
    "empty", "missing", "unreadable", "walk-error", "dangling", "inside-dir-link", "outside-file",
    "outside-dir", "outside-output", "replaced-with-file", "excluded-root-alias", "shared-output-scope",
])
def test_incomplete_directory_dependency_artifacts_use_standard(project, tmp_path_factory, monkeypatch, problem):
    producer = "src" if problem == "shared-output-scope" else "src/producer"
    directory = project.root / producer
    if problem == "empty":
        directory.mkdir(parents=True)
    elif problem not in {"missing", "outside-output", "replaced-with-file", "excluded-root-alias",
                         "shared-output-scope"}:
        project.put(f"{producer}/readable.txt", "Retain readable content.\n")
    if problem == "unreadable":
        project.put(f"{producer}/unreadable.txt", "").write_bytes(b"\xff")
    elif problem == "walk-error":
        blocked = project.put(f"{producer}/blocked/artifact.txt", "Unreadable subtree.\n").parent
        scandir = os.scandir

        def fail_in_blocked_directory(path):
            if isinstance(path, (str, Path)) and Path(path) == blocked:
                raise PermissionError("Cannot scan directory")
            return scandir(path)

        monkeypatch.setattr(os, "scandir", fail_in_blocked_directory)
    elif problem == "dangling":
        (directory / "dangling").symlink_to("absent.txt")
    elif problem == "inside-dir-link":
        (directory / "self").symlink_to(directory, target_is_directory=True)
    elif problem == "replaced-with-file":
        project.put(producer, "The declared directory is absent.\n")
        producer += "/"
    elif problem == "excluded-root-alias":
        target = project.put("src/.cache/secret.txt", "Excluded output through an alias.\n").parent
        directory.symlink_to(target, target_is_directory=True)
    elif problem.startswith("outside"):
        outside = tmp_path_factory.mktemp("outside-project")
        outside_file = outside / "artifact.txt"
        outside_file.write_text("Out-of-project content.\n", encoding="utf-8")
        if problem == "outside-output":
            directory.parent.mkdir(exist_ok=True)
            directory.symlink_to(outside, target_is_directory=True)
        elif problem == "outside-dir":
            (directory / "external").symlink_to(outside, target_is_directory=True)
        else:
            (directory / "external.txt").symlink_to(outside_file)
    project.plan(
        ("produce", "docs/producer.md", [producer], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(output="src" if problem == "shared-output-scope" else OUTPUT, expected=[OUTPUT])

    [(role, prompt)] = project.calls
    assert role == "normal"
    assert project.routing == [("standard", "incomplete_dependency_artifact", False)]
    assert "Out-of-project content." not in prompt
    assert "The declared directory is absent." not in prompt
    assert "Excluded output through an alias." not in prompt
    if (directory / "readable.txt").is_file():
        assert f"BEGIN DEPENDENCY ARTIFACT {producer}/readable.txt ---\nRetain readable content." in prompt


def test_directory_dependency_artifacts_share_budget_with_overlapping_outputs(project):
    producer = "src/producer"
    artifact = f"{producer}/nested/artifact.txt"
    # Any duplicate at Tier 1 would push both copies over the full-content budget.
    project.put(artifact, "x" * implementer.DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT)
    project.put("src/distant/artifact.txt", "Distant directory content.\n")
    project.plan(
        ("distant", "docs/distant.md", [artifact, "src/distant"], []),
        ("produce", "docs/producer.md", [producer, f"./{artifact}", f"{producer}/nested"], ["distant"]),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(role, prompt)] = project.calls
    assert role == "one-shot"
    assert project.routing == [("one_shot", "complete_context", False)]
    assert prompt.count(f"BEGIN DEPENDENCY ARTIFACT {artifact} ---") == 1
    assert prompt.count(artifact) == 2  # BEGIN and END markers for the same block.
    assert "Distant directory content." not in prompt


@pytest.mark.parametrize("overflow", [False, True], ids=["exact-limit", "overflow"])
def test_directory_dependency_artifacts_use_existing_budget(project, overflow):
    producer = "src/producer"
    limit = implementer.DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT
    artifacts = {f"{producer}/a.txt": "a" * (limit - 1), f"{producer}/b.txt": "é" * (1 + overflow)}
    for path, content in artifacts.items():
        project.put(path, content)
    project.plan(
        ("produce", "docs/producer.md", [producer], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(role, prompt)] = project.calls
    if overflow:
        assert role == "normal"
        assert project.routing == [("standard", "incomplete_dependency_artifact", False)]
        for path, content in artifacts.items():
            assert f"DEPENDENCY ARTIFACT {path} (distance-1 producer — path only" in prompt
            assert f"BEGIN DEPENDENCY ARTIFACT {path}" not in prompt
            assert content not in prompt
    else:
        assert role == "one-shot"
        assert project.routing == [("one_shot", "complete_context", False)]
        for path, content in artifacts.items():
            assert f"BEGIN DEPENDENCY ARTIFACT {path} ---\n{content}\n" in prompt


@pytest.mark.parametrize("producer_body, role, route, reason, digest", [
    ("value = 1\n", "one-shot", "one_shot", "complete_context",
     "f6ef1c41ef55f27bdfaef7284c81eb097884bf3bef6d752e75ed29ec6166266f"),
    (None, "normal", "standard", "incomplete_dependency_artifact",
     "5d650ace1459a51132c59b4d4627caeb322642a0d0b28290dfbdd5c159e223fc"),
], ids=["full", "missing"])
def test_file_only_dependency_artifact_prompt_matches_baseline(project, producer_body, role, route, reason, digest):
    producer = "src/producer.py"
    if producer_body is not None:
        project.put(producer, producer_body)
    project.plan(
        ("produce", "docs/producer.md", [producer], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(called, prompt)] = project.calls
    assert called == role
    assert project.routing == [(route, reason, False)]
    # The full-context prompt still matches d943740. The missing-artifact case
    # selects the standard route with disk delivery and a FILE-block fallback.
    assert hashlib.sha256(prompt.encode()).hexdigest() == digest


@pytest.mark.parametrize("limit, role, routing", [
    (None, "normal", ("standard", "incomplete_dependency_artifact", False)),
    (20_999, "normal", ("standard", "incomplete_dependency_artifact", False)),
    (21_000, "one-shot", ("one_shot", "complete_context", False)),
], ids=["unset", "one-character-over", "exact-limit"])
def test_dependency_artifact_prompt_limit_routes_by_total_characters(project, limit, role, routing):
    # Each producer fits the default alone; together they need 21,000 characters.
    producers = ["src/producer_a.py", "src/producer_b.py"]
    body = "#" + "界" * 10_498 + "\n"
    for path in producers:
        project.put(path, body)
    project.plan(
        ("produce", "docs/producer.md", producers, []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    if limit is not None:
        project.config["implement"]["dependency_artifact_files_prompt_limit"] = limit
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(called, prompt)] = project.calls
    assert called == role
    assert project.routing == [routing]
    for path in producers:
        assert (f"--- BEGIN DEPENDENCY ARTIFACT {path} ---\n{body}" in prompt) == (role == "one-shot")


@pytest.mark.parametrize("limit, size, role", [
    (None, 21_000, "normal"),
    ("21000", 21_000, "normal"),
    (21_000.5, 21_000, "normal"),
    (True, 32, "one-shot"),
    (False, 32, "one-shot"),
    (0, 32, "one-shot"),
    (-1, 32, "one-shot"),
    ([], 32, "one-shot"),
    ({}, 32, "one-shot"),
], ids=["null", "numeric-string", "float", "true", "false", "zero", "negative", "list", "mapping"])
def test_dependency_artifact_prompt_limit_invalid_values_use_default(project, limit, size, role):
    producer = "src/producer.py"
    project.put(producer, "#" + "x" * (size - 2) + "\n")
    project.plan(
        ("produce", "docs/producer.md", [producer], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.config["implement"]["dependency_artifact_files_prompt_limit"] = limit
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    assert [called for called, _ in project.calls] == [role]


def test_new_source_and_test_route_with_full_near_and_incomplete_distant_artifacts(project, capsys):
    output_test = "tests/test_unit.py"
    shared_design = "docs/shared.md"
    project.put(shared_design, "---\ncodd:\n  node_id: design:shared\n  type: design\n---\nShared design.\n")
    near_a, near_b = "src/near_a.py", "src/near_b.py"
    far_full, far, future = "src/far_full.py", "src/far.ts", "src/future.py"
    project.put(near_a, "value_a = 1\n")
    project.put(near_b, "value_b = 2\n")
    project.put(far_full, "value_remote = 3\n")
    project.put(far, "export const remote = 3;\n// " + "x" * implementer.DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT)
    project.plan(
        ("far_full", "docs/far_full.md", [far_full], []),
        ("far", "docs/far.md", [far], []),
        ("near_a", "docs/near_a.md", [near_a], ["far_full", "far"]),
        ("near_b", "docs/near_b.md", [near_b], []),
        ("later", shared_design, [future, OUTPUT], []),
        ("consume", DESIGN, [OUTPUT, output_test], ["near_a", "near_b"]),
    )
    response = SUCCESS + f"=== FILE: {output_test} ===\ndef test_unit():\n    assert True\n"
    project.configure(normal=[response], **{"one-shot": [response]})
    spec = ImplementSpec(DESIGN, [OUTPUT, output_test], [shared_design], [OUTPUT, output_test])
    assert not any((project.root / path).exists() for path in (OUTPUT, output_test, future))
    result = Implementer(project.root, use_derived_steps=False).run_implement(spec)
    [(role, prompt)] = project.calls
    assert f"--- BEGIN DEPENDENCY ARTIFACT {near_a} ---\nvalue_a = 1\n" in prompt
    assert f"--- BEGIN DEPENDENCY ARTIFACT {near_b} ---\nvalue_b = 2\n" in prompt
    assert f"--- BEGIN DEPENDENCY ARTIFACT {far_full} ---\nvalue_remote = 3\n" in prompt
    assert f"DEPENDENCY ARTIFACT {far} (public surface only" in prompt
    assert "Exported symbols: remote" in prompt
    assert f"BEGIN DEPENDENCY ARTIFACT {far}" not in prompt
    assert set(result.generated_files) == {project.root / OUTPUT, project.root / output_test}
    assert role == "one-shot"
    assert project.routing == [("one_shot", "complete_context", False)]
    [event] = project.routing_events
    assert event.keys() == {
        "timestamp", "stage", "event", "route", "reason", "detail", "fallback", "design_node", "outputs",
        "incomplete_distant_artifacts",
    }
    assert event["outputs"] == [OUTPUT, output_test]
    assert event["incomplete_distant_artifacts"] == 2
    assert "incomplete_distant_artifacts=2" in capsys.readouterr().err


def test_declared_output_in_immediate_producer_is_not_a_missing_dependency(project):
    producer = "src/producer.py"
    project.put(producer, "value = 1\n")
    project.plan(
        ("produce", "docs/producer.md", [producer, f"./{OUTPUT}"], []),
        ("consume", DESIGN, [OUTPUT], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(expected=[OUTPUT])
    [(role, prompt)] = project.calls
    assert f"BEGIN DEPENDENCY ARTIFACT {producer}" in prompt
    assert role == "one-shot"
    assert project.routing_events[0]["incomplete_distant_artifacts"] == 0


@pytest.mark.parametrize("expected", [(OUTPUT,), ()], ids=["derived", "direct"])
def test_plan_without_matching_task_uses_standard(project, expected):
    producer = "src/producer.py"
    project.put(producer, "value = 1\n")
    project.plan(
        ("produce", "docs/producer.md", [producer], []),
        ("other", DESIGN, ["src/other.py"], ["produce"]),
    )
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(expected=expected)
    assert [role for role, _ in project.calls] == ["normal"]
    assert project.routing == [("standard", "unmatched_plan_task", False)]


def test_signature_only_observed_import_uses_standard_without_plan(project):
    project.config["implement"]["existing_output_files_prompt_limit"] = 1000
    consumer, producer = "src/unit.ts", "src/producer.ts"
    project.put(consumer, 'import { produce } from "./producer";\nexport const value = produce();\n')
    project.put(producer, "export function produce(): number { return 1; }\n// "
                + "x" * implementer.DEPENDENCY_ARTIFACT_FILES_PROMPT_LIMIT)
    response = f"=== FILE: {consumer} ===\nexport const value = 1;\n"
    project.configure(normal=[response], **{"one-shot": [response]})
    project.run(output=consumer, expected=[consumer])
    [(role, prompt)] = project.calls
    assert f"DEPENDENCY ARTIFACT {producer} (distance-1 producer — signature surface" in prompt
    assert role == "normal"
    assert project.routing == [("standard", "incomplete_dependency_artifact", False)]


@pytest.mark.parametrize("regular_succeeds", [True, False])
def test_exhausted_no_usable_output_falls_back_once(project, capsys, regular_succeeds):
    project.config["implement"]["no_usable_file_retries"] = 1
    rejected = "=== FILE: ../outside.py ===\nvalue = 1\n"
    normal = [SUCCESS] if regular_succeeds else [rejected, rejected]
    project.configure(normal=normal, **{"one-shot": ["no files", "still no files"]})
    if regular_succeeds:
        assert project.run(feedback="Caller feedback.").generated_files == [project.root / OUTPUT]
    else:
        with pytest.raises(CoddCLIError, match=r"outside\.py") as error:
            project.run(feedback="Caller feedback.")
        assert "unstructured chars" not in str(error.value)
        assert not (project.root / OUTPUT).exists()
    assert [role for role, _ in project.calls] == ["one-shot", "one-shot", *(["normal"] * len(normal))]
    first_prompt = project.calls[0][1]
    fallback_prompt = project.calls[2][1]
    assert first_prompt.split("Design document content:\n", 1)[1] == (
        fallback_prompt.split("Design document content:\n", 1)[1]
    )
    assert "Caller feedback." in fallback_prompt
    assert "A previous implementation attempt produced no usable files" not in fallback_prompt
    assert "Write the output files to disk." in fallback_prompt
    assert "Required output format (repeat this block for each file and output nothing else)" not in fallback_prompt
    assert "A previous implementation attempt produced no usable files" in project.calls[1][1]
    assert project.routing == [("one_shot", "complete_context", False), ("standard", "no_usable_output", True)]
    fallback_lines = [
        line for line in capsys.readouterr().err.splitlines()
        if "reason=no_usable_output fallback=true" in line
    ]
    # The fallback notice repeats the first prompt's distant-artifact count.
    assert len(fallback_lines) == 1 and "incomplete_distant_artifacts=0" in fallback_lines[0]
    groups, invalid = summarize_usage(project.root / "usage.jsonl")
    assert invalid == 0
    assert sum(group["calls"] for group in groups) == len(project.calls)


@pytest.mark.parametrize("invalid", ["value = (\n", "valuе = 1\n"], ids=["syntax", "confusable"])
def test_exhausted_write_gate_falls_back(project, invalid):
    project.config["implement"]["syntax_gate_max_attempts"] = 2
    block = f"=== FILE: {OUTPUT} ===\n{invalid}"
    project.configure(normal=[SUCCESS], **{"one-shot": [block, block]})
    project.run()
    assert [role for role, _ in project.calls] == ["one-shot", "one-shot", "normal"]
    assert project.routing[-1] == ("standard", "syntax_gate", True)
    assert (project.root / OUTPUT).read_text().endswith("value = 2\n")


def test_replacement_guard_applies_before_and_after_fallback(project):
    original = "#" + "x" * 80 + "\n"
    project.config["implement"]["no_usable_file_retries"] = 1
    project.configure(normal=[SUCCESS, SUCCESS], **{"one-shot": ["no files", SUCCESS, SUCCESS]})
    # A file created after the first prompt becomes partial in the retry prompt.
    implementer = Implementer(project.root, use_derived_steps=False,
                              sleep=lambda _: project.put(OUTPUT, original))
    with pytest.raises(CoddCLIError, match="PARTIAL"):
        implementer.run_implement(ImplementSpec(DESIGN, [OUTPUT]))
    assert [role for role, _ in project.calls] == ["one-shot"] * 3 + ["normal"] * 2
    assert project.routing[-1] == ("standard", "incomplete_output_rejected", True)
    assert (project.root / OUTPUT).read_text() == original


@pytest.mark.parametrize("failure, detail", [
    (2, "exit code 2"), ({"stderr": "empty output from a failed helper"}, "empty output from a failed helper"),
])
def test_process_failure_does_not_fall_back(project, failure, detail):
    project.configure(normal=[SUCCESS], **{"one-shot": [failure]})
    with pytest.raises(ValueError, match=f"AI command failed: {detail}"):
        project.run()
    assert [role for role, _ in project.calls] == ["one-shot"]
    assert project.routing == [("one_shot", "complete_context", False)]


def test_unrelated_cli_error_propagates_without_fallback(project, monkeypatch):
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    invoke = implementer.generator_module._invoke_ai_command
    error = CoddCLIError("Unrelated implementation error")

    def invoke_then_raise(command, prompt, **kwargs):
        result = invoke(command, prompt, **kwargs)
        if command == project.config["ai_commands"]["implement_one_shot"]:
            raise error from RuntimeError("Unrelated cause")
        return result

    monkeypatch.setattr(implementer.generator_module, "_invoke_ai_command", invoke_then_raise)
    with pytest.raises(CoddCLIError) as raised:
        project.run()
    assert raised.value is error
    assert [role for role, _ in project.calls] == ["one-shot"]
    assert project.routing == [("one_shot", "complete_context", False)]
    assert not (project.root / OUTPUT).exists()


def test_usage_log_write_failure_does_not_interrupt_routing_or_fallback(project, capsys):
    (project.root / "usage.jsonl").mkdir()
    project.configure(normal=[SUCCESS], **{"one-shot": ["no files"]})
    assert project.run().generated_files == [project.root / OUTPUT]
    assert [role for role, _ in project.calls] == ["one-shot", "normal"]
    stderr = capsys.readouterr().err
    assert "route=one_shot reason=complete_context fallback=false" in stderr
    assert "route=standard reason=no_usable_output fallback=true" in stderr


def test_routing_setting_does_not_change_step_derivation_cache(project):
    project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
    project.config["implement"]["existing_output_files_prompt_limit"] = 1000
    steps = json.dumps({"steps": [{
        "id": "implement_unit", "kind": "implementation", "rationale": "Build the unit.",
        "source_design_section": "Build the unit.", "expected_outputs": [OUTPUT],
    }]})
    project.configure(one_shot=False, derive=[steps], normal=[SUCCESS])
    project.run(derive=True)
    cache = impl_step_cache_path(ImplementSpec(DESIGN, [OUTPUT]), {"project_root": project.root})
    baseline = read_impl_step_cache(cache)
    assert baseline and baseline.steps
    before = cache.read_bytes()
    project.configure(derive=[steps], normal=[SUCCESS, SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(derive=True)
    assert [role for role, _ in project.calls] == ["derive", "normal", "one-shot"]
    assert cache.read_bytes() == before
    assert read_impl_step_cache(cache).cache_key == baseline.cache_key


def test_greenfield_uses_same_routing_for_generation_and_feedback(project):
    project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
    steps = json.dumps({"steps": [{
        "id": "implement_unit", "kind": "implementation", "rationale": "Build the unit.",
        "source_design_section": "Build the unit.", "expected_outputs": [],
    }]})
    existing = "#" + "x" * 80 + "\nvalue = 2\n"
    initial = f"=== FILE: {OUTPUT} ===\n{existing}"
    project.configure(derive=[steps], normal=[SUCCESS], **{"one-shot": [initial]})
    pipeline = GreenfieldPipeline()
    task = ImplementTaskRef("unit", DESIGN, ["src"], expected_outputs=(OUTPUT,))
    result = pipeline._default_implement_task_runner(
        project.root, task, ai_command=None, coverage_gate=False,
        chunk_size=None, timeout_per_chunk=600,
    )
    assert "1 file(s) generated" in result
    # Repair sees the file from the first pass and cannot replace it from partial context.
    pipeline._reimplement_tasks(project.root, [task], "Repair the unit.", project.config)
    assert [role for role, _ in project.calls] == ["derive", "one-shot", "normal"]
    assert "Repair the unit." in project.calls[-1][1]
    assert project.routing[-1] == ("standard", "incomplete_existing_output", False)
    assert (project.root / OUTPUT).read_text().endswith(existing)


def test_verify_rederivation_runs_one_shot_and_keeps_only_the_rederived_test(project, monkeypatch):
    from codd import implement_oracle
    from codd.greenfield import pipeline
    from codd.repair import verify_runner

    target = "tests/test_measure.py"
    helper = "tests/helper.py"
    old_helper = "legacy_measure = 100\n"
    project.put(target, "# @generated-by: codd implement\ndef test_measure():\n    assert 1 == 1\n")
    project.put(helper, old_helper)
    task = ImplementTaskRef("measure", DESIGN, ("tests",), expected_outputs=(target,))
    project.plan(("measure", DESIGN, [target], []))
    project.config["implement"]["existing_output_files_prompt_limit"] = 24000
    project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
    steps = json.dumps({"steps": [{
        "id": "test_measure", "kind": "implementation", "rationale": "Revise the test.",
        "source_design_section": "Build the unit.", "expected_outputs": [target], "approved": True,
    }]})
    test_body = "def test_measure():\n    assert 2 + 2 == 4\n"
    helper_body = "measure = 4\n"
    response = f"=== FILE: {target} ===\n{test_body}=== FILE: {helper} ===\n{helper_body}"
    project.configure(derive=[steps], normal=[response], **{"one-shot": [response]})
    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", lambda root: SimpleNamespace(passed=True))

    result = pipeline._drive_test_rederivation(
        project.root, SimpleNamespace(blocked_test_paths=[target]), project.config, None,
        lambda message: None, run_repair=lambda result: pytest.fail("Unexpected repair call"),
    )

    assert "verification passed after impl-blind test re-derivation" in result
    assert [role for role, _ in project.calls] == ["derive", "one-shot"]
    assert old_helper.rstrip() not in project.calls[1][1]
    assert project.routing == [("one_shot", "test_rederivation", False)]
    assert (project.root / target).read_text().endswith(test_body)
    # The re-derivation may change only the test it re-derives; the helper edit is reverted.
    assert (project.root / helper).read_text() == old_helper


def test_verify_rederivation_without_one_shot_is_not_reported_impl_blind(project, monkeypatch):
    from codd import implement_oracle
    from codd.greenfield import pipeline
    from codd.repair import verify_runner

    target = "tests/test_measure.py"
    project.put(target, "# @generated-by: codd implement\ndef test_measure():\n    assert 1 == 1\n")
    task = ImplementTaskRef("measure", DESIGN, ("tests",), expected_outputs=(target,))
    project.plan(("measure", DESIGN, [target], []))
    response = f"=== FILE: {target} ===\ndef test_measure():\n    assert 2 + 2 == 4\n"
    project.configure(one_shot=False, normal=[response])
    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", lambda root: SimpleNamespace(passed=True))

    result = pipeline._drive_test_rederivation(
        project.root, SimpleNamespace(blocked_test_paths=[target]), project.config, None,
        lambda message: None, run_repair=lambda result: pytest.fail("Unexpected repair call"),
    )

    # The configured command still runs (nothing stops), but a command that can
    # read the project is never reported as impl-blind.
    assert [role for role, _ in project.calls][-1] == "normal"
    assert result.startswith("verification passed after test re-derivation (tasks: measure)")
    assert "impl-blind" not in result


def test_verify_rederivation_success_names_the_repairs_implementation_patches(project, monkeypatch):
    from codd import implement_oracle
    from codd.greenfield import pipeline
    from codd.repair import verify_runner

    target = "tests/test_measure.py"
    project.put(target, "# @generated-by: codd implement\ndef test_measure():\n    assert 1 == 1\n")
    task = ImplementTaskRef("measure", DESIGN, ("tests",), expected_outputs=(target,))
    project.plan(("measure", DESIGN, [target], []))
    response = f"=== FILE: {target} ===\ndef test_measure():\n    assert 2 + 2 == 4\n"
    project.configure(normal=[response], **{"one-shot": [response]})
    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", lambda root: SimpleNamespace(passed=True))
    # The repair fixed the implementation, then claimed the test was defective.
    outcome = SimpleNamespace(blocked_test_paths=[target], partial_success_patches=["src/server.py"])

    result = pipeline._drive_test_rederivation(
        project.root, outcome, project.config, None,
        lambda message: None, run_repair=lambda result: pytest.fail("Unexpected repair call"),
    )

    assert result == (
        "verification passed after impl-blind test re-derivation (tasks: measure); "
        "implementation patch(es) applied by the same repair: src/server.py"
    )


def _rederive(project, monkeypatch, task, target):
    from codd import implement_oracle
    from codd.greenfield import pipeline
    from codd.repair import verify_runner

    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", lambda root: SimpleNamespace(passed=True))
    return pipeline._drive_test_rederivation(
        project.root, SimpleNamespace(blocked_test_paths=[target]), project.config, None,
        lambda message: None, run_repair=lambda result: pytest.fail("Unexpected repair call"),
    )


@pytest.mark.parametrize("target", [
    "src/pkg/test_measure.py",  # a test placed next to its source, named as a test
    "src/pkg/measure_checks.py",  # named like source: shown because it is the test re-derived
])
def test_verify_rederivation_shows_a_test_kept_next_to_its_source(project, monkeypatch, target):
    sibling = "src/pkg/measure.py"
    project.put(target, "# @generated-by: codd implement\ndef test_measure():\n    assert CURRENT_TEST_BODY\n")
    project.put(sibling, "SIBLING_SRC_BODY_SECRET = 1\n")
    project.put("conftest.py", "ROOT_CONFTEST_SHOWN = 1\n")
    task = ImplementTaskRef("measure", DESIGN, ("src",), expected_outputs=(target, sibling, "conftest.py"))
    project.plan(("measure", DESIGN, [target, sibling, "conftest.py"], []))
    project.config["implement"]["existing_output_files_prompt_limit"] = 24000
    response = f"=== FILE: {target} ===\ndef test_measure():\n    assert 2 + 2 == 4\n"
    project.configure(normal=[response], **{"one-shot": [response]})

    result = _rederive(project, monkeypatch, task, target)

    prompt = project.calls[-1][1]
    assert "CURRENT_TEST_BODY" in prompt
    assert "ROOT_CONFTEST_SHOWN" in prompt
    assert "SIBLING_SRC_BODY_SECRET" not in prompt
    deliverables = prompt.split("DECLARED DELIVERABLES for this task — you MUST produce every one:\n", 1)[1]
    assert deliverables.startswith(f"- {target}\n")
    assert result.startswith("verification passed after impl-blind test re-derivation")
    assert (project.root / target).read_text().endswith("assert 2 + 2 == 4\n")


def test_verify_rederivation_shows_a_test_over_the_existing_output_limit_in_full(project, monkeypatch):
    target = "tests/test_measure.py"
    helper = "tests/helper.py"
    body = "".join(f"def test_case_{index}():\n    assert {index} == {index}\n" for index in range(40))
    project.put(target, "# @generated-by: codd implement\n" + body + "# LAST_LINE_OF_THE_TEST\n")
    project.put(helper, "HELPER = 1\n")
    task = ImplementTaskRef("measure", DESIGN, ("tests",), expected_outputs=(target, helper))
    project.plan(("measure", DESIGN, [target, helper], []))
    # The fixture's limit (32 characters) is far below the test file's size.
    assert len((project.root / target).read_text()) > 10 * project.config["implement"]["existing_output_files_prompt_limit"]
    response = f"=== FILE: {target} ===\n{body}"
    project.configure(normal=[response], **{"one-shot": [response]})

    result = _rederive(project, monkeypatch, task, target)

    assert [role for role, _ in project.calls][-1] == "one-shot"
    prompt = project.calls[-1][1]
    assert "# LAST_LINE_OF_THE_TEST" in prompt
    assert result.startswith("verification passed after impl-blind test re-derivation")
    assert (project.root / target).read_text().endswith(body)


@pytest.mark.parametrize("with_steps", [True, False])
def test_verify_rederivation_prompt_withholds_the_implementation_under_test(project, monkeypatch, with_steps):
    """The prompt the re-derivation actually sends names the implementation under
    test by path only (its own src output, a dependency's src, and steps naming
    them) and still shows the test tree's helpers. Without approved steps the
    declared-output and dependency renderers are the only way in."""
    from codd import implement_oracle
    from codd.greenfield import pipeline
    from codd.repair import verify_runner

    target = "tests/test_measure.py"
    helper = "tests/helper.py"
    own_src = "src/measure.py"
    dep_src = "src/unit.py"
    project.put(target, "# @generated-by: codd implement\ndef test_measure():\n    assert CURRENT_TEST_BODY\n")
    project.put(helper, "HELPER_BODY_SHOWN = 1\n")
    project.put(own_src, "OWN_SRC_BODY_SECRET = 1\ndef own_signature_secret(a, b):\n    return a\n")
    project.put(dep_src, "DEP_SRC_BODY_SECRET = 1\ndef dep_signature_secret(x):\n    return x\n")
    task = ImplementTaskRef("measure", DESIGN, ("tests", "src"), expected_outputs=(target, own_src))
    project.plan(
        ("helpers", DESIGN, [helper], []),
        ("unit", DESIGN, [dep_src], []),
        ("measure", DESIGN, [target, own_src], ["helpers", "unit"]),
    )
    project.config["implement"]["existing_output_files_prompt_limit"] = 24000
    responses = {}
    if with_steps:
        project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
        responses["derive"] = [json.dumps({"steps": [{
            "id": "test_measure", "kind": "implementation", "rationale": "Revise the test.",
            "source_design_section": "Build the unit.", "expected_outputs": [target, own_src, dep_src],
            "approved": True,
        }]})]
    response = f"=== FILE: {target} ===\ndef test_measure():\n    assert 2 + 2 == 4\n"
    project.configure(normal=[response], **{"one-shot": [response]}, **responses)
    monkeypatch.setattr(pipeline, "_default_task_lister", lambda root: [task])
    monkeypatch.setattr(implement_oracle, "run_implement_oracle_gate", lambda *args, **kwargs: None)
    monkeypatch.setattr(verify_runner, "run_standalone_verify", lambda root: SimpleNamespace(passed=True))

    pipeline._drive_test_rederivation(
        project.root, SimpleNamespace(blocked_test_paths=[target]), project.config, None,
        lambda message: None, run_repair=lambda result: pytest.fail("Unexpected repair call"),
    )

    roles = [role for role, _ in project.calls]
    assert roles[-1] == "one-shot"
    prompt = project.calls[-1][1]
    for secret in ("OWN_SRC_BODY_SECRET", "own_signature_secret", "DEP_SRC_BODY_SECRET", "dep_signature_secret"):
        assert secret not in prompt
    assert "HELPER_BODY_SHOWN" in prompt
    assert "CURRENT_TEST_BODY" in prompt
    assert own_src in prompt and dep_src in prompt
    assert f"--- DEPENDENCY ARTIFACT {dep_src} (implementation under test" in prompt
    assert "--- BEGIN DEPENDENCY ARTIFACT tests/helper.py ---" in prompt
    assert "NOT part of this invocation" in prompt
    assert (project.root / own_src).read_text().startswith("OWN_SRC_BODY_SECRET")


def test_unreadable_existing_output_named_only_in_approved_steps_uses_standard(project):
    project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
    unreadable = project.put("src/legacy.py", "")
    unreadable.write_bytes(b"\xff")
    steps = json.dumps({"steps": [{
        "id": "implement_unit", "kind": "implementation", "rationale": "Build the unit.",
        "source_design_section": "Build the unit.", "expected_outputs": ["src/legacy.py"],
        "approved": True,
    }]})
    project.configure(derive=[steps], normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(output="src", expected=[OUTPUT], derive=True)
    assert [role for role, _ in project.calls] == ["derive", "normal"]
    assert project.routing == [("standard", "incomplete_existing_output", False)]


def test_existing_output_over_budget_uses_standard_even_if_shown_in_steps(project):
    project.config["ai_commands"]["impl_step_derive"] = f"{project.command} derive"
    original = "#" + "x" * 80 + "\nvalue = 1\n"
    project.put(OUTPUT, original)
    steps = json.dumps({"steps": [{
        "id": "implement_unit", "kind": "implementation", "rationale": "Build the unit.",
        "source_design_section": "Build the unit.", "expected_outputs": [OUTPUT], "approved": True,
    }]})
    project.configure(derive=[steps], normal=[SUCCESS], **{"one-shot": [SUCCESS]})
    project.run(derive=True)
    assert [role for role, _ in project.calls] == ["derive", "normal"]
    assert original in project.calls[1][1]
    assert project.routing == [("standard", "existing_output_over_budget", False)]
    assert (project.root / OUTPUT).read_text().endswith("value = 2\n")


@pytest.mark.parametrize("limit, shown_in_full", [(None, False), (40_000, True)], ids=["unset", "raised"])
def test_dependency_artifact_prompt_limit_also_sets_the_budget_left_for_distant_artifacts(
    project, limit, shown_in_full,
):
    # The distant producer alone exceeds what the default leaves after the near one.
    near, far = "src/near_producer.py", "src/far_producer.py"
    near_body = "#near\n"
    far_body = "#" + "y" * 24_998 + "\n"
    project.put(near, near_body)
    project.put(far, far_body)
    project.plan(
        ("produce_far", "docs/far.md", [far], []),
        ("produce_near", "docs/near.md", [near], ["produce_far"]),
        ("consume", DESIGN, [OUTPUT], ["produce_near"]),
    )
    if limit is not None:
        project.config["implement"]["dependency_artifact_files_prompt_limit"] = limit
    project.configure(normal=[SUCCESS], **{"one-shot": [SUCCESS]})

    project.run(expected=[OUTPUT])

    [(_called, prompt)] = project.calls
    assert f"--- BEGIN DEPENDENCY ARTIFACT {near} ---\n{near_body}" in prompt
    assert (far_body in prompt) == shown_in_full


@pytest.mark.parametrize("role", ["normal", "one-shot"], ids=["disk", "one-shot"])
@pytest.mark.parametrize(
    ("output", "expected", "writes_tests"),
    [
        pytest.param("tests/test_unit.py", [], True, id="test-output"),
        pytest.param("src", ["src/test_unit.py"], True, id="declared-colocated-test"),
        pytest.param(OUTPUT, [], False, id="source-only"),
    ],
)
def test_deterministic_test_guidance_follows_delivery_and_scope(project, role, output, expected, writes_tests):
    destination = expected[0] if expected else output
    response = f"=== FILE: {destination} ===\nvalue = 2\n"
    project.configure(normal=[response], **{"one-shot": [response]})
    command = f"{project.command} normal" if role == "normal" else None
    spec = ImplementSpec(DESIGN, [output], expected_outputs=expected)

    Implementer(project.root, ai_command=command, use_derived_steps=False).run_implement(spec)

    [(called, prompt)] = project.calls
    assert called == role
    assert ("Write the output files to disk." in prompt) == (role == "normal")
    assert prompt.splitlines().count("Deterministic tests:") == int(writes_tests)
    assert prompt.splitlines().count("Selectable tests:") == int(writes_tests)
    flat = " ".join(prompt.split())
    for rule in (
        "a run that selects specific files or tests must pass when the selected tests pass.",
        "must run in every run of the whole suite and fail that run when evidence is missing.",
        "the selected tests' own checks still apply.",
        "Decide whether a run is selected from the files or tests the runner will actually collect",
    ):
        assert (rule in flat) == writes_tests
    for rule in (
        "the test must fail as a setup error; it must never pass, skip, or drop the measurement.",
        "real failure. Do not retry it, discard it, or average it away.",
    ):
        assert (rule in " ".join(prompt.split())) == writes_tests
