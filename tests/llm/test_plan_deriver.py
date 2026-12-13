from __future__ import annotations

import json
from pathlib import Path

import pytest
import yaml
from click.testing import CliRunner

from codd.cli import main
from codd.config import load_project_config
from codd.dag import Node
from codd.deployment.providers.ai_command import AiCommandError
import codd.llm.plan_deriver as plan_deriver_module
from codd.llm.plan_deriver import (
    PLAN_DERIVERS,
    DerivedTask,
    DerivedTaskCacheRecord,
    PlanDeriver,
    SubprocessAiCommandPlanDeriver,
    apply_declarative_v_model_layers,
    approve_cached_tasks,
    canonicalize_derived_task_references,
    derived_task_cache_key,
    derived_task_cache_path,
    design_doc_bundle,
    parse_derived_tasks,
    read_derived_task_cache,
    register_plan_deriver,
    utc_timestamp,
    write_derived_task_cache,
)
from codd.reference_resolution import ReferenceResolutionError


def _task_payload(task_id: str = "build_contract", **extra) -> dict:
    payload = {
        "id": task_id,
        "title": "Build contract",
        "description": "Create the required contract and verify it.",
        "source_design_doc": "docs/design/contract.md",
        "v_model_layer": "detailed",
        "expected_outputs": ["src/contract.py"],
        "test_kinds": ["unit"],
        "dependencies": [],
    }
    payload.update(extra)
    return payload


def _node(path: str = "docs/design/contract.md", *, content: str = "Body", frontmatter: dict | None = None) -> Node:
    return Node(
        id=path,
        kind="design_doc",
        path=path,
        attributes={"content": content, "frontmatter": frontmatter or {}},
    )


def _write_project(tmp_path: Path, *, config: dict | None = None, body: str = "# Contract\n") -> Path:
    project = tmp_path / "project"
    project.mkdir()
    codd_dir = project / "codd"
    codd_dir.mkdir()
    payload = {"project": {"name": "demo", "language": "python"}}
    if config:
        payload.update(config)
    (codd_dir / "codd.yaml").write_text(yaml.safe_dump(payload, sort_keys=False), encoding="utf-8")
    doc = project / "docs" / "design" / "contract.md"
    doc.parent.mkdir(parents=True)
    doc.write_text(body, encoding="utf-8")
    return project


class FakeAiCommand:
    def __init__(self, outputs: list[str]) -> None:
        self.outputs = outputs
        self.calls: list[str] = []

    def invoke(self, prompt: str, model: str | None = None) -> str:
        self.calls.append(prompt)
        return self.outputs.pop(0)

    def provider_id(self, model: str | None = None) -> str:
        return "fake_provider"


class FailingAiCommand:
    def invoke(self, prompt: str, model: str | None = None) -> str:
        raise AiCommandError("failed")


def test_derived_task_round_trips_schema():
    task = DerivedTask.from_dict(_task_payload(approved=True, provider_id="fake", generated_at="now"))

    assert DerivedTask.from_dict(task.to_dict()) == task
    assert task.approved is True


def test_derived_task_rejects_invalid_layer():
    with pytest.raises(ValueError, match="v_model_layer"):
        DerivedTask.from_dict(_task_payload(v_model_layer="unknown"))


def test_register_plan_deriver_adds_registry_entry():
    @register_plan_deriver("test_provider")
    class TestDeriver(PlanDeriver):
        def derive_tasks(self, design_docs, v_model_layer, project_context):
            return []

    assert PLAN_DERIVERS["test_provider"] is TestDeriver


def test_parse_derived_tasks_accepts_top_level_list():
    tasks = parse_derived_tasks(
        json.dumps([_task_payload()]),
        provider_id="fake",
        generated_at="now",
    )

    assert tasks[0].id == "build_contract"


def test_parse_derived_tasks_accepts_tasks_object():
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "doc", "v_model_layer": "basic", "expected_outputs": [], "test_kinds": ["integration"], "dependencies": []}]}'

    tasks = parse_derived_tasks(raw, provider_id="fake", generated_at="now")

    assert tasks[0].v_model_layer == "basic"


