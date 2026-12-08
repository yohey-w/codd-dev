"""Adapter-neutral audit for operational E2E coverage."""

from __future__ import annotations

import json
import re
from dataclasses import asdict, dataclass, field
from pathlib import Path, PurePosixPath
from typing import Any, Iterable

from codd.claude_cli import DEFAULT_CLAUDE_EFFORT, DEFAULT_CLAUDE_MODEL
from codd.e2e_extractor import DodObligation, ScenarioCollection, ScenarioExtractor, UserScenario
from codd.e2e_generator import load_scenarios_from_markdown
from codd.path_safety import require_project_path, resolve_project_path


SUPPORTED_RUNNER_BACKENDS = (
    "local-playwright",
    "ci-shard",
    "agent-workflow",
    "claude-dynamic-workflow",
)
AUDIT_CONTRACT_VERSION = "operational-e2e-audit/v1"
FAILURE_TAXONOMY = [
    "spec_gap",
    "implementation_defect",
    "test_data_or_seed_defect",
    "test_automation_defect",
    "environment_or_external_service",
    "flaky_or_timing",
]

# Marker subject is an alternation: an operational subject (operation= + axis=)
# or a verifiable-behavior subject (vb=). Exactly one branch matches per marker.
# The operational audit in this module only consumes operation-subject markers;
# vb-subject markers are owned by codd.verifiable_behavior_audit, which reuses
# these regexes so both subjects share one marker grammar (orphan detection,
# blocked, and dod semantics carry over to the vb subject).
_COVER_MARKER_RE = re.compile(
    r"codd:\s*covers\s+"
    r"(?:(?:operation|source_operation)\s*=\s*(?P<operation>[^\s]+)\s+"
    r"(?:axis|coverage_axis)\s*=\s*(?P<axis>[A-Za-z0-9_.:-]+)"
    r"|vb\s*=\s*(?P<vb>[A-Za-z0-9_.:-]+))"
    r"(?:[ \t]+(?P<details>[^\r\n]*))?",
    re.IGNORECASE,
)
_BLOCKER_MARKER_RE = re.compile(
    r"codd:[^\S\r\n]*(?:blocked|blocks)[^\S\r\n]+"
    r"(?:(?:operation|source_operation)[^\S\r\n]*=[^\S\r\n]*(?P<operation>[^\s]+)[^\S\r\n]+"
    r"(?:axis|coverage_axis)[^\S\r\n]*=[^\S\r\n]*(?P<axis>[A-Za-z0-9_.:-]+)"
    r"|vb[^\S\r\n]*=[^\S\r\n]*(?P<vb>[A-Za-z0-9_.:-]+))[^\S\r\n]+"
    r"(?:reason|blocker_reason)[^\S\r\n]*=[^\S\r\n]*(?P<reason>[A-Za-z0-9_.:-]+)"
    r"(?:[^\S\r\n]+(?P<details>[^\r\n]*))?",
    re.IGNORECASE,
)
_DOD_MARKER_RE = re.compile(
    r"codd:\s*dod\s+"
    r"(?:(?:operation|source_operation)\s*=\s*(?P<operation>[^\s]+)\s+"
    r"(?:axis|coverage_axis)\s*=\s*(?P<axis>[A-Za-z0-9_.:-]+)"
    r"|vb\s*=\s*(?P<vb>[A-Za-z0-9_.:-]+))\s+"
    r"(?:obligation|dod)\s*=\s*(?P<obligation>[A-Za-z0-9_.:-]+)"
    r"(?:[ \t]+(?P<details>[^\r\n]*))?",
    re.IGNORECASE,
)
_TEST_SUFFIXES = (
    ".spec.ts",
    ".test.ts",
    ".spec.tsx",
    ".test.tsx",
    ".spec.js",
    ".test.js",
    ".spec.jsx",
    ".test.jsx",
    # ``.e2e.<ext>`` is a legitimate e2e naming convention (vitest/jest/Angular)
    # that codex emits unprompted. Without these the VB-marker scan and the
    # operational-e2e marker scan SKIP genuine e2e test files (their
    # ``codd: covers`` markers go unseen), so declared behaviors read as
    # uncovered → a false-RED coverage gate. Recognising them only makes MORE
    # real test files visible; the suffix filter still excludes source modules.
    ".e2e.ts",
    ".e2e.tsx",
    ".e2e.js",
    ".e2e.jsx",
    ".e2e-spec.ts",
    ".e2e-spec.tsx",
    ".e2e-spec.js",
    ".e2e-spec.jsx",
    ".cy.ts",
    ".cy.js",
    ".py",
    # Go's mandatory test-file convention: ``go test`` ONLY compiles/runs files
    # named ``*_test.go``. Without this suffix the VB-coverage scan and this
    # operational-e2e scan never SEE a Go test file, so every Go ``codd: covers
    # vb=…`` marker goes unread and all declared behaviors read as uncovered — the
    # exact C-Go dogfood false-RED (60/60 VBs "uncovered" though 132 markers were
    # present). Suffix-anchored on ``_test.go`` (not bare ``.go``) so source
    # modules (``main.go`` / ``server.go``) are still excluded, mirroring how
    # ``.py`` admits tests without admitting every module via the test-dir scope.
    "_test.go",
    # C# (xUnit/NUnit/MSTest) test files are ``.cs`` files. Unlike Go there is no
    # mandatory filename suffix the runner enforces (``dotnet test`` runs whatever
    # the test project compiles), and the conventional names are diverse
    # (``XTests.cs`` / ``XTest.cs`` / ``XSpec.cs`` / ``XFacts.cs``). Admit the bare
    # ``.cs`` extension — exactly like ``.py`` — and rely on the declared test-dir
    # scope (``tests/`` per csharp.yaml) to keep source modules under ``src/`` out
    # of the scan. Without this the VB-coverage scan and this operational-e2e scan
    # never SEE a C# test file, so every C# ``codd: covers vb=…`` marker goes
    # unread and all declared behaviors read as uncovered — the C# analogue of the
    # C-Go false-RED above. (The per-profile ``CSharpTestBlockProfile.handles_file``
    # narrows further to recognized C# test files for stages 2-3.)
    ".cs",
    # Java (JUnit 4/5) test files are ``.java`` files. Like C# (and unlike Go),
    # ``mvn test`` enforces no mandatory filename suffix -- Surefire runs whatever
    # the test source set compiles -- and the conventional names are diverse
    # (``XTest.java`` / ``XTests.java`` / ``XIT.java``). Admit the bare ``.java``
    # extension, exactly like ``.cs`` / ``.py``, and rely on the declared test-dir
    # scope (``src/test/java`` per java.yaml) to keep main sources under
    # ``src/main/java`` out of the scan. Without this the VB-coverage scan and this
    # operational-e2e scan never SEE a Java test file, so every Java
    # ``codd: covers vb=...`` marker goes unread and all declared behaviors read as
    # uncovered -- the Java analogue of the C-Go false-RED above. (The per-profile
    # ``JavaTestBlockProfile.handles_file`` narrows further to recognized Java test
    # files -- ``src/test/java`` or ``*Test``/``*Tests``/``*IT`` basenames -- for
    # stages 2-3.)
    ".java",
    # C++ (GoogleTest/Catch2) test files are SOURCE files (``.cpp`` / ``.cc`` /
    # ``.cxx``); a header carries no ``TEST(...)`` definition to execute. Like C#
    # and Java (and unlike Go), ``ctest`` enforces no mandatory filename suffix --
    # it runs whatever the test target compiles -- and the conventional names are
    # diverse (``XTest.cpp`` / ``x_test.cc`` / ``test_x.cxx`` / ``XTests.cpp``).
    # Admit the bare source extensions, exactly like ``.cs`` / ``.java`` / ``.py``,
    # and rely on the declared test-dir scope (``tests/`` per cpp.yaml) to keep
    # first-party sources under ``src/`` out of the scan. Without this the
    # VB-coverage scan and this operational-e2e scan never SEE a C++ test file, so
    # every C++ ``codd: covers vb=...`` marker goes unread and all declared
    # behaviors read as uncovered -- the C++ analogue of the C-Go false-RED above.
    # (The per-profile ``CppTestBlockProfile.handles_file`` narrows further to
    # recognized C++ test sources -- under a ``tests/`` dir or a ``*test*`` basename
    # -- for stages 2-3, and headers are excluded there.)
    ".cpp",
    ".cc",
    ".cxx",
)