def test_parse_derived_tasks_accepts_markdown_json_fence():
    raw = '```json\n[{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "doc", "v_model_layer": "requirement", "expected_outputs": [], "test_kinds": ["e2e"], "dependencies": []}]\n```'

    tasks = parse_derived_tasks(raw, provider_id="fake", generated_at="now")

    assert tasks[0].id == "build_contract"


def test_parse_invalid_json_warns_and_returns_empty(caplog):
    tasks = parse_derived_tasks("not-json", provider_id="fake", generated_at="now")

    assert tasks == []
    assert "invalid JSON" in caplog.text


def test_parse_invalid_entry_warns_and_skips(caplog):
    raw = '{"tasks": [{"title": "Missing id"}]}'

    assert parse_derived_tasks(raw, provider_id="fake", generated_at="now") == []
    assert "Skipping derived task" in caplog.text


def test_parse_invalid_test_kind_warns_and_skips(caplog):
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "doc", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["manual"], "dependencies": []}]}'

    assert parse_derived_tasks(raw, provider_id="fake", generated_at="now") == []
    assert "unsupported" in caplog.text


def test_declarative_layer_override_from_attributes():
    task = DerivedTask.from_dict(_task_payload(source_design_doc="docs/design/contract.md"))
    node = _node(frontmatter={}, content="Body")
    node.attributes["v_model_layer"] = "requirement"

    result = apply_declarative_v_model_layers([task], [node])

    assert result[0].v_model_layer == "requirement"


def test_declarative_layer_override_from_frontmatter():
    task = DerivedTask.from_dict(_task_payload(source_design_doc="docs/design/contract.md"))
    node = _node(frontmatter={"codd": {"v_model_layer": "basic"}})

    result = apply_declarative_v_model_layers([task], [node])

    assert result[0].v_model_layer == "basic"


def test_design_doc_bundle_uses_node_content(tmp_path):
    bundle = design_doc_bundle([_node(content="Declared body")], {"project_root": tmp_path})

    assert "Declared body" in bundle
    assert "docs/design/contract.md" in bundle


def test_design_doc_bundle_reads_file_content(tmp_path):
    project = _write_project(tmp_path, body="# File body\n")
    node = Node("docs/design/contract.md", "design_doc", "docs/design/contract.md", {"frontmatter": {}})

    bundle = design_doc_bundle([node], {"project_root": project})

    assert "File body" in bundle


def test_deriver_logs_bundle_doc_and_byte_count(tmp_path, caplog):
    """No-silent-scale telemetry: at derivation the deriver echoes the bundle's
    doc-count AND byte-count (the DATA a future threshold re-measurement uses)."""
    import logging

    project = _write_project(tmp_path)
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["unit"], "dependencies": []}]}'
    nodes = [_node(), _node("docs/design/second.md")]

    with caplog.at_level(logging.INFO, logger="codd.llm.plan_deriver"):
        SubprocessAiCommandPlanDeriver(FakeAiCommand([raw])).derive_tasks(
            nodes, "detailed", {"project_root": project}
        )

    telemetry = [r.getMessage() for r in caplog.records if "Plan derivation bundle" in r.getMessage()]
    assert telemetry, "expected bundle telemetry to be logged at derivation"
    # doc-count is the real node count; a positive byte-count is echoed (no silent scale)
    assert "2 design doc(s)" in telemetry[0]
    assert "byte(s)" in telemetry[0]


def test_cache_key_changes_when_design_sha_changes():
    first = derived_task_cache_key(design_doc_sha="a", provider_id="p", prompt_template_sha="t")
    second = derived_task_cache_key(design_doc_sha="b", provider_id="p", prompt_template_sha="t")

    assert first != second


def test_cache_record_round_trips_yaml(tmp_path):
    path = tmp_path / "cache.yaml"
    record = DerivedTaskCacheRecord("fake", "key", "doc-sha", "template-sha", "now", ["doc"], [DerivedTask.from_dict(_task_payload())])

    write_derived_task_cache(path, record)

    assert read_derived_task_cache(path) == record