# ``_TEST_SUFFIXES`` above mixes two different kinds of entries: dedicated
# test-file conventions that are unambiguous on their own — JS/TS's
# ``.spec./.test./.e2e./.cy.`` family and Go's tooling-enforced ``_test.go``
# (``go build`` structurally excludes it from the non-test binary) — and BARE
# whole-language extensions (``.py``, ``.cs``, ``.java``, ``.cpp``/``.cc``/
# ``.cxx``) that the scanner admits deliberately broadly because IT is always
# additionally gated by the configured test-dir scope (see the per-suffix
# comments above). Some callers (notably ``_produced_kinds`` in
# ``codd.greenfield.pipeline``) do NOT apply that same scope gate on the
# SOURCE-exclusion side, so reusing a bare extension there would flag EVERY file
# of that language — test or not — as test-shaped and permanently bar it from
# ever counting as SOURCE. ``.py`` already had this carve-out (only
# ``test_*.py``/``*_test.py`` count, never bare ``.py``); the other bare-admit
# languages need the identical treatment — generically, since none of them has a
# tooling/naming-enforced unambiguous test suffix. Confirmed root cause of the
# 2026-06-30 Java (``scaffold_package_skeleton``) and 2026-07-01 C++
# (``scaffold_repository_layout``) greenfield false-REDs: a task's real ``src/``
# output was reported as having produced "only test".
#
# These three helpers live here (next to ``_TEST_SUFFIXES``, their sole data
# source) rather than in ``codd.greenfield.pipeline`` so BOTH the pipeline kind
# gate AND ``codd.implementer`` (the test-root re-key normalization) can reuse
# them WITHOUT importing ``greenfield.pipeline`` (which imports ``implementer`` —
# a cycle). This module imports only leaf modules, so it is a safe shared home.
_AMBIGUOUS_BARE_SOURCE_SUFFIXES: frozenset[str] = frozenset(
    {".py", ".cs", ".java", ".cpp", ".cc", ".cxx"}
)


def _unambiguous_test_suffixes() -> tuple[str, ...]:
    """``_TEST_SUFFIXES`` minus every bare, direction-blind source extension."""
    return tuple(
        suffix for suffix in _TEST_SUFFIXES if suffix not in _AMBIGUOUS_BARE_SOURCE_SUFFIXES
    )


def _has_test_shape(rel_path: str) -> bool:
    """A filename that is unambiguously a test, language-independent.

    Reuses the project's :data:`_TEST_SUFFIXES` for the suffixes that are
    unambiguous on their own, and recognises the conventional pytest/unittest
    naming for Python (``test_*.py`` / ``*_test.py``) — never bare ``.py``. A
    bare whole-language extension for any OTHER bare-admit language (``.cs``,
    ``.java``, ``.cpp``/``.cc``/``.cxx``) is likewise never enough alone; those
    languages rely on the ``test_dirs`` scope check in
    :func:`codd.greenfield.pipeline._produced_kinds` /
    ``_classify_declared_output`` instead.
    """
    name = PurePosixPath(str(rel_path).replace("\\", "/")).name
    if name.endswith(_unambiguous_test_suffixes()):
        return True
    if name.endswith(".py"):
        return name.startswith("test_") or name[:-3].endswith("_test")
    return False


@dataclass(frozen=True)
class TestEvidence:
    """A test file claim that can cover one operational scenario."""

    path: str
    operation: str
    axis: str
    test_level: str
    actor: str = ""
    evidence_text: str = ""


@dataclass(frozen=True)
class OrphanCoverMarker:
    """A ``codd: covers`` marker whose operation is not in any declared flow.

    The scenario->test matching path silently drops such markers: a spec can
    claim to cover ``operation=X`` while ``X`` exists in no ``operation_flow``,
    so the claim is never reconciled. This is the reverse of the normal
    direction and a defense-in-depth signal that either the marker is stale or
    the operation was never declared.
    """

    path: str
    operation: str
    axis: str

    @property
    def message(self) -> str:
        return (
            f"[orphan_cover_marker] Test `{self.path}` claims `codd: covers "
            f"operation={self.operation} axis={self.axis}`, but no `operation_flow` "
            f"declares operation `{self.operation}`. Declare the operation in "
            f"operation_flow so its coverage is reconciled, or fix the marker if the "
            f"operation id is wrong/renamed."
        )


@dataclass(frozen=True)
class BlockerEvidence:
    """A concrete reason an operational E2E scenario cannot yet be proven."""

    path: str
    operation: str
    axis: str
    reason: str
    actor: str = ""
    details: str = ""


@dataclass(frozen=True)
class DodEvidence:
    """A test file claim that one machine-checkable DoD obligation is proven."""

    path: str
    operation: str
    axis: str
    obligation: str
    test_level: str
    actor: str = ""
    evidence_text: str = ""
    details: str = ""


@dataclass
class ScenarioAuditRow:
    """Audit row for one operational scenario."""

    scenario_name: str
    kind: str
    actor: str
    coverage_axis: str
    source_operation: str
    risk_level: str
    coverage_status: str
    matched_tests: list[str] = field(default_factory=list)
    heuristic_matches: list[str] = field(default_factory=list)
    blocker_reason: str = ""
    blocker_details: str = ""
    blocker_evidence: list[str] = field(default_factory=list)
    required_evidence: list[str] = field(default_factory=list)
    missing_dod_obligations: list[str] = field(default_factory=list)
    suggested_next_action: str = ""


@dataclass
class OperationalE2EAuditReport:
    """Serializable adapter-neutral operational E2E audit report."""

    version: str
    runner_backend: str
    summary: dict[str, int | str]
    runner_contract: dict[str, object]
    failure_taxonomy: list[str]
    repair_policy: list[str]
    rows: list[ScenarioAuditRow]
    orphan_cover_markers: list[OrphanCoverMarker] = field(default_factory=list)


@dataclass
class AgentWorkflowShard:
    """A bounded set of uncovered scenarios suitable for one autonomous worker."""

    shard_id: str
    title: str
    runner_backend: str
    scenario_count: int
    source_operations: list[str]
    scenarios: list[dict[str, str]]
    acceptance_criteria: list[str]
    evidence_outputs: list[str]
    recommended_prompt: str