def test_deriver_invokes_command_and_writes_cache(tmp_path):
    project = _write_project(tmp_path)
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["unit"], "dependencies": []}]}'
    fake = FakeAiCommand([raw])

    tasks = SubprocessAiCommandPlanDeriver(fake).derive_tasks(
        [_node()],
        "detailed",
        {"project_root": project},
    )

    assert tasks[0].id == "build_contract"
    assert derived_task_cache_path([_node()], {"project_root": project}).exists()


def test_deriver_reads_cache_without_invoking_again(tmp_path):
    project = _write_project(tmp_path)
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["unit"], "dependencies": []}]}'
    first_fake = FakeAiCommand([raw])
    SubprocessAiCommandPlanDeriver(first_fake).derive_tasks([_node()], "detailed", {"project_root": project})
    second_fake = FakeAiCommand([raw])

    tasks = SubprocessAiCommandPlanDeriver(second_fake).derive_tasks([_node()], "detailed", {"project_root": project})

    assert tasks[0].id == "build_contract"
    assert second_fake.calls == []


def test_deriver_force_bypasses_cache(tmp_path):
    project = _write_project(tmp_path)
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["unit"], "dependencies": []}]}'
    fake = FakeAiCommand([raw, raw])
    deriver = SubprocessAiCommandPlanDeriver(fake)

    deriver.derive_tasks([_node()], "detailed", {"project_root": project})
    deriver.derive_tasks([_node()], "detailed", {"project_root": project, "force": True})

    assert len(fake.calls) == 2


def test_deriver_dry_run_does_not_write_cache(tmp_path):
    project = _write_project(tmp_path)
    raw = '{"tasks": [{"id": "build_contract", "title": "Build contract", "description": "Do it.", "source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", "expected_outputs": [], "test_kinds": ["unit"], "dependencies": []}]}'

    SubprocessAiCommandPlanDeriver(FakeAiCommand([raw])).derive_tasks(
        [_node()],
        "detailed",
        {"project_root": project, "dry_run": True},
    )

    assert not derived_task_cache_path([_node()], {"project_root": project}).exists()


def test_deriver_command_error_raises_honest_stage_error(tmp_path):
    """A genuine derivation-command failure is HONEST-RED: it raises a StageError
    carrying the TRUE cause (chained from the AiCommandError), not a swallowed
    warning + empty list that later mis-points the user at "fix your config"."""
    from codd.greenfield.pipeline import StageError

    project = _write_project(tmp_path)

    with pytest.raises(StageError, match="plan derivation AI command failed") as excinfo:
        SubprocessAiCommandPlanDeriver(FailingAiCommand()).derive_tasks(
            [_node()], "detailed", {"project_root": project}
        )
    # the real cause ("failed") is preserved and chained, so the red points at it
    assert "failed" in str(excinfo.value)
    assert isinstance(excinfo.value.__cause__, AiCommandError)


def test_deriver_no_design_docs_returns_empty_not_red(tmp_path):
    """The "no design docs → empty list" path stays a LEGITIMATE no-op, DISTINCT
    from a command failure: the same failing command never runs (there is nothing
    to derive), so derivation returns [] with NO StageError."""
    project = _write_project(tmp_path)

    tasks = SubprocessAiCommandPlanDeriver(FailingAiCommand()).derive_tasks(
        [], "detailed", {"project_root": project}
    )

    assert tasks == []


def test_cache_path_uses_safe_design_doc_name(tmp_path):
    path = derived_task_cache_path([_node("docs/design/my contract.md")], {"project_root": tmp_path})

    assert path.name == "docs_design_my_contract.md.yaml"


def test_config_accepts_plan_derive_command(tmp_path):
    project = _write_project(tmp_path, config={"ai_commands": {"plan_derive": "mock-ai --json"}})

    assert load_project_config(project)["ai_commands"]["plan_derive"] == "mock-ai --json"