@dataclass
class AgentWorkflowPlan:
    """Adapter-neutral work plan for parallel E2E evidence collection and repair."""

    version: str
    audit_version: str
    runner_backend: str
    summary: dict[str, int | str]
    shard_policy: dict[str, int | str]
    runner_invocation: dict[str, object]
    shards: list[AgentWorkflowShard]


def build_operational_e2e_audit(
    project_root: Path | str,
    *,
    scenarios_path: Path | str | None = None,
    test_dirs: Iterable[Path | str] | None = None,
    runner_backend: str = "local-playwright",
) -> OperationalE2EAuditReport:
    """Build an operational E2E coverage audit without invoking a vendor agent."""
    project_root = Path(project_root).resolve()
    backend = _normalize_runner_backend(runner_backend)
    collection = _load_or_extract_operational_scenarios(project_root, scenarios_path=scenarios_path)
    evidence = _scan_test_evidence(project_root, test_dirs=test_dirs)
    dod_evidence = _scan_dod_evidence(project_root, test_dirs=test_dirs)
    blockers = _scan_blocker_evidence(project_root, test_dirs=test_dirs)
    heuristic_index = _scan_heuristic_text_matches(project_root, collection.scenarios, test_dirs=test_dirs)
    actor_specific_keys = _actor_specific_operation_axes(collection.scenarios)
    rows = [
        _audit_scenario(
            scenario,
            evidence,
            dod_evidence,
            blockers,
            heuristic_index,
            actor_specific_keys,
        )
        for scenario in collection.scenarios
    ]
    orphan_markers = _detect_orphan_cover_markers(evidence, collection.scenarios)
    summary = _summarize(rows, runner_backend=backend, orphan_marker_count=len(orphan_markers))

    return OperationalE2EAuditReport(
        version=AUDIT_CONTRACT_VERSION,
        runner_backend=backend,
        summary=summary,
        runner_contract=_runner_contract(backend),
        failure_taxonomy=FAILURE_TAXONOMY,
        repair_policy=[
            "Run the selected E2E campaign to completion before repairing individual failures.",
            "Group failures by shared root cause before editing source code.",
            "Treat skipped tests, missing markers, and helper-only assertions as incomplete evidence.",
            "Verify each repaired group with the smallest relevant test first, then rerun the selected suite.",
        ],
        rows=rows,
        orphan_cover_markers=orphan_markers,
    )


def build_agent_workflow_plan(
    project_root: Path | str,
    *,
    scenarios_path: Path | str | None = None,
    test_dirs: Iterable[Path | str] | None = None,
    runner_backend: str = "agent-workflow",
    max_scenarios_per_shard: int = 6,
    claude_dangerously_skip_permissions: bool = True,
) -> AgentWorkflowPlan:
    """Create bounded parallel work shards from uncovered operational E2E rows."""
    from codd.generator import _resolve_generation_capabilities
    from codd.implementer import _test_writing_guidance

    if max_scenarios_per_shard < 1:
        raise ValueError("max_scenarios_per_shard must be at least 1")

    project_root = Path(project_root).resolve()
    report = build_operational_e2e_audit(
        project_root,
        scenarios_path=scenarios_path,
        test_dirs=test_dirs,
        runner_backend=runner_backend,
    )
    candidate_rows = [
        row for row in report.rows if row.coverage_status not in {"covered_by_e2e", "blocked"}
    ]
    capabilities = _resolve_generation_capabilities(_load_optional_config(project_root), project_root)
    test_guidance = _test_writing_guidance(capabilities.e2e_modality)
    grouped = _group_rows_by_operation(candidate_rows)
    shards: list[AgentWorkflowShard] = []
    for operation_id, rows in grouped.items():
        for chunk in _chunk_rows(rows, max_scenarios_per_shard):
            shard_no = len(shards) + 1
            shards.append(
                AgentWorkflowShard(
                    shard_id=f"e2e-shard-{shard_no:03d}",
                    title=_shard_title(operation_id, chunk),
                    runner_backend=report.runner_backend,
                    scenario_count=len(chunk),
                    source_operations=sorted({row.source_operation for row in chunk}),
                    scenarios=[_scenario_payload(row) for row in chunk],
                    acceptance_criteria=[
                        "All listed scenarios are either covered by explicit codd covers plus required codd dod markers, or classified with a concrete blocker.",
                        "Any implemented repair is verified with the smallest relevant test command before broader suite rerun.",
                        "Failure artifacts, commands, and root-cause classification use the audit failure taxonomy.",
                        "Unrelated source changes are left untouched.",
                    ],
                    evidence_outputs=[
                        "changed file list, if any",
                        "test command output summary",
                        "artifact paths for failures or screenshots, if any",
                        "remaining blocker list with taxonomy labels",
                    ],
                    recommended_prompt=_recommended_agent_prompt(chunk, test_guidance),
                )
            )

    return AgentWorkflowPlan(
        version="agent-workflow-plan/v1",
        audit_version=report.version,
        runner_backend=report.runner_backend,
        summary={
            **report.summary,
            "workflow_shards": len(shards),
            "workflow_candidate_scenarios": len(candidate_rows),
        },
        shard_policy={
            "grouping": "operation_id",
            "max_scenarios_per_shard": max_scenarios_per_shard,
            "coverage_gate": "explicit_codd_covers_marker_plus_required_codd_dod_markers_or_blocker_classification",
        },
        runner_invocation=_runner_invocation(
            report.runner_backend,
            claude_dangerously_skip_permissions=claude_dangerously_skip_permissions,
        ),
        shards=shards,
    )