def test_cli_plan_derive_dry_run_uses_registered_provider(tmp_path, monkeypatch):
    project = _write_project(
        tmp_path,
        config={"ai_commands": {"plan_derive": {"provider": "fake_cli"}}},
    )

    class FakeDeriver(PlanDeriver):
        def __init__(self, *args, **kwargs):
            pass

        def derive_tasks(self, design_docs, v_model_layer, project_context):
            return [DerivedTask.from_dict(_task_payload())]

    monkeypatch.setitem(plan_deriver_module.PLAN_DERIVERS, "fake_cli", FakeDeriver)

    result = CliRunner().invoke(main, ["plan", "derive", "--path", str(project), "--design-doc", "docs/design/contract.md", "--dry-run"])

    assert result.exit_code == 0
    assert "build_contract" in result.output


def test_cli_plan_derive_missing_provider_is_graceful(tmp_path):
    project = _write_project(tmp_path)

    result = CliRunner().invoke(main, ["plan", "derive", "--path", str(project), "--provider", "missing"])

    assert result.exit_code == 1
    assert "provider not found" in result.output


def test_cli_plan_show_filters_status(tmp_path):
    project = _write_project(tmp_path)
    cache_path = project / ".codd" / "derived_tasks" / "docs_design_contract.md.yaml"
    pending = DerivedTask.from_dict(_task_payload("build_contract"))
    approved = DerivedTask.from_dict(_task_payload("verify_contract", approved=True))
    write_derived_task_cache(
        cache_path,
        DerivedTaskCacheRecord("fake", "key", "doc", "template", "now", ["docs/design/contract.md"], [pending, approved]),
    )

    result = CliRunner().invoke(main, ["plan", "show", "--path", str(project), "--status", "approved"])

    assert result.exit_code == 0
    assert "verify_contract" in result.output
    assert "build_contract" not in result.output


def test_cli_plan_approve_all_and_one_task(tmp_path):
    project = _write_project(tmp_path)
    cache_path = project / ".codd" / "derived_tasks" / "docs_design_contract.md.yaml"
    tasks = [DerivedTask.from_dict(_task_payload("build_contract")), DerivedTask.from_dict(_task_payload("verify_contract"))]
    write_derived_task_cache(
        cache_path,
        DerivedTaskCacheRecord("fake", "key", "doc", "template", "now", ["docs/design/contract.md"], tasks),
    )

    one = CliRunner().invoke(
        main,
        ["plan", "approve", "docs/design/contract.md", "--path", str(project), "--task", "build_contract"],
    )
    after_one = read_derived_task_cache(cache_path)
    all_result = CliRunner().invoke(
        main,
        ["plan", "approve", "docs/design/contract.md", "--path", str(project), "--all"],
    )
    after_all = read_derived_task_cache(cache_path)

    assert one.exit_code == 0
    assert all_result.exit_code == 0
    assert [task.approved for task in after_one.tasks] == [True, False]
    assert all(task.approved for task in after_all.tasks)


# ── ingestion-time source_design_doc canonicalization (ACG axis-1) ───


def _write_project_with_frontmatter_doc(
    tmp_path: Path, rel: str, node_id: str
) -> Path:
    """A project whose design doc carries CoDD frontmatter (so it is a
    registered document the resolver can recover toward)."""
    project = tmp_path / "project"
    project.mkdir()
    codd_dir = project / "codd"
    codd_dir.mkdir()
    (codd_dir / "codd.yaml").write_text(
        yaml.safe_dump(
            {"project": {"name": "demo", "language": "python"}, "scan": {"doc_dirs": ["docs/"]}},
            sort_keys=False,
        ),
        encoding="utf-8",
    )
    doc = project / rel
    doc.parent.mkdir(parents=True, exist_ok=True)
    doc.write_text(
        f"---\ncodd:\n  node_id: \"{node_id}\"\n  type: design\n---\n\n# {node_id}\nBody\n",
        encoding="utf-8",
    )
    return project


def test_canonicalize_rewrites_recoverable_source_design_doc(tmp_path):
    """The greenfield bug: SUT wrote ``docs/api_interface_contract.md`` but the
    real registered doc is ``docs/design/api_interface_contract.md``. Ingestion
    canonicalization must rewrite the stored ref to the canonical path."""
    project = _write_project_with_frontmatter_doc(
        tmp_path, "docs/design/api_interface_contract.md", "design:api-interface-contract"
    )
    task = DerivedTask.from_dict(
        _task_payload(source_design_doc="docs/api_interface_contract.md")
    )

    [canonical] = canonicalize_derived_task_references([task], {"project_root": project})

    assert canonical.source_design_doc == "docs/design/api_interface_contract.md"
    # Audit recorded the recovery (silent recovery is forbidden).
    audit = project / ".codd" / "audit" / "reference_resolution.jsonl"
    assert audit.exists()
    entry = json.loads(audit.read_text(encoding="utf-8").strip().splitlines()[-1])
    assert entry["status"] == "recovered"
    assert entry["stage"] == "plan_derivation"


def test_canonicalize_noop_for_already_correct_ref(tmp_path):
    project = _write_project_with_frontmatter_doc(
        tmp_path, "docs/design/api_interface_contract.md", "design:api-interface-contract"
    )
    task = DerivedTask.from_dict(
        _task_payload(source_design_doc="docs/design/api_interface_contract.md")
    )

    [canonical] = canonicalize_derived_task_references([task], {"project_root": project})

    assert canonical.source_design_doc == "docs/design/api_interface_contract.md"


def test_canonicalize_honest_fails_unresolvable_ref(tmp_path):
    """An unresolvable (hallucinated) ref must honest-fail at derivation — a
    broken reference is never persisted."""
    project = _write_project_with_frontmatter_doc(
        tmp_path, "docs/design/api_interface_contract.md", "design:api-interface-contract"
    )
    task = DerivedTask.from_dict(
        _task_payload(source_design_doc="docs/design/does_not_exist.md")
    )

    with pytest.raises(ReferenceResolutionError):
        canonicalize_derived_task_references([task], {"project_root": project})


def test_canonicalize_honest_fails_wrong_subcategory_ref(tmp_path):
    """A wrong-subcategory ref (asserts docs/test/ when the doc is docs/design/)
    must honest-fail — the basename-recovery guard blocks it."""
    project = _write_project_with_frontmatter_doc(
        tmp_path, "docs/design/api_interface_contract.md", "design:api-interface-contract"
    )
    task = DerivedTask.from_dict(
        _task_payload(source_design_doc="docs/test/api_interface_contract.md")
    )

    with pytest.raises(ReferenceResolutionError):
        canonicalize_derived_task_references([task], {"project_root": project})


def test_deriver_persists_canonical_source_design_doc(tmp_path):
    """End-to-end through derive_tasks: the SUT's broken ref is recovered and the
    PERSISTED cache record holds the canonical path."""
    project = _write_project_with_frontmatter_doc(
        tmp_path, "docs/design/api_interface_contract.md", "design:api-interface-contract"
    )
    raw = json.dumps(
        {
            "tasks": [
                {
                    "id": "build_contract",
                    "title": "Build contract",
                    "description": "Do it.",
                    "source_design_doc": "docs/api_interface_contract.md",
                    "v_model_layer": "detailed",
                    "expected_outputs": [],
                    "test_kinds": ["unit"],
                    "dependencies": [],
                }
            ]
        }
    )
    node = Node(
        id="docs/design/api_interface_contract.md",
        kind="design_doc",
        path="docs/design/api_interface_contract.md",
        attributes={"content": "Body", "frontmatter": {}},
    )

    tasks = SubprocessAiCommandPlanDeriver(FakeAiCommand([raw])).derive_tasks(
        [node], "detailed", {"project_root": project}
    )

    assert tasks[0].source_design_doc == "docs/design/api_interface_contract.md"
    cache_path = derived_task_cache_path([node], {"project_root": project})
    record = read_derived_task_cache(cache_path)
    assert record is not None
    assert record.tasks[0].source_design_doc == "docs/design/api_interface_contract.md"