def write_operational_e2e_audit(
    report: OperationalE2EAuditReport,
    output_path: Path | str,
    *,
    output_format: str = "md",
) -> Path:
    """Write an audit report as Markdown or JSON."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_format == "json":
        payload = asdict(report)
        output_path.write_text(json.dumps(payload, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    elif output_format == "md":
        output_path.write_text(render_operational_e2e_audit_markdown(report), encoding="utf-8")
    else:
        raise ValueError(f"Unsupported operational E2E audit format: {output_format}")
    return output_path


def write_agent_workflow_plan(
    plan: AgentWorkflowPlan,
    output_path: Path | str,
    *,
    output_format: str = "json",
) -> Path:
    """Write an agent workflow plan as JSON or Markdown."""
    output_path = Path(output_path)
    output_path.parent.mkdir(parents=True, exist_ok=True)
    if output_format == "json":
        output_path.write_text(json.dumps(asdict(plan), indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    elif output_format == "md":
        output_path.write_text(render_agent_workflow_plan_markdown(plan), encoding="utf-8")
    else:
        raise ValueError(f"Unsupported agent workflow plan format: {output_format}")
    return output_path


def render_operational_e2e_audit_markdown(report: OperationalE2EAuditReport) -> str:
    """Render the operational E2E audit report as Markdown."""
    lines = [
        "# Operational E2E Audit",
        "",
        f"- Contract: {report.version}",
        f"- Runner backend: {report.runner_backend}",
        f"- Scenarios: {report.summary['scenario_count']}",
        f"- Covered by E2E marker: {report.summary['covered_by_e2e']}",
        f"- Covered by lower-level marker only: {report.summary.get('covered_by_lower_test', 0)}",
        f"- Blocked by explicit blocker marker: {report.summary.get('blocked', 0)}",
        f"- Heuristic matches needing marker review: {report.summary['heuristic_matches']}",
        f"- Needs trigger evidence: {report.summary.get('needs_trigger_evidence', 0)}",
        f"- Needs DoD evidence: {report.summary.get('needs_dod_evidence', 0)}",
        f"- Needs source-signal variance evidence: {report.summary.get('needs_source_signal_variance', 0)}",
        f"- Not covered by E2E: {report.summary.get('not_covered_by_e2e', report.summary['uncovered'])}",
        f"- Strictly uncovered: {report.summary['uncovered']}",
        f"- Orphan covers markers: {report.summary.get('orphan_cover_markers', 0)}",
        "",
        "## Runner Contract",
    ]
    for item in report.runner_contract["core_responsibilities"]:
        lines.append(f"- {item}")
    lines.extend(["", "## Adapter Boundary"])
    lines.append(str(report.runner_contract["adapter_boundary"]))
    lines.extend(["", "## Failure Taxonomy"])
    lines.extend(f"- {item}" for item in report.failure_taxonomy)
    lines.extend(["", "## Repair Policy"])
    lines.extend(f"- {item}" for item in report.repair_policy)
    lines.extend(["", "## Scenario Matrix"])
    lines.append("| Scenario | Actor | Axis | Source Operation | Status | Evidence | Next Action |")
    lines.append("| --- | --- | --- | --- | --- | --- | --- |")
    for row in report.rows:
        evidence = ", ".join(row.matched_tests) if row.matched_tests else ""
        if row.blocker_evidence:
            blocker = ", ".join(row.blocker_evidence)
            blocker_text = f"blocker: {row.blocker_reason}"
            if row.blocker_details:
                blocker_text += f" ({row.blocker_details})"
            evidence = f"{evidence}; {blocker_text}: {blocker}" if evidence else f"{blocker_text}: {blocker}"
        if row.heuristic_matches:
            heuristic = ", ".join(row.heuristic_matches[:3])
            if len(row.heuristic_matches) > 3:
                heuristic += ", ..."
            evidence = f"heuristic: {heuristic}" if not evidence else f"{evidence}; heuristic: {heuristic}"
        if row.missing_dod_obligations:
            missing = ", ".join(row.missing_dod_obligations)
            evidence = f"missing DoD: {missing}" if not evidence else f"{evidence}; missing DoD: {missing}"
        lines.append(
            "| "
            + " | ".join(
                [
                    _md_cell(row.scenario_name),
                    _md_cell(row.actor),
                    _md_cell(row.coverage_axis),
                    _md_cell(row.source_operation),
                    _md_cell(row.coverage_status),
                    _md_cell(evidence or "-"),
                    _md_cell(row.suggested_next_action),
                ]
            )
            + " |"
        )
    if report.orphan_cover_markers:
        lines.extend(["", "## Orphan Covers Markers"])
        lines.append(
            "These `codd: covers` markers reference an operation that is not declared in "
            "any `operation_flow`; declare the operation or fix the marker."
        )
        lines.append("")
        lines.append("| Test | Operation | Axis |")
        lines.append("| --- | --- | --- |")
        for orphan in report.orphan_cover_markers:
            lines.append(
                "| "
                + " | ".join(
                    [_md_cell(orphan.path), _md_cell(orphan.operation), _md_cell(orphan.axis)]
                )
                + " |"
            )
    lines.append("")
    return "\n".join(lines)


def render_agent_workflow_plan_markdown(plan: AgentWorkflowPlan) -> str:
    """Render an agent workflow plan for humans or orchestration systems."""
    lines = [
        "# Agent Workflow E2E Plan",
        "",
        f"- Contract: {plan.version}",
        f"- Audit contract: {plan.audit_version}",
        f"- Runner backend: {plan.runner_backend}",
        f"- Candidate scenarios: {plan.summary['workflow_candidate_scenarios']}",
        f"- Shards: {plan.summary['workflow_shards']}",
        f"- Max scenarios per shard: {plan.shard_policy['max_scenarios_per_shard']}",
        "",
        "## Runner Invocation",
        "",
        f"- Command prefix: `{plan.runner_invocation.get('command_prefix', '')}`",
        f"- Dangerous skip permissions: {str(plan.runner_invocation.get('dangerous_skip_permissions', False)).lower()}",
        f"- Safety note: {plan.runner_invocation.get('safety_note', '')}",
        "",
        "## Shards",
    ]
    for shard in plan.shards:
        lines.extend(
            [
                "",
                f"### {shard.shard_id}: {shard.title}",
                "",
                f"- Scenarios: {shard.scenario_count}",
                f"- Source operations: {', '.join(shard.source_operations)}",
                "",
                "Acceptance criteria:",
            ]
        )
        lines.extend(f"- {item}" for item in shard.acceptance_criteria)
        lines.extend(["", "Prompt:", "", "```text", shard.recommended_prompt, "```"])
    lines.append("")
    return "\n".join(lines)


def _load_or_extract_operational_scenarios(
    project_root: Path,
    *,
    scenarios_path: Path | str | None,
) -> ScenarioCollection:
    if scenarios_path is not None:
        # ``--scenarios`` (codd e2e audit / workflow-plan) is an operator-DECLARED
        # operational E2E audit evidence catalog: it defines the scenario universe
        # the audit reconciles tests against. If it escapes the project root
        # (absolute/``../`` path or an in-root symlink leaving the tree), fail
        # CLOSED — silently routing an out-of-root file to
        # ``load_scenarios_from_markdown`` would parse a smuggled file as the
        # declared universe (a path-escape false-green). Raise instead.
        path = require_project_path(
            project_root, scenarios_path, context="--scenarios catalog"
        )
        return load_scenarios_from_markdown(path)

    default_path = project_root / "docs" / "e2e" / "operational-scenarios.md"
    if default_path.exists():
        return load_scenarios_from_markdown(default_path)
    return ScenarioExtractor(project_root).extract_operational()


def _scan_test_evidence(
    project_root: Path,
    *,
    test_dirs: Iterable[Path | str] | None,
) -> list[TestEvidence]:
    evidence: list[TestEvidence] = []
    for path in _iter_test_files(project_root, test_dirs=test_dirs):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel_path = _rel_path(path, project_root)
        for match in _COVER_MARKER_RE.finditer(text):
            if match.group("operation") is None:
                continue  # vb-subject marker; owned by the verifiable-behavior audit
            evidence.append(
                TestEvidence(
                    path=rel_path,
                    operation=match.group("operation").strip(),
                    axis=match.group("axis").strip(),
                    test_level=_classify_test_level(rel_path),
                    actor=_marker_actor(match.group("details")),
                    evidence_text=_strip_comment_only_lines(text).lower(),
                )
            )
    return evidence


def detect_orphan_cover_markers(
    project_root: Path | str,
    *,
    scenarios_path: Path | str | None = None,
    test_dirs: Iterable[Path | str] | None = None,
) -> list[OrphanCoverMarker]:
    """Public, lightweight orphan-marker scan for ``codd doctor``.

    Reuses the existing scenario collection (declared universe) and test-evidence
    scan without building the full audit/runner machinery, so it is cheap enough
    to run on every ``doctor`` invocation.
    """

    project_root = Path(project_root).resolve()
    collection = _load_or_extract_operational_scenarios(project_root, scenarios_path=scenarios_path)
    evidence = _scan_test_evidence(project_root, test_dirs=test_dirs)
    return _detect_orphan_cover_markers(evidence, collection.scenarios)


def _detect_orphan_cover_markers(
    evidence: list[TestEvidence],
    scenarios: list[UserScenario],
) -> list[OrphanCoverMarker]:
    """Return covers-markers whose operation is in no declared operation_flow.

    The declared universe is taken from the same scenario collection used to
    build the audit rows (every declared operation yields at least one scenario),
    so this needs no extra source parsing and stays adapter-neutral. A marker is
    an orphan when neither its full ``source#operation`` key nor a bare
    ``operation`` id matches any declared scenario -- i.e. the reverse path the
    scenario->test matcher never checks.
    """

    declared_keys: set[str] = set()
    declared_ids: set[str] = set()
    for scenario in scenarios:
        declared_keys.add(_operation_key(scenario))
        if scenario.operation_id:
            declared_ids.add(scenario.operation_id)

    orphans: list[OrphanCoverMarker] = []
    seen: set[tuple[str, str, str]] = set()
    for item in evidence:
        operation = item.operation
        if operation in declared_keys or operation in declared_ids:
            continue
        key = (item.path, operation, item.axis)
        if key in seen:
            continue
        seen.add(key)
        orphans.append(OrphanCoverMarker(path=item.path, operation=operation, axis=item.axis))
    return orphans


def _scan_dod_evidence(
    project_root: Path,
    *,
    test_dirs: Iterable[Path | str] | None,
) -> list[DodEvidence]:
    evidence: list[DodEvidence] = []
    for path in _iter_test_files(project_root, test_dirs=test_dirs):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel_path = _rel_path(path, project_root)
        body_text = _strip_comment_only_lines(text).lower()
        for match in _DOD_MARKER_RE.finditer(text):
            if match.group("operation") is None:
                continue  # vb-subject marker; owned by the verifiable-behavior audit
            evidence.append(
                DodEvidence(
                    path=rel_path,
                    operation=match.group("operation").strip(),
                    axis=match.group("axis").strip(),
                    obligation=_normalize_obligation_id(match.group("obligation")),
                    test_level=_classify_test_level(rel_path),
                    actor=_marker_actor(match.group("details")),
                    evidence_text=body_text,
                    details=(match.group("details") or "").strip(),
                )
            )
    return evidence


def _scan_blocker_evidence(
    project_root: Path,
    *,
    test_dirs: Iterable[Path | str] | None,
) -> list[BlockerEvidence]:
    blockers: list[BlockerEvidence] = []
    for path in _iter_test_files(project_root, test_dirs=test_dirs):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel_path = _rel_path(path, project_root)
        for match in _BLOCKER_MARKER_RE.finditer(text):
            if match.group("operation") is None:
                continue  # vb-subject marker; owned by the verifiable-behavior audit
            blockers.append(
                BlockerEvidence(
                    path=rel_path,
                    operation=match.group("operation").strip(),
                    axis=match.group("axis").strip(),
                    reason=match.group("reason").strip(),
                    actor=_marker_actor(match.group("details")),
                    details=(match.group("details") or "").strip(),
                )
            )
    return blockers


def _scan_heuristic_text_matches(
    project_root: Path,
    scenarios: list[UserScenario],
    *,
    test_dirs: Iterable[Path | str] | None,
) -> dict[tuple[str, str], list[str]]:
    needed = {
        (_operation_key(scenario), scenario.coverage_axis or "")
        for scenario in scenarios
        if scenario.operation_id and scenario.coverage_axis
    }
    if not needed:
        return {}

    index: dict[tuple[str, str], list[str]] = {key: [] for key in needed}
    for path in _iter_test_files(project_root, test_dirs=test_dirs):
        try:
            text = path.read_text(encoding="utf-8")
        except UnicodeDecodeError:
            continue
        rel_path = _rel_path(path, project_root)
        for operation_key, axis in needed:
            operation_id = operation_key.rsplit("#", 1)[-1]
            if operation_id in text and axis in text:
                index[(operation_key, axis)].append(rel_path)
    return {key: paths for key, paths in index.items() if paths}


def _audit_scenario(
    scenario: UserScenario,
    evidence: list[TestEvidence],
    dod_evidence: list[DodEvidence],
    blockers: list[BlockerEvidence],
    heuristic_index: dict[tuple[str, str], list[str]],
    actor_specific_keys: set[tuple[str, str]],
) -> ScenarioAuditRow:
    operation_key = _operation_key(scenario)
    axis = scenario.coverage_axis or "unspecified"
    requires_actor_marker = (operation_key, axis) in actor_specific_keys
    matching_evidence = [
        item
        for item in evidence
        if item.axis == axis and _operation_matches(item.operation, operation_key, scenario.operation_id)
        and _actor_marker_matches(item.actor, scenario.actor, requires_actor_marker)
    ]
    matching_dod_evidence = [
        item
        for item in dod_evidence
        if item.axis == axis and _operation_matches(item.operation, operation_key, scenario.operation_id)
        and _actor_marker_matches(item.actor, scenario.actor, requires_actor_marker)
    ]
    matching_blockers = [
        item
        for item in blockers
        if item.axis == axis and _operation_matches(item.operation, operation_key, scenario.operation_id)
        and _actor_marker_matches(item.actor, scenario.actor, requires_actor_marker)
    ]
    e2e_evidence = [item for item in matching_evidence if item.test_level == "e2e"]
    lower_evidence = [item for item in matching_evidence if item.test_level != "e2e"]
    e2e_dod_evidence = [item for item in matching_dod_evidence if item.test_level == "e2e"]
    matched = sorted({item.path for item in matching_evidence})
    blocker_paths = sorted({item.path for item in matching_blockers})
    heuristic = sorted(set(heuristic_index.get((operation_key, axis), [])) - set(matched))
    trigger_terms = _trigger_evidence_terms(scenario)
    has_trigger_evidence = not trigger_terms or any(
        _has_trigger_evidence(item.evidence_text, trigger_terms) for item in e2e_evidence
    )
    required_dod = _scenario_dod_obligations(scenario)
    missing_dod = _missing_dod_obligations(required_dod, e2e_dod_evidence)
    has_source_signal_variance = _has_source_signal_variance(axis, e2e_dod_evidence, e2e_evidence)
    primary_blocker = matching_blockers[0] if matching_blockers else None
    covered = bool(e2e_evidence) and has_trigger_evidence and not missing_dod and has_source_signal_variance
    if primary_blocker:
        status = "blocked"
    elif covered:
        status = "covered_by_e2e"
    elif e2e_evidence and not has_trigger_evidence:
        status = "needs_trigger_evidence"
    elif e2e_evidence and missing_dod:
        status = "needs_dod_evidence"
    elif e2e_evidence and not has_source_signal_variance:
        status = "needs_source_signal_variance"
    elif lower_evidence:
        status = "covered_by_lower_test"
    else:
        status = "uncovered"
    next_action = _next_action(status=status, heuristic_matches=heuristic)
    required_evidence = [
        "actor-facing public trigger",
        "durable readback or downstream reflection",
        "scenario-owned or idempotently reset state",
        "E2E evidence must be collected at browser/smoke/e2e level, not only unit/integration level",
    ]
    if trigger_terms:
        required_evidence.append(f"trigger-source evidence terms: {', '.join(trigger_terms)}")
    required_evidence.extend(
        f"DoD obligation {obligation.id}: {obligation.text}" for obligation in required_dod
    )
    return ScenarioAuditRow(
        scenario_name=scenario.name,
        kind=scenario.kind,
        actor=scenario.actor or "unspecified",
        coverage_axis=axis,
        source_operation=operation_key,
        risk_level=_risk_level(scenario.priority),
        coverage_status=status,
        matched_tests=matched,
        heuristic_matches=heuristic,
        blocker_reason=primary_blocker.reason if primary_blocker else "",
        blocker_details=primary_blocker.details if primary_blocker else "",
        blocker_evidence=blocker_paths,
        required_evidence=required_evidence,
        missing_dod_obligations=missing_dod,
        suggested_next_action=next_action,
    )


def _scenario_dod_obligations(scenario: UserScenario) -> list[DodObligation]:
    if scenario.dod_obligations:
        return [_normalize_dod_obligation(item) for item in scenario.dod_obligations]

    obligations = [
        DodObligation(
            id="scenario_state",
            text="Scenario-owned or idempotently reset preconditions are established before assertions.",
        ),
        DodObligation(
            id="public_trigger",
            text="The declared actor-facing trigger is exercised; direct lower-layer shortcuts alone are insufficient.",
        ),
    ]
    if scenario.observable_outcomes:
        obligations.append(
            DodObligation(
                id="observable_outcome",
                text="Declared observable outcomes are asserted from a user or consumer surface.",
            )
        )
    if scenario.coverage_axis in {"persistence_readback", "cross_actor_reflection", "derived_state_chain"}:
        obligations.append(
            DodObligation(
                id="durable_readback",
                text="Durable readback, reload, or downstream reflection is verified.",
            )
        )
    if scenario.coverage_axis == "permission_boundary":
        obligations.append(
            DodObligation(
                id="no_forbidden_mutation",
                text="Denied actors cannot persist the forbidden state mutation.",
            )
        )
    if scenario.coverage_axis == "terminal_state_guard":
        obligations.append(
            DodObligation(
                id="terminal_guard",
                text="Repeated terminal operations cannot produce inconsistent state.",
            )
        )
    if scenario.coverage_axis == "threshold_boundary":
        obligations.append(
            DodObligation(
                id="boundary_values",
                text="Below, at, and above boundary values are exercised or explicitly delegated.",
            )
        )
    if scenario.coverage_axis == "partial_signal_contract":
        obligations.append(
            DodObligation(
                id="partial_source_signal",
                text="Minimal, missing, null, omitted, timeout, fallback, or provider-degraded source signals are exercised.",
            )
        )
    if scenario.coverage_axis == "navigation_prerequisite":
        obligations.append(
            DodObligation(
                id="navigation_reachability",
                text=(
                    "The operation surface is reached through actor-facing navigation from an entry/list/parent "
                    "surface; direct deep-link navigation alone is insufficient."
                ),
            )
        )
    if scenario.coverage_axis == "enablement_chain":
        obligations.append(
            DodObligation(
                id="enablement_exercise",
                text=(
                    "The enabling operation is completed first through its public trigger, then the "
                    "enabled actor completes the enabled operation through the granted access."
                ),
            )
        )
    if (scenario.coverage_axis or "").startswith("access_path_variation:"):
        obligations.append(
            DodObligation(
                id="access_path_isolation",
                text=(
                    "Access is constructed exclusively via the declared access path (or proven absent "
                    "for the negative variant)."
                ),
            )
        )
    if scenario.coverage_axis == "cross_route_state_restore":
        obligations.append(
            DodObligation(
                id="cross_route_readback",
                text=(
                    "After the durable readback, the actor navigates to a DIFFERENT in-app route and "
                    "returns to the operation surface through client-side navigation (NOT a full page "
                    "reload); the declared state is re-hydrated on route re-entry. A reload-only proof "
                    "is insufficient."
                ),
            )
        )
    return _dedupe_dod_obligations(obligations)


def _normalize_dod_obligation(obligation: DodObligation) -> DodObligation:
    return DodObligation(id=_normalize_obligation_id(obligation.id), text=obligation.text.strip())


def _missing_dod_obligations(
    required: list[DodObligation],
    evidence: list[DodEvidence],
) -> list[str]:
    proven = {_normalize_obligation_id(item.obligation) for item in evidence}
    return [item.id for item in required if item.id not in proven]


def _has_source_signal_variance(
    axis: str,
    dod_evidence: list[DodEvidence],
    e2e_evidence: list[TestEvidence],
) -> bool:
    if axis != "partial_signal_contract":
        return True
    text = "\n".join([item.evidence_text for item in dod_evidence] + [item.evidence_text for item in e2e_evidence])
    return any(
        token in text
        for token in (
            "missing",
            "null",
            "undefined",
            "omitted",
            "minimal",
            "partial",
            "timeout",
            "fallback",
            "degraded",
            "unavailable",
            "absent",
            "empty",
        )
    )


def _normalize_obligation_id(value: str) -> str:
    normalized = re.sub(r"[^a-z0-9_.:-]+", "_", str(value).strip().lower())
    normalized = re.sub(r"_+", "_", normalized).strip("_")
    return normalized


def _dedupe_dod_obligations(obligations: list[DodObligation]) -> list[DodObligation]:
    seen: set[str] = set()
    deduped: list[DodObligation] = []
    for obligation in obligations:
        normalized = _normalize_dod_obligation(obligation)
        if not normalized.id or not normalized.text or normalized.id in seen:
            continue
        seen.add(normalized.id)
        deduped.append(normalized)
    return deduped


def _iter_test_files(project_root: Path, *, test_dirs: Iterable[Path | str] | None) -> Iterable[Path]:
    if test_dirs is None:
        # No explicit scope: resolve the same way the VB audit does so a
        # correct e2e test that landed under a source root (e.g.
        # ``src/tests/e2e/``) is still seen. The suffix filter below keeps
        # results to real test files, so widening the scan never picks up
        # source modules and true-positives (genuinely uncovered operations)
        # are preserved.
        resolved = _resolve_vb_scan_dirs(project_root, _load_optional_config(project_root))
        dirs: list[Path | str] = list(resolved) if resolved else ["tests"]
    else:
        dirs = list(test_dirs)
    for item in dirs:
        # ``scan.test_dirs`` (and the ``source_dirs`` merged in by
        # ``_resolve_vb_scan_dirs``) is an operator-DECLARED evidence ROOT
        # (codd.yaml). If a declared root escapes the project tree
        # (absolute/``../`` dir or an in-root symlink whose target leaves the
        # tree), fail CLOSED: a silent skip would leave the evidence scan with
        # zero markers so a coverage gate "passes" having seen no tests — a
        # path-escape false-green. Raise instead (scan not valid). The
        # ``[str(project_root)]`` fallback is in-root and never trips this.
        root = require_project_path(project_root, item, context="scan.test_dirs entry")
        if root.is_file() and _is_test_file(root):
            yield root
        elif root.is_dir():
            for path in sorted(root.rglob("*")):
                # Per-file skip: the declared ROOT is in-root and valid; only drop
                # an individual smuggled match (e.g. a symlink inside the tree whose
                # target escapes), keeping the rest of the in-root test evidence.
                confined = resolve_project_path(project_root, path)
                if confined is None:
                    continue
                if confined.is_file() and _is_test_file(confined):
                    yield confined


def _is_test_file(path: Path) -> bool:
    name = path.name
    return any(name.endswith(suffix) for suffix in _TEST_SUFFIXES)


def _load_optional_config(project_root: Path) -> dict[str, Any]:
    from codd.config import load_project_config

    try:
        return load_project_config(project_root)
    except (FileNotFoundError, ValueError):
        return {}


def _resolve_vb_scan_dirs(project_root: Path, config: dict[str, Any] | None) -> list[str] | None:
    """Resolve where to scan for ``covers`` markers (operation and vb subjects).

    Generated test files do not always live under ``scan.test_dirs``: a
    greenfield build commonly emits them under ``src/tests/`` while
    ``scan.test_dirs`` is the conventional ``tests/``. Scanning only the
    configured test dirs therefore reports a false-RED (every operation/VB
    "uncovered") because the markers are never seen.

    The fix is scope-general: scan the union of the configured ``test_dirs`` and
    ``source_dirs`` (deduplicated, order-preserving). The marker scan is
    suffix-filtered to test files, so including source roots only ever picks up
    actual test files (e.g. ``src/tests/test_x.py``) and never source modules.
    When neither is configured, return the project root so generated tests are
    found wherever they landed (the suffix filter keeps this to test files).
    """

    scan_section = (config or {}).get("scan")
    scan_section = scan_section if isinstance(scan_section, dict) else {}
    merged: list[str] = []
    seen: set[str] = set()
    for key in ("test_dirs", "source_dirs"):
        raw = scan_section.get(key)
        if not isinstance(raw, list):
            continue
        for item in raw:
            rel = str(item).strip()
            if not rel:
                continue
            norm = rel.replace("\\", "/").strip("/")
            if norm in seen:
                continue
            seen.add(norm)
            merged.append(rel)
    if merged:
        return merged
    # No scan config at all: scan the whole project tree so generated tests are
    # found wherever they landed (suffix filter keeps this to test files only).
    return [str(project_root)]


def _classify_test_level(rel_path: str) -> str:
    normalized = "/" + rel_path.replace("\\", "/").lower()
    if "/tests/unit/" in normalized or "/tests/integration/" in normalized:
        return "lower_test"
    if "/tests/e2e/" in normalized or "/tests/smoke/" in normalized:
        return "e2e"
    if ".cy." in normalized or "/e2e/" in normalized or "/smoke/" in normalized:
        return "e2e"
    return "lower_test"


def _operation_key(scenario: UserScenario) -> str:
    source = scenario.source or "unknown"
    operation_id = scenario.operation_id or "unknown"
    return f"{source}#{operation_id}"


def _operation_matches(marker_operation: str, operation_key: str, operation_id: str | None) -> bool:
    return marker_operation == operation_key or bool(operation_id and marker_operation == operation_id)


def _marker_actor(details: str | None) -> str:
    if not details:
        return ""
    match = re.search(r"(?:^|\s)actor\s*=\s*(?P<actor>[A-Za-z0-9_.:-]+)", details, re.IGNORECASE)
    return _normalize_actor(match.group("actor")) if match else ""


def _normalize_actor(actor: str | None) -> str:
    return (actor or "").strip().lower()


def _actor_specific_operation_axes(scenarios: Iterable[UserScenario]) -> set[tuple[str, str]]:
    actors_by_axis: dict[tuple[str, str], set[str]] = {}
    for scenario in scenarios:
        operation_key = _operation_key(scenario)
        axis = scenario.coverage_axis or "unspecified"
        actor = _normalize_actor(scenario.actor)
        if not actor:
            continue
        actors_by_axis.setdefault((operation_key, axis), set()).add(actor)
    return {key for key, actors in actors_by_axis.items() if len(actors) > 1}


def _actor_marker_matches(
    marker_actor: str,
    scenario_actor: str | None,
    requires_actor_marker: bool,
) -> bool:
    normalized_marker_actor = _normalize_actor(marker_actor)
    normalized_scenario_actor = _normalize_actor(scenario_actor)
    if normalized_marker_actor:
        return normalized_marker_actor == normalized_scenario_actor
    return not requires_actor_marker


def _risk_level(priority: str) -> str:
    normalized = (priority or "").strip().lower()
    return {"high": "P0", "medium": "P1", "low": "P2"}.get(normalized, "P1")


def _next_action(*, status: str, heuristic_matches: list[str]) -> str:
    if status == "covered_by_e2e":
        return "Run selected suite and attach the latest artifact."
    if status == "needs_trigger_evidence":
        return "Add browser/event-source assertions for the declared trigger; direct API/storage shortcuts are not enough."
    if status == "needs_dod_evidence":
        return "Add machine-checkable codd dod markers only after assertions prove every required DoD obligation."
    if status == "needs_source_signal_variance":
        return "Exercise minimal, missing, null, omitted, timeout, fallback, or degraded source-signal variants; ideal full-payload stubs are not enough."
    if status == "covered_by_lower_test":
        return "Promote this lower-level contract into operational E2E evidence or record an explicit lower-test delegation."
    if status == "blocked":
        return "Resolve the explicit blocker, then run the real-service E2E smoke and replace the blocker marker with a covers marker."
    if heuristic_matches:
        return "Review assertions, then add an explicit codd covers marker or split the test."
    return "Create or extend an E2E candidate with a codd covers marker."


def _summarize(
    rows: list[ScenarioAuditRow],
    *,
    runner_backend: str,
    orphan_marker_count: int = 0,
) -> dict[str, int | str]:
    covered = sum(1 for row in rows if row.coverage_status == "covered_by_e2e")
    lower = sum(1 for row in rows if row.coverage_status == "covered_by_lower_test")
    needs_trigger = sum(1 for row in rows if row.coverage_status == "needs_trigger_evidence")
    needs_dod = sum(1 for row in rows if row.coverage_status == "needs_dod_evidence")
    needs_source_signal = sum(1 for row in rows if row.coverage_status == "needs_source_signal_variance")
    blocked = sum(1 for row in rows if row.coverage_status == "blocked")
    heuristic = sum(1 for row in rows if row.heuristic_matches)
    not_covered_by_e2e = sum(1 for row in rows if row.coverage_status != "covered_by_e2e")
    uncovered = sum(1 for row in rows if row.coverage_status == "uncovered")
    return {
        "runner_backend": runner_backend,
        "scenario_count": len(rows),
        "covered_by_e2e": covered,
        "covered_by_lower_test": lower,
        "needs_trigger_evidence": needs_trigger,
        "needs_dod_evidence": needs_dod,
        "needs_source_signal_variance": needs_source_signal,
        "blocked": blocked,
        "heuristic_matches": heuristic,
        "not_covered_by_e2e": not_covered_by_e2e,
        "uncovered": uncovered,
        "orphan_cover_markers": orphan_marker_count,
    }


_EVENTFUL_TRIGGER_WORDS = {
    "callback",
    "cron",
    "ended",
    "event",
    "external",
    "iframe",
    "pause",
    "player",
    "playback",
    "queue",
    "scheduler",
    "seeked",
    "sensor",
    "stream",
    "timeupdate",
    "unload",
    "visibilitychange",
    "webhook",
    "worker",
}
_TRIGGER_EVIDENCE_STOPWORDS = {
    "action",
    "actor",
    "button",
    "click",
    "command",
    "declared",
    "event",
    "from",
    "lesson",
    "page",
    "public",
    "route",
    "screen",
    "trigger",
    "user",
    "video",
    "current",
    "time",
    "progress",
}


def _trigger_evidence_terms(scenario: UserScenario) -> list[str]:
    trigger_text = (scenario.trigger or "").lower()
    if not any(word in trigger_text for word in _EVENTFUL_TRIGGER_WORDS):
        return []

    tokens = [token for token in re.findall(r"[a-z][a-z0-9_:-]{2,}", trigger_text)]
    terms = [
        token
        for token in tokens
        if len(token) >= 4 and token not in _TRIGGER_EVIDENCE_STOPWORDS
    ]
    event_source_terms = [
        token
        for token in terms
        if token in _EVENTFUL_TRIGGER_WORDS and token != "playback"
    ]
    strong_terms = [
        token
        for token in terms
        if token not in {"playback", "source", "state", "stream", "visible"}
    ]
    return list(dict.fromkeys(event_source_terms or strong_terms or terms))[:6]


def _has_trigger_evidence(evidence_text: str, trigger_terms: list[str]) -> bool:
    if not trigger_terms:
        return True
    return any(term in evidence_text for term in trigger_terms)


def _strip_comment_only_lines(text: str) -> str:
    lines = []
    for line in text.splitlines():
        stripped = line.strip()
        if stripped.startswith(("//", "#", "*", "/*", "*/")):
            continue
        lines.append(line)
    return "\n".join(lines)


def _runner_contract(runner_backend: str) -> dict[str, object]:
    return {
        "backend": runner_backend,
        "supported_backends": list(SUPPORTED_RUNNER_BACKENDS),
        "core_responsibilities": [
            "derive the operational scenario matrix from project-owned metadata",
            "require explicit codd covers markers before marking E2E evidence as covered",
            "run the whole selected campaign before repair triage",
            "persist failure artifacts and classify them with the shared failure taxonomy",
            "keep CoDD core independent of any specific agent vendor or orchestration product",
        ],
        "adapter_boundary": (
            "CoDD owns the contract, markers, matrix, and taxonomy. Runner adapters may use local "
            "Playwright, CI shards, generic agent workflows, or Claude Dynamic Workflows, but those "
            "adapters must return the same contract-shaped results."
        ),
    }


def _runner_invocation(
    runner_backend: str,
    *,
    claude_dangerously_skip_permissions: bool,
) -> dict[str, object]:
    if runner_backend != "claude-dynamic-workflow":
        return {
            "backend": runner_backend,
            "command_prefix": "",
            "dangerous_skip_permissions": False,
            "safety_note": "Runner invocation is adapter-owned for this backend.",
        }

    command = [
        "claude",
        "-p",
        "--model",
        DEFAULT_CLAUDE_MODEL,
        "--effort",
        DEFAULT_CLAUDE_EFFORT,
    ]
    if claude_dangerously_skip_permissions:
        command.extend([
            "--permission-mode",
            "bypassPermissions",
            "--dangerously-skip-permissions",
        ])

    return {
        "backend": runner_backend,
        "command_prefix": " ".join(command),
        "dangerous_skip_permissions": claude_dangerously_skip_permissions,
        "permission_mode": "bypassPermissions" if claude_dangerously_skip_permissions else "default",
        "safety_note": (
            "Dangerous permission bypass is explicit opt-in. Use only in a trusted workspace "
            "after the operator has approved autonomous edits and test execution."
            if claude_dangerously_skip_permissions
            else "Default Claude permissions remain active. Add the CLI opt-in only for trusted autonomous runs."
        ),
    }


def _normalize_runner_backend(runner_backend: str) -> str:
    backend = (runner_backend or "local-playwright").strip()
    if backend not in SUPPORTED_RUNNER_BACKENDS:
        raise ValueError(f"Unsupported operational E2E runner backend: {runner_backend}")
    return backend


def _rel_path(path: Path, project_root: Path) -> str:
    try:
        return path.resolve().relative_to(project_root).as_posix()
    except ValueError:
        return path.as_posix()


def _md_cell(value: str) -> str:
    return str(value).replace("|", "\\|").replace("\n", " ")


def _group_rows_by_operation(rows: list[ScenarioAuditRow]) -> dict[str, list[ScenarioAuditRow]]:
    grouped: dict[str, list[ScenarioAuditRow]] = {}
    for row in sorted(rows, key=lambda item: (item.source_operation, item.coverage_axis, item.scenario_name)):
        grouped.setdefault(_operation_id_from_key(row.source_operation), []).append(row)
    return grouped


def _chunk_rows(rows: list[ScenarioAuditRow], chunk_size: int) -> Iterable[list[ScenarioAuditRow]]:
    for start in range(0, len(rows), chunk_size):
        yield rows[start : start + chunk_size]


def _shard_title(operation_key: str, rows: list[ScenarioAuditRow]) -> str:
    operation_id = _operation_id_from_key(operation_key)
    axes = ", ".join(sorted({row.coverage_axis for row in rows})[:3])
    return f"{operation_id} ({axes})"


def _scenario_payload(row: ScenarioAuditRow) -> dict[str, str]:
    return {
        "name": row.scenario_name,
        "actor": row.actor,
        "axis": row.coverage_axis,
        "source_operation": row.source_operation,
        "risk_level": row.risk_level,
        "status": row.coverage_status,
        "heuristic_matches": ", ".join(row.heuristic_matches),
        "blocker_reason": row.blocker_reason,
        "blocker_details": row.blocker_details,
        "missing_dod_obligations": ", ".join(row.missing_dod_obligations),
        "next_action": row.suggested_next_action,
    }


def _recommended_agent_prompt(rows: list[ScenarioAuditRow], test_guidance: str) -> str:
    scenario_lines = "\n".join(
        f"- {row.scenario_name} | actor={row.actor} | axis={row.coverage_axis} | "
        f"source={row.source_operation} | status={row.coverage_status}"
        for row in rows
    )
    return (
        "You are an autonomous E2E evidence and repair agent.\n"
        "Work only on the scenarios listed below. Do not touch unrelated files.\n"
        "For every scenario, either add/verify an explicit marker in the form "
        "`codd: covers operation=<source_operation> axis=<coverage_axis>` plus every required "
        "`codd: dod operation=<source_operation> axis=<coverage_axis> obligation=<obligation_id>` marker, "
        "or classify the blocker.\n"
        "Use this failure taxonomy: spec_gap, implementation_defect, test_data_or_seed_defect, "
        "test_automation_defect, environment_or_external_service, flaky_or_timing.\n"
        "After any repair, run the smallest relevant test command and report commands, results, "
        "changed files, artifacts, and remaining blockers.\n\n"
        f"{test_guidance.rstrip()}\n\n"
        "Scenarios:\n"
        f"{scenario_lines}"
    )


def _operation_id_from_key(operation_key: str) -> str:
    return operation_key.rsplit("#", 1)[-1]