# ─────────────────────────────────────────────────────────────
# harness-owned scaffold outputs are dropped from a derived task's deliverables
# (greenfield ② generic-fix B — ownership wired into task DERIVATION). A
# profile-declared harness-owned scaffold artifact (e.g. a C# ``.csproj`` whose
# manifest lives under ``src/``) is created by the harness, never authored by the
# SUT, so it must NOT be listed as an AI implement task's expected output. The
# drop is a CLOSED set keyed on ``LayoutProfile.harness_owned_scaffold_paths()``
# (no language literal, no path prefix): a REAL source file is always kept.
# ─────────────────────────────────────────────────────────────


def _csharp_project(tmp_path: Path) -> Path:
    return _write_project(
        tmp_path,
        config={
            "project": {"name": "TextKit", "language": "csharp"},
            "scan": {"source_dirs": ["src"], "test_dirs": ["tests"]},
        },
    )


def test_exclude_harness_owned_outputs_drops_csproj_keeps_real_source(tmp_path):
    """A derived task's harness-owned scaffold output (C# ``.csproj``) is dropped
    from ``expected_outputs`` (the harness scaffolds it), while a REAL source file
    the profile does NOT own is kept (anti-false-green)."""
    from codd.llm.plan_deriver import exclude_harness_owned_outputs

    project = _csharp_project(tmp_path)
    task = DerivedTask(
        id="scaffold_zero_dependency_library",
        title="t",
        description="d",
        source_design_doc="docs/design/contract.md",
        v_model_layer="detailed",
        expected_outputs=[
            "src/TextKit/TextKit.csproj",          # harness-owned → dropped
            "tests/TextKit.Tests/TextKit.Tests.csproj",  # harness-owned → dropped
            "TextKit.sln",                         # harness-owned → dropped
            "src/TextKit/Foo.cs",                  # REAL source → kept
        ],
    )
    [out] = exclude_harness_owned_outputs([task], {"project_root": project})
    assert out.expected_outputs == ["src/TextKit/Foo.cs"]


def test_exclude_harness_owned_outputs_noop_without_resolvable_profile():
    """Fail-closed: with no resolvable profile (no project_root in context) the
    harness-owned set is empty and every task is returned UNCHANGED — never an
    over-broad exclusion."""
    from codd.llm.plan_deriver import exclude_harness_owned_outputs

    task = DerivedTask(
        id="t",
        title="t",
        description="d",
        source_design_doc="d",
        v_model_layer="detailed",
        expected_outputs=["src/TextKit/TextKit.csproj", "src/foo.cs"],
    )
    out = exclude_harness_owned_outputs([task], {})
    assert out[0].expected_outputs == ["src/TextKit/TextKit.csproj", "src/foo.cs"]


def test_exclude_harness_owned_outputs_python_keeps_real_source(tmp_path):
    """Python: a real source path is kept and the pure-scaffold ``pyproject.toml``
    is dropped — but the package FACADE ``src/demo/__init__.py`` is now RETAINED
    (v3.18.0 ownership carve-out).

    The facade's TOPOLOGY is harness-owned (the scaffold creates it) yet its
    CONTENT — the package's public-API re-exports — is SUT-authored, so
    ``harness_owned_output_paths`` (the OBLIGATION authority) subtracts it and the
    deriver keeps it in the task's declared outputs so the source-kind contract
    imposes the authoring obligation on it. Only the pure-scaffold ``pyproject.toml``
    (no SUT-authored content) is dropped."""
    from codd.llm.plan_deriver import exclude_harness_owned_outputs

    project = _write_project(tmp_path)  # name=demo, language=python
    task = DerivedTask(
        id="t",
        title="t",
        description="d",
        source_design_doc="docs/design/contract.md",
        v_model_layer="detailed",
        expected_outputs=["pyproject.toml", "src/demo/__init__.py", "src/contract.py"],
    )
    [out] = exclude_harness_owned_outputs([task], {"project_root": project})
    assert out.expected_outputs == ["src/demo/__init__.py", "src/contract.py"]


def test_derive_tasks_excludes_harness_owned_output_in_cache(tmp_path):
    """End-to-end: ``derive_tasks`` drops the harness-owned declared output before
    caching, so ``list_implement_tasks`` never sees the AI 'owning' the scaffold."""
    raw = (
        '{"tasks": [{"id": "scaffold_library", "title": "t", "description": "d", '
        '"source_design_doc": "docs/design/contract.md", "v_model_layer": "detailed", '
        '"expected_outputs": ["src/TextKit/TextKit.csproj", "src/TextKit/Foo.cs"], '
        '"test_kinds": ["unit"], "dependencies": []}]}'
    )
    project = _csharp_project(tmp_path)
    tasks = SubprocessAiCommandPlanDeriver(FakeAiCommand([raw])).derive_tasks(
        [_node()], "detailed", {"project_root": project}
    )
    assert len(tasks) == 1
    assert tasks[0].expected_outputs == ["src/TextKit/Foo.cs"]
    # The persisted cache reflects the exclusion too (list_implement_tasks reads it).
    record = read_derived_task_cache(derived_task_cache_path([_node()], {"project_root": project}))
    assert record is not None
    assert record.tasks[0].expected_outputs == ["src/TextKit/Foo.cs"]


# ─────────────────────────────────────────────────────────────
# CLASS 2 (variance-fix, Fork B): deriver-template contract for a doc-only design
# ─────────────────────────────────────────────────────────────


def test_plan_derive_meta_declares_doc_only_output_rule():
    """CLASS 2 fix (Fork B): the deriver template must instruct the model that a design
    document authoring documentation/diagrams ONLY (it defines no code artifact to
    write) declares its OWN document path as its sole ``expected_outputs`` entry.

    That declaration routes a doc-only design into the SHIPPED v3.16 no-op predicate
    (``_task_declares_no_authored_artifact``) so the task no-ops deterministically
    instead of hard-failing the implement 0-generated-files gate. This pins the
    template contract the pipeline predicate now relies on — no pipeline logic changes.
    Red before the template edit, green after."""
    from codd.llm.plan_deriver import DEFAULT_TEMPLATE_PATH

    template = DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8")

    assert "authors documentation or diagrams only" in template
    assert "sole entry in `expected_outputs`" in template


def test_plan_derive_meta_keeps_a_persons_verdict_out_of_tasks_and_gates():
    """A design may ask for a check only a person can make. The deriver must not
    turn it into an output this run has to produce or into a condition for the
    tests to pass: no run can supply a person's verdict, so the suite could never
    go green. Field case: a design sentence asking for a manual review became a
    task output "review record" plus "require a passing review"."""
    from codd.llm.plan_deriver import DEFAULT_TEMPLATE_PATH

    template = " ".join(DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8").split())

    assert "A verdict that only a person can give" in template
    assert "Do not derive a task or an expected output that records a person's verdict" in template
    assert "do not make such a record a condition for the tests to pass" in template
    assert "leave the human check where the document states it" in template


def test_plan_derive_meta_declares_only_files_the_task_writes():
    template = plan_deriver_module.DEFAULT_TEMPLATE_PATH.read_text(encoding="utf-8")
    rule = (
        "`expected_outputs` must list only paths to files that the task itself writes "
        "and leaves behind. Exclude files generated by running tests or tools. "
        "For records the project must produce, list the files containing the code that produces them. "
        "For each outcome the project's tests can observe, have the responsible test task run the system, "
        "obtain the result and check it regardless of tool or measurement method. "
        "That task must prepare the prerequisites (using this run's declared resources where setup is flexible) "
        "and fail the test if any required condition is unmet. "
        "Omit from test tasks only the part that requires an independent external record "
        "no project test can obtain by exercising the system."
    )

    assert '"expected_outputs": ["path to a file this task writes"]' in template
    assert [" ".join(paragraph.split()) for paragraph in template.split("\n\n")].count(rule) == 1

